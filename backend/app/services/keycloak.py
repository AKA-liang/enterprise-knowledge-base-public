from typing import Protocol
from urllib.parse import quote
from uuid import uuid4

import httpx

from app.core.errors import ApiError

_IDENTITY_PROVIDER_UNAVAILABLE = "IDENTITY_PROVIDER_UNAVAILABLE"
_REQUEST_TIMEOUT_SECONDS = 10


def keycloak_name_fields(display_name: str) -> dict[str, str]:
    # The local model intentionally stores one display name, while Keycloak's
    # default user profile requires both fields before first login can finish.
    return {"firstName": display_name, "lastName": display_name}


class KeycloakConfiguration(Protocol):
    environment: str
    auth_mode: str
    keycloak_admin_enabled: bool
    keycloak_base_url: str
    keycloak_realm: str
    keycloak_admin_client_id: str
    keycloak_admin_client_secret: str


class KeycloakAdminClient:
    def __init__(self, settings: KeycloakConfiguration) -> None:
        self.settings = settings

    @staticmethod
    def _unavailable() -> ApiError:
        return ApiError(
            503,
            _IDENTITY_PROVIDER_UNAVAILABLE,
            "Identity service unavailable.",
        )

    def _local_stub_allowed(self) -> bool:
        return self.settings.environment in {"local", "test"} and self.settings.auth_mode == "dev"

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return getattr(httpx, method)(url, timeout=_REQUEST_TIMEOUT_SECONDS, **kwargs)
        except httpx.HTTPError as exc:
            raise self._unavailable() from exc

    def _require_remote_admin(self) -> None:
        if not self.settings.keycloak_admin_enabled:
            raise self._unavailable()

    def _access_token(self) -> str:
        self._require_remote_admin()
        response = self._request(
            "post",
            f"{self.settings.keycloak_base_url}/realms/{self.settings.keycloak_realm}"
            "/protocol/openid-connect/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.settings.keycloak_admin_client_id,
                "client_secret": self.settings.keycloak_admin_client_secret,
            },
        )
        if response.status_code != 200:
            raise self._unavailable()
        try:
            payload = response.json()
        except (TypeError, ValueError) as exc:
            raise self._unavailable() from exc
        access_token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(access_token, str) or not access_token:
            raise self._unavailable()
        return access_token

    def create_user(
        self,
        *,
        username: str,
        email: str,
        display_name: str,
        temporary_password: str,
    ) -> str:
        if not self.settings.keycloak_admin_enabled:
            if self._local_stub_allowed():
                return f"local:{uuid4()}"
            raise self._unavailable()
        token = self._access_token()
        response = self._request(
            "post",
            f"{self.settings.keycloak_base_url}/admin/realms/{self.settings.keycloak_realm}/users",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "username": username,
                "email": email,
                **keycloak_name_fields(display_name),
                "enabled": True,
                "requiredActions": ["UPDATE_PASSWORD"],
                "credentials": [
                    {"type": "password", "value": temporary_password, "temporary": True}
                ],
            },
        )
        if response.status_code == 409:
            raise ApiError(409, "USER_ALREADY_EXISTS", "The user already exists.")
        if response.status_code != 201:
            raise self._unavailable()
        location = response.headers.get("Location", "")
        subject = location.rsplit("/", 1)[-1]
        if not subject or subject == "users":
            raise self._unavailable()
        return subject

    def update_user(self, subject: str, payload: dict) -> None:
        if not self.settings.keycloak_admin_enabled:
            if not self._local_stub_allowed():
                raise self._unavailable()
            return
        token = self._access_token()
        response = self._request(
            "put",
            f"{self.settings.keycloak_base_url}/admin/realms/"
            f"{self.settings.keycloak_realm}/users/{quote(subject, safe='')}",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        if response.status_code == 404:
            raise ApiError(409, "IDENTITY_USER_NOT_FOUND", "The identity user is unavailable.")
        if response.status_code == 409:
            raise ApiError(409, "IDENTITY_USER_CONFLICT", "The identity user cannot be updated.")
        if response.status_code != 204:
            raise self._unavailable()

    def get_user_enabled(self, subject: str) -> bool | None:
        """Return None when Keycloak no longer has the user."""
        self._require_remote_admin()
        token = self._access_token()
        response = self._request(
            "get",
            f"{self.settings.keycloak_base_url}/admin/realms/"
            f"{self.settings.keycloak_realm}/users/{quote(subject, safe='')}",
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise self._unavailable()
        try:
            payload = response.json()
        except (TypeError, ValueError) as exc:
            raise self._unavailable() from exc
        enabled = payload.get("enabled") if isinstance(payload, dict) else None
        if not isinstance(enabled, bool):
            raise self._unavailable()
        return enabled

    def disable_and_logout_user(self, subject: str) -> None:
        if not self.settings.keycloak_admin_enabled:
            if not self._local_stub_allowed():
                raise self._unavailable()
            return
        token = self._access_token()
        encoded_subject = quote(subject, safe="")
        user_url = (
            f"{self.settings.keycloak_base_url}/admin/realms/"
            f"{self.settings.keycloak_realm}/users/{encoded_subject}"
        )
        disable_response = self._request(
            "put",
            user_url,
            headers={"Authorization": f"Bearer {token}"},
            json={"enabled": False},
        )
        if disable_response.status_code == 404:
            return
        if disable_response.status_code != 204:
            raise self._unavailable()
        logout_response = self._request(
            "post",
            f"{user_url}/logout",
            headers={"Authorization": f"Bearer {token}"},
        )
        if logout_response.status_code not in {204, 404}:
            raise self._unavailable()

    def disable_user(self, subject: str) -> None:
        self.disable_and_logout_user(subject)

    def enable_user(self, subject: str) -> None:
        """Enable an existing identity without changing profile fields."""
        if not self.settings.keycloak_admin_enabled:
            if not self._local_stub_allowed():
                raise self._unavailable()
            return
        self.update_user(subject, {"enabled": True})

    def delete_user(self, subject: str) -> None:
        if not self.settings.keycloak_admin_enabled:
            if not self._local_stub_allowed():
                raise self._unavailable()
            return
        token = self._access_token()
        response = self._request(
            "delete",
            f"{self.settings.keycloak_base_url}/admin/realms/"
            f"{self.settings.keycloak_realm}/users/{quote(subject, safe='')}",
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code not in {204, 404}:
            raise self._unavailable()
