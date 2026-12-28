"""Minimal, locally configured harness adapters for agent-bus.

OpenCode uses its documented HTTP API. WorkBuddy and unknown harnesses are
explicit stubs; no CLI command is executed and no credential is created.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol


class AdapterUnavailable(RuntimeError):
    """The requested adapter operation is unsupported or not configured."""


class HarnessAdapter(Protocol):
    def status(self) -> dict[str, Any]: ...
    def list_sessions(self) -> Any: ...
    def prompt(self, session_id: str, text: str, *, message_id: str | None = None,
               resume: bool | None = None) -> Any: ...
    def wait(self, session_id: str) -> Any: ...
    def result(self, session_id: str) -> Any: ...
    def cancel(self, session_id: str) -> Any: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _safe_base_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("OpenCode URL must be an HTTP(S) origin")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("credentials must not be embedded in the OpenCode URL")
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise ValueError("OpenCode URL must contain only an origin")
    host = parsed.hostname.lower()
    allowed = host == "localhost"
    if not allowed:
        try:
            address = ipaddress.ip_address(host)
            allowed = address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")
        except ValueError:
            allowed = False
    if not allowed:
        raise ValueError("OpenCode URL must be loopback or a Tailnet IP")
    return f"{parsed.scheme}://{parsed.netloc}"


@dataclass
class OpenCodeHTTPAdapter:
    """OpenCode API client; password is supplied only from existing runtime env."""

    base_url: str | None = None
    password: str | None = field(default=None, repr=False)
    opener: Any = field(default=None, repr=False)
    timeout: float = 5.0

    def __post_init__(self) -> None:
        if self.base_url:
            self.base_url = _safe_base_url(self.base_url)
        if self.opener is None:
            self.opener = urllib.request.build_opener(_NoRedirect())

    @classmethod
    def from_environment(cls) -> "OpenCodeHTTPAdapter":
        # No defaults that trigger a network call: only an explicit server URL
        # and an already-present password enable a status request.
        return cls(
            base_url=os.environ.get("OPENCODE_SERVER_URL"),
            password=os.environ.get("OPENCODE_PASSWORD"),
        )

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        if not self.base_url:
            raise AdapterUnavailable("OpenCode blocked: OPENCODE_SERVER_URL is not configured")
        if not self.password:
            raise AdapterUnavailable("OpenCode blocked: existing OPENCODE_PASSWORD is unavailable")
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
        auth = base64.b64encode(("opencode:" + self.password).encode("utf-8")).decode("ascii")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Authorization": "Basic " + auth,
                "Content-Type": "application/json",
                "User-Agent": "agent-relay/5",
            },
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                status = response.status
                raw = response.read(1_000_000)
        except urllib.error.HTTPError as exc:
            raise AdapterUnavailable(f"OpenCode API request failed (HTTP {exc.code})") from None
        except Exception as exc:
            raise AdapterUnavailable(f"OpenCode API request failed ({type(exc).__name__})") from None
        if not 200 <= status < 300:
            raise AdapterUnavailable(f"OpenCode API request failed (HTTP {status})")
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise AdapterUnavailable("OpenCode API returned invalid JSON") from None

    @staticmethod
    def _session_path(session_id: str, suffix: str) -> str:
        if not isinstance(session_id, str) or not session_id or len(session_id) > 512:
            raise ValueError("session_id must be a non-empty bounded string")
        return "/api/session/" + urllib.parse.quote(session_id, safe="") + suffix

    def status(self) -> dict[str, Any]:
        info = self._request("GET", "/api/info")
        return {"ok": True, "adapter": "opencode", "server": info}

    def list_sessions(self) -> Any:
        return self._request("GET", "/api/session?limit=50&order=desc")

    def prompt(self, session_id: str, text: str, *, message_id: str | None = None,
               resume: bool | None = None) -> Any:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("prompt text must be non-empty")
        payload: dict[str, Any] = {"text": text}
        if message_id is not None:
            payload["id"] = message_id
        if resume is not None:
            payload["resume"] = resume
        return self._request("POST", self._session_path(session_id, "/prompt"), payload)

    def wait(self, session_id: str) -> Any:
        path = self._session_path(session_id, "/wait").replace(
            "/api/session/", "/api/experimental/session/")
        return self._request("POST", path)

    def result(self, session_id: str) -> Any:
        return self._request("GET", self._session_path(session_id, "/message"))

    def cancel(self, session_id: str) -> Any:
        path = self._session_path(session_id, "/interrupt") + "?resume=false"
        return self._request("POST", path)


class WorkBuddyStubAdapter:
    """Visible fallback stub; `codebuddy -c -p` is never invoked here."""

    def status(self) -> dict[str, Any]:
        return {
            "ok": False,
            "adapter": "workbuddy-stub",
            "detail": "fallback interface codebuddy -c -p is not invoked; provider and quota are unverified",
        }

    def _unavailable(self) -> None:
        raise AdapterUnavailable("WorkBuddy blocked: codebuddy -c -p fallback remains an unverified, non-executing stub")

    def list_sessions(self) -> Any:
        self._unavailable()

    def prompt(self, session_id: str, text: str, *, message_id: str | None = None,
               resume: bool | None = None) -> Any:
        self._unavailable()

    def wait(self, session_id: str) -> Any:
        self._unavailable()

    def result(self, session_id: str) -> Any:
        self._unavailable()

    def cancel(self, session_id: str) -> Any:
        self._unavailable()


class GenericStubAdapter:
    """Non-operational adapter for harnesses without an implemented driver."""

    def status(self) -> dict[str, Any]:
        return {"ok": False, "adapter": "generic-stub", "detail": "no generic harness driver configured"}

    def _unavailable(self) -> None:
        raise AdapterUnavailable("generic harness blocked: no driver configured")

    def list_sessions(self) -> Any:
        self._unavailable()

    def prompt(self, session_id: str, text: str, *, message_id: str | None = None,
               resume: bool | None = None) -> Any:
        self._unavailable()

    def wait(self, session_id: str) -> Any:
        self._unavailable()

    def result(self, session_id: str) -> Any:
        self._unavailable()

    def cancel(self, session_id: str) -> Any:
        self._unavailable()


def adapter_from_environment() -> HarnessAdapter:
    # OpenCode is the default driver; status remains blocked until an explicit
    # safe server origin and existing password are configured.
    kind = os.environ.get("AGENT_BUS_HARNESS", "opencode").strip().lower()
    if kind == "opencode":
        return OpenCodeHTTPAdapter.from_environment()
    if kind == "workbuddy":
        return WorkBuddyStubAdapter()
    return GenericStubAdapter()
