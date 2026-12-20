from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.errors import ApiError
from app.restart import security
from app.restart.application import create_app
from app.restart.identity import IdentityUnknown, RestartIdentityProvider


def provider(runtime, monkeypatch, *, failure=None, email_required=False, user_editable=False):
    settings = runtime.settings.model_copy(
        update={"keycloak_admin_client_secret": SecretStr("test-only-provider-secret")}
    )
    adapter = RestartIdentityProvider(settings)
    monkeypatch.setattr(adapter.admin, "_access_token", lambda: "test-access-token")
    requests = []
    created = {}

    def transport(method, url, **kwargs):
        requests.append((method, url, kwargs))
        if method == "post" and url == adapter.users_url:
            if failure == "unknown":
                raise ApiError(503, "IDENTITY_PROVIDER_UNAVAILABLE", "internal detail")
            if failure == "bad_password":
                return httpx.Response(400, json={"error": "must-not-forward-private-password"})
            created.update(kwargs["json"])
            return httpx.Response(201, headers={"Location": adapter.users_url + "/created-subject"})
        if url.endswith("/profile"):
            return httpx.Response(
                200,
                json={
                    "attributes": [
                        {
                            "name": "email",
                            **({"required": {"roles": ["user"]}} if email_required else {}),
                        },
                        *[
                            {
                                "name": name,
                                "permissions": {
                                    "view": ["admin"],
                                    "edit": ["admin", "user"] if user_editable else ["admin"],
                                },
                            }
                            for name in ("rag_restart_operation", "rag_restart_instance")
                        ],
                    ]
                },
            )
        if url.endswith("/created-subject"):
            return httpx.Response(200, json={"id": "created-subject", **created})
        return httpx.Response(
            200,
            json={
                "duplicateEmailsAllowed": True,
                "loginWithEmailAllowed": False,
                "registrationEmailAsUsername": False,
                "registrationAllowed": False,
                "editUsernameAllowed": False,
            },
        )

    monkeypatch.setattr(adapter.admin, "_request", transport)
    return adapter, requests


def test_adapter_uses_canonical_username_no_placeholder_email_and_verifies_created_subject(
    runtime, monkeypatch
):
    adapter, requests = provider(runtime, monkeypatch)
    external = adapter.create(
        operation_id="original-operation",
        username=" Ａｌｉｃｅ ",
        display_name="Alice",
        email=None,
        password="private-password",
    )
    posted = next(kwargs["json"] for method, url, kwargs in requests if method == "post")
    assert posted["username"] == "alice" and "email" not in posted
    assert posted["credentials"][0]["temporary"] is True
    assert external.username == "alice" and external.operation_id == "original-operation"
    assert requests[-1][1].endswith("/created-subject")


@pytest.mark.parametrize("option", ["email_required", "user_editable"])
def test_adapter_blocks_identity_policy_that_breaks_contacts_or_binding_proof(
    runtime, monkeypatch, option
):
    adapter, requests = provider(runtime, monkeypatch, **{option: True})
    with pytest.raises(ApiError) as error:
        adapter.create(
            operation_id="op",
            username="alice",
            display_name="Alice",
            email=None,
            password="private",
        )
    assert error.value.code == "IDENTITY_CONFIGURATION_INVALID"
    assert not any(method == "post" for method, *_ in requests)


def test_adapter_distinguishes_unknown_mutation_and_definite_rejection(runtime, monkeypatch):
    adapter, _ = provider(runtime, monkeypatch, failure="unknown")
    with pytest.raises(IdentityUnknown):
        adapter.create(
            operation_id="op",
            username="alice",
            display_name="Alice",
            email=None,
            password="private",
        )
    adapter, _ = provider(runtime, monkeypatch, failure="bad_password")
    with pytest.raises(ApiError) as error:
        adapter.create(
            operation_id="op",
            username="alice",
            display_name="Alice",
            email=None,
            password="private",
        )
    assert error.value.status_code == 400
    assert "private-password" not in error.value.message


@pytest.mark.parametrize(
    "value",
    [
        [],
        {"id": 17, "username": "x", "enabled": True},
        {"id": "s", "username": "x", "enabled": "true"},
    ],
)
def test_malformed_identity_is_not_trusted(value):
    with pytest.raises(ApiError) as error:
        RestartIdentityProvider._identity(value)
    assert error.value.code == "DEPENDENCY_UNAVAILABLE"


def test_oidc_checks_signature_audience_current_subject_and_ignores_claimed_roles(
    runtime, create_account, monkeypatch
):
    from time import time

    employee = create_account("ordinary")
    from app.restart.models import User

    with runtime.factory() as db:
        subject = db.get(User, employee["id"]).idp_subject
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        security,
        "jwks",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key()),
        ),
    )
    settings = runtime.settings.model_copy(update={"auth_mode": "oidc"})
    app = create_app(settings, engine=runtime.engine, provider=runtime.provider)
    claims = {
        "sub": subject,
        "iss": settings.oidc_issuer,
        "aud": settings.oidc_audience,
        "iat": int(time()),
        "exp": int(time()) + 300,
        "roles": ["system_admin"],
    }
    token = jwt.encode(claims, key, algorithm="RS256")
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/v1/me", headers=headers).status_code == 200
        assert client.get("/api/v1/admin/accounts", headers=headers).status_code == 403
        wrong = jwt.encode({**claims, "aud": "wrong-audience"}, key, algorithm="RS256")
        assert (
            client.get("/api/v1/me", headers={"Authorization": f"Bearer {wrong}"}).status_code
            == 401
        )
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        wrong = jwt.encode(claims, other_key, algorithm="RS256")
        assert (
            client.get("/api/v1/me", headers={"Authorization": f"Bearer {wrong}"}).status_code
            == 401
        )
        runtime.provider.set_enabled(subject, False)
        assert client.get("/api/v1/me", headers=headers).status_code == 401
