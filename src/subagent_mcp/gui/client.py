"""Admin API client for the control plane (SP-07).

The GUI never touches the daemon's objects directly (spec section 2): every
read and write goes through the loopback Admin API built in SP-06. This module
is deliberately Qt-free so the worker thread and headless tests share exactly
the same client.

All failures surface as :class:`AdminError` carrying the daemon's stable
``code`` and HTTP status, which the tabs render verbatim - the admin API's
error family never embeds secrets (SP-06).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

#: Where ``subagent-mcp --daemon`` serves the Admin API by default (SP-06).
DEFAULT_ADMIN_URL = "http://127.0.0.1:8766"
#: Longest a single admin call may take; model listing can be slow upstream.
DEFAULT_TIMEOUT_SEC = 60.0


class AdminError(RuntimeError):
    """One failed Admin API call (transport failure or JSON error payload)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        details: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.details = details or []

    @property
    def unreachable(self) -> bool:
        """True when the daemon could not be reached at all (no HTTP status)."""
        return self.status_code is None

    def __str__(self) -> str:
        text = super().__str__()
        if self.status_code is not None and self.code:
            return f"{text} [{self.status_code} {self.code}]"
        return text


def normalize_base_url(value: str | None) -> str:
    """``127.0.0.1:8766`` -> ``http://127.0.0.1:8766`` (trailing slash dropped)."""
    raw = (value or "").strip() or DEFAULT_ADMIN_URL
    if "://" not in raw:
        raw = "http://" + raw
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme or "http", parts.netloc, path, "", ""))


def error_from_response(response: httpx.Response) -> AdminError:
    """Build an :class:`AdminError` from the admin API's error envelope."""
    message = f"Admin API returned HTTP {response.status_code}"
    code: str | None = None
    details: list[dict[str, Any]] = []
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        raw_message = payload.get("error")
        if isinstance(raw_message, str) and raw_message:
            message = raw_message
        raw_code = payload.get("code")
        if isinstance(raw_code, str):
            code = raw_code
        raw_details = payload.get("details")
        if isinstance(raw_details, list):
            details = [item for item in raw_details if isinstance(item, dict)]
    return AdminError(
        message, status_code=response.status_code, code=code, details=details
    )


#: Fields of a profile payload the admin API accepts on write (server-only
#: keys such as ``has_api_key`` are stripped before a PUT).
PROFILE_WRITE_KEYS = (
    "id",
    "name",
    "provider",
    "connection",
    "response_policy",
    "defaults",
    "schema_version",
    "keyring_ref",
)


def profile_body(profile: dict[str, Any]) -> dict[str, Any]:
    """A profile payload reduced to the writable ``ProfileConfig`` fields."""
    return {key: profile[key] for key in PROFILE_WRITE_KEYS if key in profile}


class AdminClient:
    """Thin, synchronous Admin API client (one per worker thread)."""

    def __init__(
        self,
        base_url: str = DEFAULT_ADMIN_URL,
        *,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.token = (token or "").strip() or None
        self.timeout = float(timeout)
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            transport=transport,
        )

    # -- plumbing -------------------------------------------------------------

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> AdminClient:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: dict[str, Any] | None = None,
        raw: bool = False,
    ) -> Any:
        """One admin call; raises :class:`AdminError` on any failure."""
        try:
            response = self._client.request(
                method,
                path,
                json=body,
                params=params,
                headers=self.headers,
            )
        except httpx.HTTPError as exc:
            raise AdminError(
                f"Admin API unreachable at {self.base_url} ({type(exc).__name__})"
            ) from exc
        if response.status_code >= 400:
            raise error_from_response(response)
        if raw:
            return response.content
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise AdminError("Admin API returned a non-JSON body.") from exc

    # -- status & discovery ---------------------------------------------------

    def health(self) -> dict[str, Any]:
        return self.request("GET", "/health")

    def is_alive(self) -> bool:
        """True when a daemon answers ``/health`` (never raises)."""
        try:
            self.health()
        except AdminError:
            return False
        return True

    def status(self) -> dict[str, Any]:
        return self.request("GET", "/status")

    def interfaces(self) -> list[dict[str, Any]]:
        return list(self.request("GET", "/interfaces").get("interfaces", []))

    # -- profiles -------------------------------------------------------------

    def list_profiles(self) -> dict[str, Any]:
        """``{"active": id|None, "profiles": [...]}``."""
        return self.request("GET", "/profiles")

    def get_profile(self, profile_id: str) -> dict[str, Any]:
        return self.request("GET", f"/profiles/{profile_id}")["profile"]

    def create_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/profiles", body=profile)["profile"]

    def update_profile(self, profile_id: str, profile: dict[str, Any]) -> dict[str, Any]:
        return self.request("PUT", f"/profiles/{profile_id}", body=profile)["profile"]

    def delete_profile(self, profile_id: str) -> None:
        self.request("DELETE", f"/profiles/{profile_id}")

    def activate_profile(self, profile_id: str) -> dict[str, Any]:
        return self.request("POST", f"/profiles/{profile_id}/activate")

    def set_api_key(self, profile_id: str, api_key: str) -> dict[str, Any]:
        return self.request(
            "PUT", f"/profiles/{profile_id}/api-key", body={"api_key": api_key}
        )

    def delete_api_key(self, profile_id: str) -> dict[str, Any]:
        return self.request("DELETE", f"/profiles/{profile_id}/api-key")

    def list_models(self, profile_id: str) -> dict[str, Any]:
        """Live provider model listing (the GUI's "Test & Fetch Models")."""
        return self.request("GET", f"/profiles/{profile_id}/models")

    def import_profiles(
        self,
        bundle: dict[str, Any],
        *,
        password: str | None = None,
        collision: str = "rename",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"bundle": bundle, "collision": collision}
        if password:
            body["password"] = password
        return self.request("POST", "/profiles/import", body=body)

    def export_bundle(
        self,
        *,
        profile_ids: list[str] | None = None,
        password: str | None = None,
        embed_api_keys: bool = False,
    ) -> bytes:
        params: dict[str, Any] = {"embed_api_keys": "true" if embed_api_keys else "false"}
        if profile_ids:
            params["ids"] = ",".join(profile_ids)
        if password:
            params["password"] = password
        return self.request("GET", "/profiles/export", params=params, raw=True)

    # -- state & file-I/O ------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        return self.request("GET", "/state")

    def set_active_profile(self, profile_id: str | None) -> dict[str, Any]:
        return self.request("PUT", "/state/active-profile", body={"profile_id": profile_id})

    def get_file_io(self) -> dict[str, Any]:
        return self.request("GET", "/file-io")

    def set_file_io(self, policy: dict[str, Any]) -> dict[str, Any]:
        return self.request("PUT", "/file-io", body=policy)

    # -- listener ----------------------------------------------------------------

    def get_listener(self) -> dict[str, Any]:
        """Full listener status, token included (local control-plane view)."""
        return self.request("GET", "/listener")

    def start_listener(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("POST", "/listener/start", body=settings or {})

    def stop_listener(self) -> dict[str, Any]:
        return self.request("POST", "/listener/stop", body={})

    def rebind_listener(self, settings: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/listener/rebind", body=settings)

    def restart_listener(self) -> dict[str, Any]:
        return self.request("POST", "/listener/restart", body={})

    def regenerate_token(self, *, apply: bool = True) -> dict[str, Any]:
        return self.request(
            "POST", "/listener/regenerate-token", body={"apply": bool(apply)}
        )

    # -- queries -----------------------------------------------------------------

    def list_queries(self, *, status: str = "all", limit: int = 200) -> dict[str, Any]:
        return self.request(
            "GET", "/queries", params={"status": status, "limit": int(limit)}
        )

    def get_query(self, request_id: str) -> dict[str, Any]:
        """One record **with** its inspector detail (``include_detail=True``)."""
        return self.request("GET", f"/queries/{request_id}")["query"]

    def cancel_query(self, request_id: str) -> dict[str, Any]:
        return self.request("POST", f"/queries/{request_id}/cancel", body={})


__all__ = [
    "DEFAULT_ADMIN_URL",
    "DEFAULT_TIMEOUT_SEC",
    "AdminClient",
    "AdminError",
    "error_from_response",
    "normalize_base_url",
    "profile_body",
]
