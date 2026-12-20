"""Exercise the deployed local API through real OIDC, scanner and model services."""

import base64
import hashlib
import io
import json
import secrets
import subprocess
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / "data/restart-docker/local"
PUBLIC = "http://127.0.0.1:18084"
ISSUER = "http://127.0.0.1:18082/realms/rag-restart"


class LoginForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form" and attributes.get("id") == "kc-form-login":
            self.action = attributes.get("action")


def oidc_session(account, *, client_id="rag-restart-web"):
    # Exercise the standard code/PKCE protocol without enabling password grants.
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as browser:
        response = browser.get(
            ISSUER + "/protocol/openid-connect/auth",
            params={
                "client_id": client_id,
                "redirect_uri": PUBLIC,
                "response_type": "code",
                "scope": "openid profile email",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        response.raise_for_status()
        form = LoginForm()
        form.feed(response.text)
        if not form.action or not form.action.startswith(ISSUER + "/login-actions/"):
            raise ValueError("Expected the local Keycloak login form.")
        # Browsers accept Secure cookies on the loopback development origin;
        # httpx does not. Adapt this isolated test client's jar for that origin only.
        for cookie in browser.cookies.jar:
            if cookie.domain == "127.0.0.1":
                cookie.secure = False
        response = browser.post(
            form.action,
            data={
                "username": account["username"],
                "password": account["password"],
                "credentialId": "",
            },
        )
        if response.status_code not in {302, 303}:
            raise ValueError("The existing local test account did not complete login.")
        target = urlsplit(response.headers["location"])
        if f"{target.scheme}://{target.netloc}" != PUBLIC:
            raise ValueError("Unexpected OIDC return destination.")
        query = parse_qs(target.query)
        if query.get("state") != [state] or len(query.get("code", [])) != 1:
            raise ValueError("Invalid OIDC code return.")
        response = browser.post(
            ISSUER + "/protocol/openid-connect/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": query["code"][0],
                "code_verifier": verifier,
                "redirect_uri": PUBLIC,
            },
        )
        response.raise_for_status()
        return response.json()


def oidc_token(account, *, client_id="rag-restart-web"):
    return oidc_session(account, client_id=client_id)["access_token"]


class Trial:
    def __init__(self):
        self.credentials = json.loads((PRIVATE / "credentials.json").read_bytes())
        self.admin = next(a for a in self.credentials["accounts"] if a["username"] == "admin")
        self.http = httpx.Client(base_url=PUBLIC, timeout=120, trust_env=False)
        self.session = oidc_session(self.admin)
        self.expires_at = time.monotonic() + self.session["expires_in"] - 30
        self.http.headers["Authorization"] = "Bearer " + self.session["access_token"]
        self.path = PRIVATE / "integration.json"
        self.result = json.loads(self.path.read_bytes()) if self.path.exists() else {"uploads": {}}

    def save(self):
        self.path.write_text(
            json.dumps(self.result, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def request(self, method, path, *, expected=200, body=None, revision=None, **kwargs):
        headers = kwargs.pop("headers", {})
        if "Authorization" not in headers and time.monotonic() >= self.expires_at:
            response = httpx.post(
                ISSUER + "/protocol/openid-connect/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": "rag-restart-web",
                    "refresh_token": self.session["refresh_token"],
                },
                timeout=30,
                trust_env=False,
            )
            response.raise_for_status()
            self.session = response.json()
            self.expires_at = time.monotonic() + self.session["expires_in"] - 30
            self.http.headers["Authorization"] = "Bearer " + self.session["access_token"]
        if method != "GET":
            headers["Idempotency-Key"] = str(uuid4())
        if revision is not None:
            headers["If-Match"] = f'"v{revision}"'
        response = (
            self.http.request(method, path, json=body, headers=headers, **kwargs)
            if body is not None
            else self.http.request(method, path, headers=headers, **kwargs)
        )
        if response.status_code != expected:
            try:
                code = response.json().get("error", {}).get("code", "unexpected")
            except ValueError:
                code = "non_json_response"
            raise ValueError(
                f"{method} {path.split('?')[0]} returned {response.status_code}: {code}"
            )
        return response

    def original(self, item):
        grant = self.request(
            "POST",
            "/api/v1/document-content-grants",
            expected=201,
            body={
                "document_id": item["document_id"],
                "version_id": item["version_id"],
                "purpose": "download",
            },
        ).json()
        response = self.request("GET", grant["content_url"])
        if hashlib.sha256(response.content).hexdigest() != item["sha256"]:
            raise ValueError("Downloaded original differs from the source.")
        part = self.request(
            "GET", grant["content_url"], expected=206, headers={"Range": "bytes=0-15"}
        )
        assert part.content == response.content[:16]

    def verify_existing(self):
        me = self.request("GET", "/api/v1/me").json()
        if me["user_id"] != self.admin["id"]:
            raise ValueError("The logged-in account is not the original personal owner.")
        current = json.loads(
            (ROOT / "data/restart-personal/local/project-documents-current.json").read_bytes()
        )
        initial = json.loads(
            (ROOT / "data/restart-personal/local/project-documents.json").read_bytes()
        )
        versions = {
            (item["document_id"], item["version_id"]): item
            for item in [*initial["items"], *current["items"]]
        }
        for item in current["items"]:
            document = self.request("GET", "/api/v1/documents/" + item["document_id"]).json()
            assert document["original_uploader_id"] == self.admin["id"]
            assert document["current_version_id"] == item["version_id"]
            assert document["first_shared_at"] is None and not document["scope_states"]
        for item in versions.values():
            self.original(item)
        item = current["items"][0]
        denied = []
        for account in self.credentials["accounts"]:
            if account["id"] == self.admin["id"]:
                continue
            token = oidc_token(account)
            for path in ["/api/v1/documents/" + item["document_id"]]:
                self.request(
                    "GET", path, expected=404, headers={"Authorization": "Bearer " + token}
                )
                denied.append(account["kind"])
        with httpx.Client(base_url=PUBLIC, timeout=30, trust_env=False) as visitor:
            assert visitor.post("/api/v1/public/sessions").status_code == 201
            assert visitor.get("/api/v1/public/documents/" + item["document_id"]).status_code == 404
            assert (
                visitor.get("/api/v1/me", headers={"X-Dev-Subject": "fixture-admin"}).status_code
                == 401
            )
        self.result["existing"] = {
            "current_private_documents": len(current["items"]),
            "original_versions_sha256_and_range": len(versions),
            "owner_preserved": True,
            "other_employee_customer_denied": denied,
            "visitor_denied": True,
            "dev_identity_rejected": True,
        }
        self.save()
        return current

    def upload(self, name, payload):
        if name in self.result["uploads"]:
            saved = self.result["uploads"][name]
            candidate_id = saved["candidate_id"]
        else:
            created = self.request(
                "POST",
                "/api/v1/uploads",
                expected=201,
                body={
                    "title": "Docker 验收 · " + name,
                    "filename": name,
                    "size": len(payload),
                    "declared_format": name.rsplit(".", 1)[-1],
                    "initial_processing_policy": False,
                },
            ).json()
            upload = created["upload"]
            candidate_id = created["candidate"]["id"]
            self.result["uploads"][name] = {
                "candidate_id": candidate_id,
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
            self.save()
            for offset in range(0, len(payload), upload["part_bytes"]):
                part = payload[offset : offset + upload["part_bytes"]]
                self.request(
                    "PUT",
                    f"/api/v1/uploads/{upload['id']}/parts/{offset // upload['part_bytes'] + 1}",
                    content=part,
                    headers={
                        "X-Content-SHA256": hashlib.sha256(part).hexdigest(),
                        "Content-Type": "application/octet-stream",
                    },
                )
            self.request(
                "POST",
                f"/api/v1/uploads/{upload['id']}/complete",
                expected=202,
                revision=1,
                body={"sha256": hashlib.sha256(payload).hexdigest()},
            )
        until = time.monotonic() + 180
        while time.monotonic() < until:
            candidate = self.request("GET", "/api/v1/candidates/" + candidate_id).json()
            self.result["uploads"][name].update(candidate)
            self.save()
            if (
                candidate["state"] in {"activated", "admitted", "rejected", "failed", "limited"}
                or candidate["safe_error"]
            ):
                break
            time.sleep(2)
        if candidate["processing_state"] != "ready" or candidate["scan_state"] != "passed":
            raise ValueError(
                f"Upload {name} is not ready: {candidate['state']}, {candidate['safe_error']}"
            )
        assert candidate["scan_evidence_kind"] == candidate["processing_evidence_kind"] == "real"
        self.original(self.result["uploads"][name])
        return candidate

    def ask(self, label, document_id, question, expected):
        if label in self.result:
            created = self.result[label]
        else:
            created = self.request(
                "POST",
                "/api/v1/knowledge/chat-runs",
                expected=202,
                body={
                    "question": question,
                    "selection": {"mode": "documents", "document_ids": [document_id]},
                },
            ).json()
        until = time.monotonic() + 180
        while time.monotonic() < until:
            answer = self.request("GET", "/api/v1/knowledge/chat-runs/" + created["run_id"]).json()
            if answer["status"] not in {"pending", "running", "queued"}:
                break
            time.sleep(2)
        assert answer["status"] == "completed", answer.get("safe_error")
        assert expected in " ".join(s["text"] or "" for s in answer["segments"])
        used = {ref for segment in answer["segments"] for ref in segment["source_refs"]}
        assert used
        citations = [c for c in answer["citations"] if c["citation_id"] in used]
        assert len(citations) == len(used)
        for citation in citations:
            assert citation["document_id"] == document_id
            source = self.request(
                "GET", f"/api/v1/knowledge/citations/{citation['citation_id']}/source"
            ).json()["source"]
            assert source["version_id"] == citation["version_id"] and source["anchor"]
        self.result[label] = {
            "run_id": created["run_id"],
            "status": "completed",
            "expected_value_present": True,
            "actual_used_citations_verified": len(citations),
        }
        self.save()


def main():
    trial = Trial()
    trial.result["passed"] = False
    trial.save()
    current = trial.verify_existing()
    print(
        "Existing personal originals, versions, owners and access boundaries verified.", flush=True
    )
    text = "Docker 本地部署验收。\n本次验收编号为 7319。\n资料默认只对上传员工可见。\n".encode()
    uploaded = trial.upload("docker-trial-7319.md", text)
    search = trial.request(
        "POST",
        "/api/v1/knowledge/search",
        body={
            "query": "7319",
            "match_mode": "keyword",
            "selection": {"mode": "documents", "document_ids": [uploaded["document_id"]]},
        },
    ).json()
    assert search["items"] and "7319" in search["items"][0]["text"]
    trial.result["search"] = {"passed": True, "document_id": uploaded["document_id"]}
    trial.save()
    trial.ask(
        "uploaded_question",
        uploaded["document_id"],
        "本次 Docker 本地部署验收的编号是多少？",
        "7319",
    )
    agent_doc = next(i for i in current["items"] if i["path"] == "docs/AGENT_INTEGRATION.md")
    trial.ask(
        "existing_question",
        agent_doc["document_id"],
        "智能体单个任务的最长保留时间是多少分钟？",
        "30",
    )
    print("Actual retained-model answers and used citations verified.", flush=True)
    image = Image.new("RGB", (1200, 200), "white")
    ImageDraw.Draw(image).text(
        (40, 65),
        "DOCKER OCR 7319",
        font=ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 64),
        fill="black",
    )
    output = io.BytesIO()
    image.save(output, format="PNG")
    (PRIVATE / "docker-trial-7319.png").write_bytes(output.getvalue())
    ocr = trial.upload("docker-trial-7319.png", output.getvalue())
    result = trial.request(
        "POST",
        "/api/v1/knowledge/search",
        body={
            "query": "7319",
            "selection": {"mode": "documents", "document_ids": [ocr["document_id"]]},
        },
    ).json()
    assert result["items"] and any("7319" in item["text"] for item in result["items"])
    trial.result["ocr"] = {"passed": True, "document_id": ocr["document_id"]}
    trial.save()
    verify_office(trial)
    verify_agent(trial, uploaded)
    trial.result["passed"] = True
    trial.save()
    print(
        "Local Docker integration passed; receipt: data/restart-docker/local/integration.json",
        flush=True,
    )


def verify_office(trial):
    path = PRIVATE / "docker-trial-7319.doc"
    if not path.exists():
        # Generate a genuine legacy Word file inside Linux, then exercise normal intake.
        code = """
import base64, subprocess, tempfile
from pathlib import Path
with tempfile.TemporaryDirectory(prefix='docker-office-') as name:
    root = Path(name)
    source = root / 'trial.rtf'
    source.write_text(r'{\\rtf1\\ansi Docker legacy Office verification number 7319.}')
    subprocess.run(['/usr/bin/soffice', '--headless', '--nologo',
        '-env:UserInstallation=' + (root / 'profile').as_uri(),
        '--convert-to', 'doc:MS Word 97', '--outdir', name, str(source)],
        capture_output=True, check=True, timeout=60)
    print(base64.b64encode((root / 'trial.doc').read_bytes()).decode())
"""
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(ROOT / "compose.local.yaml"),
                "exec",
                "-T",
                "files",
                "python",
                "-c",
                code,
            ],
            capture_output=True,
            check=True,
            timeout=90,
        )
        path.write_bytes(base64.b64decode(result.stdout.strip(), validate=True))
    office = trial.upload(path.name, path.read_bytes())
    found = trial.request(
        "POST",
        "/api/v1/knowledge/search",
        body={
            "query": "7319",
            "selection": {"mode": "documents", "document_ids": [office["document_id"]]},
        },
    ).json()
    assert found["items"] and any("7319" in item["text"] for item in found["items"])
    trial.result["legacy_office"] = {"passed": True, "document_id": office["document_id"]}
    trial.save()


def verify_agent(trial, document):
    result = subprocess.run(
        [
            str(ROOT / "tmp/restart-tools/mcp-client/Scripts/python.exe"),
            str(ROOT / "scripts/verify_local_docker_agent.py"),
        ],
        input=json.dumps(
            {
                "token": oidc_token(trial.admin, client_id="rag-restart-agent"),
                **{name: document[name] for name in ("document_id", "version_id")},
                "sha256": trial.result["uploads"]["docker-trial-7319.md"]["sha256"],
            }
        ),
        text=True,
        capture_output=True,
        timeout=180,
        check=False,
    )
    if result.returncode:
        (PRIVATE / "agent-error.log").write_text(result.stderr, encoding="utf-8")
        raise ValueError("Official MCP client check failed; inspect its private receipt.")
    trial.result["mcp"] = {"passed": True}
    trial.save()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - keep credentials and provider responses private
        import traceback

        (PRIVATE / "integration-error.log").write_text(traceback.format_exc(), encoding="utf-8")
        print(f"Local integration failed: {type(exc).__name__}; inspect private receipts.")
        raise SystemExit(1) from None
