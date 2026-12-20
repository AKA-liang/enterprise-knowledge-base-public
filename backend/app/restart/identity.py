from dataclasses import dataclass
from urllib.parse import quote

from app.core.errors import ApiError
from app.restart.config import RestartSettings
from app.restart.schemas import login_key
from app.services.keycloak import KeycloakAdminClient, keycloak_name_fields


class IdentityUnknown(Exception):
    """A remote mutation may have committed; never replay it as a new create."""


@dataclass(frozen=True)
class ExternalIdentity:
    subject: str
    username: str
    enabled: bool
    operation_id: str | None = None
    instance_id: str | None = None


@dataclass
class AdminConfiguration:
    keycloak_base_url: str
    keycloak_realm: str
    keycloak_admin_client_id: str
    keycloak_admin_client_secret: str
    environment: str = "production"
    auth_mode: str = "oidc"
    keycloak_admin_enabled: bool = True


class RestartIdentityProvider:
    def __init__(self, settings: RestartSettings):
        self.settings = settings
        self.admin = KeycloakAdminClient(
            AdminConfiguration(
                keycloak_base_url=settings.keycloak_base_url.rstrip("/"),
                keycloak_realm=settings.keycloak_realm,
                keycloak_admin_client_id=settings.keycloak_admin_client_id,
                keycloak_admin_client_secret=settings.keycloak_admin_client_secret.get_secret_value(),
            )
        )

    @property
    def users_url(self) -> str:
        return (
            f"{self.admin.settings.keycloak_base_url}/admin/realms/"
            f"{quote(self.settings.keycloak_realm, safe='')}/users"
        )

    def _headers(self) -> dict[str, str]:
        if not self.settings.keycloak_admin_client_secret.get_secret_value():
            raise ApiError(
                503, "DEPENDENCY_UNAVAILABLE", "Identity administration is not configured."
            )
        try:
            token = self.admin._access_token()
        except ApiError as exc:
            raise ApiError(
                503, "DEPENDENCY_UNAVAILABLE", "Identity administration unavailable."
            ) from exc
        return {"Authorization": f"Bearer {token}"}

    def _request(self, method: str, url: str, **kwargs):
        try:
            return self.admin._request(method, url, **kwargs)
        except ApiError as exc:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Identity service unavailable.") from exc

    @staticmethod
    def _json(response):
        try:
            return response.json()
        except ValueError as exc:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Invalid identity response.") from exc

    def verify_realm_policy(self, headers: dict[str, str]) -> None:
        response = self._request("get", self.users_url.rsplit("/users", 1)[0], headers=headers)
        if response.status_code != 200:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Cannot verify identity realm policy.")
        try:
            body = self._json(response)
            valid = (
                body.get("duplicateEmailsAllowed") is True
                and body.get("loginWithEmailAllowed") is False
                and body.get("registrationEmailAsUsername") is False
                and body.get("registrationAllowed") is False
                and body.get("editUsernameAllowed") is False
            )
        except (ValueError, AttributeError) as exc:
            raise ApiError(
                503, "DEPENDENCY_UNAVAILABLE", "Invalid identity configuration."
            ) from exc
        if not valid:
            raise ApiError(
                503, "IDENTITY_CONFIGURATION_INVALID", "Use username-only restart identity."
            )
        profile_response = self._request("get", f"{self.users_url}/profile", headers=headers)
        if profile_response.status_code != 200:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Cannot verify identity profile policy.")
        profile = self._json(profile_response)
        if not isinstance(profile, dict) or not isinstance(profile.get("attributes"), list):
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Invalid identity profile policy.")
        attributes = {
            a.get("name"): a
            for a in profile["attributes"]
            if isinstance(a, dict) and isinstance(a.get("name"), str)
        }
        if attributes.get("email", {}).get("required"):
            raise ApiError(503, "IDENTITY_CONFIGURATION_INVALID", "Contact email must be optional.")
        for name in ("rag_restart_operation", "rag_restart_instance"):
            permissions = attributes.get(name, {}).get("permissions", {})
            if not isinstance(permissions, dict) or not all(
                isinstance(permissions.get(field), list) for field in ("view", "edit")
            ):
                raise ApiError(
                    503, "IDENTITY_CONFIGURATION_INVALID", "Invalid binding permissions."
                )
            if "admin" not in permissions.get("view", []) or set(permissions.get("edit", [])) != {
                "admin"
            }:
                raise ApiError(
                    503, "IDENTITY_CONFIGURATION_INVALID", "Use admin-only binding attributes."
                )

    @staticmethod
    def _identity(body: dict) -> ExternalIdentity:
        if not isinstance(body, dict) or not isinstance(body.get("attributes", {}), dict):
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Invalid identity response.")
        attributes = body.get("attributes") or {}

        def first(name):
            values = attributes.get(name)
            return (
                values[0]
                if (isinstance(values, list) and len(values) == 1 and isinstance(values[0], str))
                else None
            )

        try:
            if (
                not isinstance(body["enabled"], bool)
                or not isinstance(body["id"], str)
                or not body["id"]
                or len(body["id"]) > 255
                or not isinstance(body["username"], str)
                or not body["username"]
            ):
                raise ValueError
            return ExternalIdentity(
                subject=body["id"],
                username=body["username"],
                enabled=body["enabled"],
                operation_id=first("rag_restart_operation"),
                instance_id=first("rag_restart_instance"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Invalid identity response.") from exc

    def get(self, subject: str) -> ExternalIdentity | None:
        response = self._request(
            "get",
            f"{self.users_url}/{quote(subject, safe='')}",
            headers=self._headers(),
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Cannot verify identity.")
        return self._identity(self._json(response))

    def find(self, username: str) -> ExternalIdentity | None:
        response = self._request(
            "get",
            self.users_url,
            headers=self._headers(),
            params={"username": login_key(username), "exact": "true"},
        )
        if response.status_code != 200:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Cannot reconcile identity.")
        body = self._json(response)
        if not isinstance(body, list) or len(body) > 1:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Ambiguous identity response.")
        return self._identity(body[0]) if body else None

    def create(
        self,
        *,
        operation_id: str,
        username: str,
        display_name: str,
        email: str | None,
        password: str,
        temporary: bool = True,
    ) -> ExternalIdentity:
        headers = self._headers()
        self.verify_realm_policy(headers)
        payload = {
            "username": login_key(username),
            "enabled": True,
            **keycloak_name_fields(display_name),
            "requiredActions": ["UPDATE_PASSWORD"] if temporary else [],
            "attributes": {
                "rag_restart_operation": [operation_id],
                "rag_restart_instance": [self.settings.instance_id],
            },
            "credentials": [{"type": "password", "value": password, "temporary": temporary}],
        }
        if email is not None:
            payload["email"] = email
        try:
            response = self._request("post", self.users_url, headers=headers, json=payload)
        except ApiError as exc:
            raise IdentityUnknown from exc
        if response.status_code == 409:
            raise ApiError(409, "USERNAME_ALREADY_EXISTS", "The username is already in use.")
        if response.status_code == 400:
            # Provider diagnostics may include credentials. Never forward them.
            raise ApiError(400, "VALIDATION_ERROR", "The identity service rejected the account.")
        if response.status_code != 201:
            raise IdentityUnknown
        subject = response.headers.get("Location", "").rsplit("/", 1)[-1]
        if not subject or subject == "users":
            raise IdentityUnknown
        try:
            created = self.get(subject)
        except ApiError as exc:
            raise IdentityUnknown from exc
        if created is None:
            raise IdentityUnknown
        return created

    def set_enabled(self, subject: str, enabled: bool) -> None:
        # Resolve credentials before the mutating request, distinguishing a known
        # pre-request failure from an unknown result after sending the mutation.
        headers = self._headers()
        try:
            response = self._request(
                "put",
                f"{self.users_url}/{quote(subject, safe='')}",
                headers=headers,
                json={"enabled": enabled},
            )
            if response.status_code != 204:
                raise IdentityUnknown
            if not enabled:
                logout = self._request(
                    "post",
                    f"{self.users_url}/{quote(subject, safe='')}/logout",
                    headers=headers,
                )
                if logout.status_code not in {204, 404}:
                    raise IdentityUnknown
        except ApiError as exc:
            raise IdentityUnknown from exc
