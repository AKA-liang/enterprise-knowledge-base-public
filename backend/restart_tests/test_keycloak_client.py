from types import SimpleNamespace

import httpx
import pytest

from app.core.errors import ApiError
from app.services.keycloak import KeycloakAdminClient


def enabled_settings() -> SimpleNamespace:
    return SimpleNamespace(
        environment="test",
        auth_mode="dev",
        keycloak_admin_enabled=True,
        keycloak_base_url="https://identity.example.test",
        keycloak_realm="rag-restart",
        keycloak_admin_client_id="rag-admin-service",
        keycloak_admin_client_secret="test-secret",
    )


def test_t_admin_001_keycloak_user_uses_temporary_credential_and_forced_reset(monkeypatch):
    requests: list[tuple[str, dict]] = []

    def fake_post(url, **kwargs):
        requests.append((url, kwargs))
        if url.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "admin-token"})
        return httpx.Response(
            201,
            headers={
                "Location": "https://identity.example.test/admin/realms/rag-restart/users/user-123"
            },
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    subject = KeycloakAdminClient(enabled_settings()).create_user(
        username="new-user",
        email="new-user@example.com",
        display_name="新员工",
        temporary_password="temporary-pass-123",
    )

    assert subject == "user-123"
    token_request, create_request = requests
    assert token_request[1]["data"]["grant_type"] == "client_credentials"
    assert create_request[1]["headers"] == {"Authorization": "Bearer admin-token"}
    payload = create_request[1]["json"]
    assert payload["firstName"] == "新员工"
    assert payload["lastName"] == "新员工"
    assert payload["requiredActions"] == ["UPDATE_PASSWORD"]
    assert payload["credentials"] == [
        {"type": "password", "value": "temporary-pass-123", "temporary": True}
    ]


def test_t_admin_002_keycloak_profile_update_and_disable_contract(monkeypatch):
    updates: list[tuple[str, dict]] = []
    posts: list[tuple[str, dict]] = []

    def fake_post(url, **kwargs):
        posts.append((url, kwargs))
        if url.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "admin-token"})
        return httpx.Response(204)

    monkeypatch.setattr(httpx, "post", fake_post)

    def fake_put(url, **kwargs):
        updates.append((url, kwargs))
        return httpx.Response(204)

    monkeypatch.setattr(httpx, "put", fake_put)
    client = KeycloakAdminClient(enabled_settings())
    client.update_user("user-123", {"email": "renamed@example.com", "firstName": "已改名"})
    client.disable_user("user-123")

    assert updates[0][0].endswith("/admin/realms/rag-restart/users/user-123")
    assert updates[0][1]["json"] == {
        "email": "renamed@example.com",
        "firstName": "已改名",
    }
    assert updates[1][1]["json"] == {"enabled": False}
    assert posts[-1][0].endswith("/admin/realms/rag-restart/users/user-123/logout")
    assert posts[-1][1]["headers"] == {"Authorization": "Bearer admin-token"}


def test_t_admin_001_keycloak_conflict_uses_stable_error(monkeypatch):
    responses = iter(
        [
            httpx.Response(200, json={"access_token": "admin-token"}),
            httpx.Response(409),
        ]
    )
    monkeypatch.setattr(httpx, "post", lambda *_args, **_kwargs: next(responses))

    with pytest.raises(ApiError) as exc_info:
        KeycloakAdminClient(enabled_settings()).create_user(
            username="existing",
            email="existing@example.com",
            display_name="已存在",
            temporary_password="temporary-pass-123",
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "USER_ALREADY_EXISTS"


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("identity unavailable"),
        httpx.ReadTimeout("identity request timed out"),
    ],
)
def test_t_auth_001_keycloak_transport_failures_use_stable_error(monkeypatch, failure):
    def fake_post(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(httpx, "post", fake_post)

    with pytest.raises(ApiError) as exc_info:
        KeycloakAdminClient(enabled_settings()).create_user(
            username="new-user",
            email="new-user@example.com",
            display_name="新员工",
            temporary_password="temporary-pass-123",
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "IDENTITY_PROVIDER_UNAVAILABLE"


@pytest.mark.parametrize(
    "token_body",
    [b"not-json", b"{}", b'{"access_token": 1}'],
)
def test_t_auth_001_keycloak_malformed_token_response_uses_stable_error(monkeypatch, token_body):
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *_args, **_kwargs: httpx.Response(200, content=token_body),
    )

    with pytest.raises(ApiError) as exc_info:
        KeycloakAdminClient(enabled_settings()).create_user(
            username="new-user",
            email="new-user@example.com",
            display_name="新员工",
            temporary_password="temporary-pass-123",
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "IDENTITY_PROVIDER_UNAVAILABLE"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(200, json={"enabled": True}), True),
        (httpx.Response(200, json={"enabled": False}), False),
        (httpx.Response(404), None),
    ],
)
def test_t_auth_007_keycloak_enabled_status_lookup(monkeypatch, response, expected):
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *_args, **_kwargs: httpx.Response(200, json={"access_token": "admin-token"}),
    )
    monkeypatch.setattr(httpx, "get", lambda *_args, **_kwargs: response)

    assert KeycloakAdminClient(enabled_settings()).get_user_enabled("user-123") is expected


def test_t_admin_001_disabled_remote_admin_never_fabricates_production_users():
    settings = SimpleNamespace(
        environment="production",
        auth_mode="oidc",
        keycloak_admin_enabled=False,
    )

    with pytest.raises(ApiError) as exc_info:
        KeycloakAdminClient(settings).create_user(
            username="new-user",
            email="new-user@example.com",
            display_name="新员工",
            temporary_password="temporary-pass-123",
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "IDENTITY_PROVIDER_UNAVAILABLE"


def test_t_admin_002_keycloak_missing_profile_is_a_terminal_reconciliation_error(monkeypatch):
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *_args, **_kwargs: httpx.Response(200, json={"access_token": "admin-token"}),
    )
    monkeypatch.setattr(httpx, "put", lambda *_args, **_kwargs: httpx.Response(404))

    with pytest.raises(ApiError) as exc_info:
        KeycloakAdminClient(enabled_settings()).update_user(
            "missing-subject",
            {"firstName": "已不存在"},
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "IDENTITY_USER_NOT_FOUND"
