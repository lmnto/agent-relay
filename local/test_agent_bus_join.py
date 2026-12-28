import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_bus_join as join


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return json.dumps(self.payload).encode("utf-8")


class RecordingOpener:
    def __init__(self):
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        if request.full_url == join.HEALTH_URL:
            return FakeResponse({
                "ok": True,
                "agent_id": join.EXPECTED_AGENT,
                "tailscale_ip": join.EXPECTED_TAILSCALE_IP,
            })
        if request.full_url == join.MAILBOX_URL:
            return FakeResponse({"daemons": {
                join.MAILBOX_AGENT_ID: {"fresh": True, "busy": False},
            }})
        raise AssertionError("unexpected URL")


class FakeCommandRunner:
    def __init__(self, disabled=()):
        self.disabled = set(disabled)
        self.active = {unit: unit != join.UNITS[1] for unit in join.UNITS}
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        unit = args[-1]
        if args[:2] == ["systemctl", "is-enabled"]:
            enabled = unit not in self.disabled
            return type("Result", (), {
                "returncode": 0 if enabled else 1,
                "stdout": "enabled" if enabled else "disabled",
                "stderr": "",
            })()
        if args[:2] == ["systemctl", "is-active"]:
            active = self.active[unit]
            return type("Result", (), {
                "returncode": 0 if active else 3,
                "stdout": "active" if active else "inactive",
                "stderr": "",
            })()
        if args[-2] == "start" and args[-1] in join.UNITS:
            self.active[unit] = True
            return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        raise AssertionError("unexpected system command: " + repr(args))


class ReadyAdapter:
    def __init__(self):
        self.calls = 0

    def status(self):
        self.calls += 1
        return {"ok": True, "adapter": "mock"}


class JoinTests(unittest.TestCase):
    def test_dry_run_is_pure_and_never_touches_services_network_files_or_adapter(self):
        def fail(*_args, **_kwargs):
            raise AssertionError("dry-run performed I/O")

        adapter = ReadyAdapter()
        code, lines = join.run_join(
            dry_run=True,
            command_runner=fail,
            opener=fail,
            token_path=Path("/path/that/does/not/exist"),
            state_path=Path("/path/that/does/not/exist"),
            adapter=adapter,
        )
        self.assertEqual(code, 0)
        self.assertTrue(lines[0].startswith("DRY-RUN:"))
        self.assertIn(", ".join(join.UNITS), lines[1])
        self.assertEqual(adapter.calls, 0)

    def test_read_only_checks_start_only_the_inactive_authorized_service(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token_path = root / "mailbox-token"
            token_path.write_text("t" * 48, encoding="utf-8")
            token_path.chmod(0o600)
            state_path = root / "consumer-state.json"
            state_path.write_text(json.dumps({"cursor": 95}), encoding="utf-8")
            state_path.chmod(0o600)
            command_runner = FakeCommandRunner()
            opener = RecordingOpener()
            adapter = ReadyAdapter()
            with patch.object(join.os, "geteuid", return_value=1000):
                code, lines = join.run_join(
                    command_runner=command_runner,
                    opener=opener,
                    token_path=token_path,
                    state_path=state_path,
                    adapter=adapter,
                )

        self.assertEqual(code, 0, lines)
        self.assertIn("GREEN: all authorized service, health, mailbox, cursor, and adapter checks passed", lines)
        self.assertIn("consumer cursor: 95", lines)
        self.assertEqual(adapter.calls, 1)
        starts = [call for call in command_runner.calls if "start" in call]
        self.assertEqual(starts, [["sudo", "-n", "systemctl", "start", join.UNITS[1]]])
        self.assertTrue(all(call[0] in ("systemctl", "sudo") for call in command_runner.calls))
        for call in command_runner.calls:
            if call[0] == "systemctl":
                self.assertIn(call[-1], join.UNITS)
            else:
                self.assertEqual(call[-3:], ["systemctl", "start", join.UNITS[1]])
        requests = [request for request, _timeout in opener.requests]
        self.assertEqual([request.get_method() for request in requests], ["GET", "GET"])
        self.assertEqual(requests[1].get_header("User-agent"), join.MAILBOX_USER_AGENT)
        self.assertEqual(requests[1].get_header("Authorization"), "Bearer " + "t" * 48)
        self.assertNotIn("t" * 48, "\n".join(lines))

    def test_disabled_unit_is_reported_and_never_started_or_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token_path = root / "mailbox-token"
            token_path.write_text("t" * 48, encoding="utf-8")
            token_path.chmod(0o600)
            state_path = root / "consumer-state.json"
            state_path.write_text(json.dumps({"cursor": 95}), encoding="utf-8")
            state_path.chmod(0o600)
            runner = FakeCommandRunner(disabled=(join.UNITS[1],))
            with patch.object(join.os, "geteuid", return_value=1000):
                code, lines = join.run_join(
                    command_runner=runner,
                    opener=RecordingOpener(),
                    token_path=token_path,
                    state_path=state_path,
                    adapter=ReadyAdapter(),
                )
        self.assertEqual(code, 2)
        self.assertTrue(any(f"{join.UNITS[1]}: expected is-enabled=enabled" in line for line in lines))
        self.assertFalse(any("start" in call for call in runner.calls))
        self.assertFalse(any("enable" in call or "restart" in call or "stop" in call for call in runner.calls))

    def test_stale_mailbox_and_stub_adapter_are_exact_blockers(self):
        class StaleOpener(RecordingOpener):
            def open(self, request, timeout):
                if request.full_url == join.MAILBOX_URL:
                    self.requests.append((request, timeout))
                    return FakeResponse({"daemons": {
                        join.MAILBOX_AGENT_ID: {"fresh": False, "busy": False},
                    }})
                return super().open(request, timeout)

        class StubAdapter:
            def status(self):
                return {"ok": False, "detail": "generic harness driver not configured"}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token_path = root / "mailbox-token"
            token_path.write_text("t" * 48, encoding="utf-8")
            token_path.chmod(0o600)
            state_path = root / "consumer-state.json"
            state_path.write_text(json.dumps({"cursor": 95}), encoding="utf-8")
            state_path.chmod(0o600)
            runner = FakeCommandRunner()
            with patch.object(join.os, "geteuid", return_value=1000):
                code, lines = join.run_join(
                    command_runner=runner,
                    opener=StaleOpener(),
                    token_path=token_path,
                    state_path=state_path,
                    adapter=StubAdapter(),
                )
        self.assertEqual(code, 2)
        self.assertTrue(any("fresh=False" in line for line in lines))
        self.assertTrue(any("generic harness driver not configured" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
