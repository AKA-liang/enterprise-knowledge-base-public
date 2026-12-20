"""Only configured retrieval services receive requests, never arbitrary page hosts."""

import ipaddress
from urllib.parse import urlsplit

import httpx

from app.core.errors import ApiError


def public_url(value):
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (
            parsed.scheme not in {"https", "http"}
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or parsed.port not in {None, 80, 443}
            or any(ord(c) < 33 for c in value)
            or host.lower() in {"localhost", "metadata.google.internal"}
            or host.lower().endswith((".localhost", ".local", ".internal"))
            or "." not in host
        ):
            raise ValueError
        try:
            address = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError
        return value
    except (TypeError, ValueError) as exc:
        raise ApiError(503, "WEB_RESPONSE_INVALID", "An unsafe web source was rejected.") from exc


class WebProvider:
    evidence_kind = "real"

    def __init__(self, settings, *, transport=None):
        self.settings, self.transport = settings, transport

    def post(self, action, body):
        s = self.settings
        if s.web_provider_mode == "unavailable" or not s.web_base_url:
            raise ApiError(503, "WEB_NOT_CONFIGURED", "No web retrieval service is configured.")
        base = urlsplit(s.web_base_url)
        loopback = base.hostname in {"127.0.0.1", "::1", "localhost"}
        if (
            base.username is not None
            or base.password is not None
            or base.query
            or base.fragment
            or not base.hostname
            or (
                base.scheme != "https"
                and not (s.environment in {"local", "test"} and loopback and base.scheme == "http")
            )
        ):
            raise ApiError(503, "WEB_NOT_CONFIGURED", "Invalid configured retrieval service.")
        headers = {}
        if s.web_api_key.get_secret_value():
            headers["Authorization"] = "Bearer " + s.web_api_key.get_secret_value()
        try:
            with (
                httpx.Client(
                    timeout=s.web_timeout_seconds,
                    transport=self.transport,
                    follow_redirects=False,
                    trust_env=False,
                ) as client,
                client.stream(
                    "POST", s.web_base_url.rstrip("/") + "/" + action, json=body, headers=headers
                ) as response,
            ):
                if response.status_code != 200:
                    raise ApiError(503, "WEB_UNAVAILABLE", "Web retrieval did not complete.")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > s.web_max_response_bytes:
                        raise ApiError(
                            503, "WEB_RESPONSE_INVALID", "Web response exceeds its limit."
                        )
                import json

                return json.loads(data)
        except ApiError:
            raise
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise ApiError(503, "WEB_UNAVAILABLE", "Web retrieval did not complete.") from exc

    def search(self, query):
        value = self.post(
            "search",
            {
                "query": query,
                "count": self.settings.web_result_limit,
                "need_content": False,
            },
        )
        try:
            rows = value["results"]
            if not isinstance(rows, list) or len(rows) > self.settings.web_result_limit:
                raise ValueError
            result = []
            for row in rows:
                title, text = row["title"], row["snippet"]
                if not isinstance(title, str) or not isinstance(text, str):
                    raise ValueError
                if not title.strip() or len(title) > 512 or not text.strip() or len(text) > 8000:
                    raise ValueError
                result.append({"title": title, "url": public_url(row["url"]), "snippet": text})
            return result
        except (KeyError, TypeError, ValueError) as exc:
            raise ApiError(
                503, "WEB_RESPONSE_INVALID", "No valid search evidence returned."
            ) from exc

    def fetch(self, url):
        value = self.post("fetch", {"url": public_url(url)})
        # Search/Fetch's bare Markdown response cannot attest completeness or
        # usage rights. A trusted retrieval adapter must provide both explicitly.
        if self.settings.web_provider_mode != "verified_http" or not isinstance(value, dict):
            raise ApiError(409, "WEB_BODY_UNVERIFIED", "Complete retainable body is unverified.")
        if value.get("retention_allowed") is not True:
            raise ApiError(409, "WEB_RETENTION_FORBIDDEN", "This source cannot be retained.")
        if value.get("complete") is not True or value.get("url") != url:
            raise ApiError(409, "WEB_BODY_UNVERIFIED", "Complete body identity is unverified.")
        body = value.get("content")
        proof = value.get("evidence_ref")
        if not isinstance(body, str) or not body.strip() or not isinstance(proof, str) or not proof:
            raise ApiError(409, "WEB_BODY_UNVERIFIED", "Complete body evidence is missing.")
        if len(proof) > 200 or len(body.encode()) > self.settings.upload_max_bytes:
            raise ApiError(413, "UPLOAD_SIZE_LIMIT", "The retained body exceeds its limit.")
        return body, proof
