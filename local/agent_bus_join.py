"""Safe `agent-bus join` implementation for the existing Sandbox services.

The only service-changing operation is `systemctl start` on the three fixed
units below. Dry-run is entirely offline; live checks are read-only except for
starting an enabled unit that is not active.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from harness_adapters import AdapterUnavailable, adapter_from_environment

UNITS = (
    "manus-agent-bus-daemon.service",
    "muse-cue-whatsapp-poller.service",
    "cue-tailnet-queue-consumer.service",
)
HEALTH_URL = "http://100.65.29.63:47130/health"
EXPECTED_AGENT = "muse:vm:manus"
EXPECTED_TAILSCALE_IP = "100.65.29.63"
MAILBOX_URL = "https://agent-relay-mailbox.lmntofu.workers.dev/relay/status"
MAILBOX_AGENT_ID = "muse:vm:cue-whatsapp"
MAILBOX_USER_AGENT = "agent-relay/5"
MAILBOX_TOKEN_PATH = Path.home() / ".local/state/manus-agent-bus-daemon/cue-whatsapp-token"
CONSUMER_STATE_PATH = Path.home() / ".local/state/manus-agent-bus-daemon/cue-wake-consumer/state.json"
MINIMUM_CURSOR = 68


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def dry_run_lines() -> list[str]:
    return [
        "DRY-RUN: no services, network endpoints, mailbox token, or state files were accessed",
        "Would start only enabled, inactive units in order: " + ", ".join(UNITS),
        f"Would GET tailnet health: {HEALTH_URL}",
        "Would GET authenticated mailbox status for muse:vm:cue-whatsapp (User-Agent: agent-relay/5)",
        f"Would read consumer cursor: {CONSUMER_STATE_PATH}",
        "Would inspect the selected adapter status only; no prompts, jobs, or harness commands",
        "No enable, restart, stop, configuration, or credential changes",
    ]


def _run_command(command: list[str], timeout: float = 8.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)


def _command_result(command_runner: Callable[..., Any], args: list[str]) -> tuple[int, str, str]:
    try:
        result = command_runner(args, timeout=8)
    except Exception as exc:
        return 127, "", type(exc).__name__
    return int(result.returncode), str(result.stdout or "").strip(), str(result.stderr or "").strip()


def _open_json(opener: Any, url: str, headers: dict[str, str], timeout: float = 5.0) -> tuple[int, Any]:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(256_000)
            code = int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code), None
    except Exception as exc:
        raise RuntimeError(f"request failed ({type(exc).__name__})") from None
    if not 200 <= code < 300:
        return code, None
    try:
        return code, json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("endpoint returned invalid JSON") from None


def _read_private_token(path: Path) -> str:
    try:
        info = path.lstat()
    except OSError:
        raise RuntimeError("authorized mailbox token file is unavailable") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise RuntimeError("authorized mailbox token file failed owner/type/permission checks")
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise RuntimeError("authorized mailbox token is missing or invalid")
    return token


def _read_cursor(path: Path) -> int:
    try:
        info = path.lstat()
    except OSError:
        raise RuntimeError("consumer state file is unavailable") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise RuntimeError("consumer state file failed owner/type/permission checks")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("consumer state file is invalid") from None
    cursor = state.get("cursor") if isinstance(state, dict) else None
    if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < MINIMUM_CURSOR:
        raise RuntimeError("consumer cursor is missing or below the verified start sequence")
    return cursor


def _check_services(command_runner: Callable[..., Any], lines: list[str], blockers: list[str]) -> None:
    if sys.platform != "linux":
        blockers.append("Linux systemd is unavailable on this platform; no service commands were run")
        return
    enabled: dict[str, bool] = {}
    for unit in UNITS:
        code, out, _err = _command_result(command_runner, ["systemctl", "is-enabled", unit])
        enabled[unit] = code == 0 and out == "enabled"
        if not enabled[unit]:
            blockers.append(f"{unit}: expected is-enabled=enabled, observed {out or 'unavailable'}")
    for unit in UNITS:
        if not enabled[unit]:
            continue
        code, out, _err = _command_result(command_runner, ["systemctl", "is-active", unit])
        if code == 0 and out == "active":
            lines.append(f"service {unit}: active, enabled")
            continue
        start = ["systemctl", "start", unit]
        if os.geteuid() != 0:
            start = ["sudo", "-n", *start]
        start_code, _start_out, _start_err = _command_result(command_runner, start)
        if start_code != 0:
            blockers.append(f"{unit}: start failed (exit {start_code}); no restart or enable attempted")
            continue
        verify_code, verify_out, _verify_err = _command_result(
            command_runner, ["systemctl", "is-active", unit])
        if verify_code == 0 and verify_out == "active":
            lines.append(f"service {unit}: started, active, enabled")
        else:
            blockers.append(f"{unit}: expected active after start, observed {verify_out or 'unavailable'}")


def _check_health(opener: Any, lines: list[str], blockers: list[str]) -> None:
    try:
        code, data = _open_json(opener, HEALTH_URL, {
            "Accept": "application/json", "User-Agent": MAILBOX_USER_AGENT,
        })
        if code != 200:
            blockers.append(f"tailnet health: HTTP {code}")
        elif (not isinstance(data, dict) or data.get("ok") is not True
              or data.get("agent_id") != EXPECTED_AGENT
              or data.get("tailscale_ip") != EXPECTED_TAILSCALE_IP):
            blockers.append("tailnet health: endpoint identity or health fields did not match")
        else:
            lines.append("tailnet health: ok=true, identity verified")
    except RuntimeError as exc:
        blockers.append(f"tailnet health: {exc}")


def _check_mailbox(opener: Any, token_path: Path, lines: list[str], blockers: list[str]) -> None:
    try:
        token = _read_private_token(token_path)
        code, data = _open_json(opener, MAILBOX_URL, {
            "Accept": "application/json",
            "Authorization": "Bearer " + token,
            "User-Agent": MAILBOX_USER_AGENT,
        })
        if code != 200:
            blockers.append(f"mailbox status: HTTP {code}")
            return
        daemons = data.get("daemons") if isinstance(data, dict) else None
        if not isinstance(daemons, dict):
            blockers.append("mailbox status: missing daemons object")
            return
        daemon = daemons.get(MAILBOX_AGENT_ID)
        if not isinstance(daemon, dict):
            blockers.append(f"mailbox status: missing daemon {MAILBOX_AGENT_ID}")
        elif daemon.get("fresh") is not True:
            blockers.append(f"mailbox status: {MAILBOX_AGENT_ID} fresh={daemon.get('fresh')!r}")
        else:
            lines.append(f"mailbox {MAILBOX_AGENT_ID}: fresh=true busy={daemon.get('busy')!r}")
    except RuntimeError as exc:
        blockers.append(f"mailbox status: {exc}")


def _check_cursor(state_path: Path, lines: list[str], blockers: list[str]) -> None:
    try:
        cursor = _read_cursor(state_path)
        lines.append(f"consumer cursor: {cursor}")
    except RuntimeError as exc:
        blockers.append(f"consumer cursor: {exc}")


def _check_adapter(adapter: Any, lines: list[str], blockers: list[str]) -> None:
    try:
        state = adapter.status()
    except AdapterUnavailable as exc:
        blockers.append(str(exc))
        return
    except Exception as exc:
        blockers.append(f"harness adapter status failed ({type(exc).__name__})")
        return
    if not isinstance(state, dict) or state.get("ok") is not True:
        detail = state.get("detail", "adapter is not ready") if isinstance(state, dict) else "invalid adapter status"
        blockers.append(f"harness adapter: {detail}")
    else:
        lines.append(f"harness adapter: {state.get('adapter', 'configured')} status=ok")


def run_join(*, dry_run: bool = False, command_runner: Callable[..., Any] = _run_command,
             opener: Any = None, token_path: Path = MAILBOX_TOKEN_PATH,
             state_path: Path = CONSUMER_STATE_PATH, adapter: Any = None) -> tuple[int, list[str]]:
    """Run the join checks; dry-run has no service, file, endpoint or adapter I/O."""
    if dry_run:
        return 0, dry_run_lines()
    if sys.platform != "linux":
        return 2, ["BLOCKED: Linux systemd join is available only on Linux; no service commands were run"]
    if opener is None:
        opener = urllib.request.build_opener(_NoRedirect())
    if adapter is None:
        adapter = adapter_from_environment()
    lines = ["JOIN: idempotent, non-destructive checks"]
    blockers: list[str] = []
    _check_services(command_runner, lines, blockers)
    _check_health(opener, lines, blockers)
    _check_mailbox(opener, token_path, lines, blockers)
    _check_cursor(state_path, lines, blockers)
    _check_adapter(adapter, lines, blockers)
    if blockers:
        lines.extend("BLOCKED: " + item for item in blockers)
        return 2, lines
    lines.append("GREEN: all authorized service, health, mailbox, cursor, and adapter checks passed")
    return 0, lines
