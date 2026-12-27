#!/usr/bin/env python3
"""Isolated Chromium UI regressions. Requires Python Playwright and local Chromium."""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
try:
    from playwright.sync_api import expect, sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    expect = sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CHROMIUM_PATH = shutil.which("chromium") or shutil.which("chromium-browser")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def api_json(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data,
        headers={"Content-Type": "application/json"},
        method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=8) as response:
        return json.loads(response.read() or b"{}")


def run_browser_suite():
    with tempfile.TemporaryDirectory(prefix="relay-ui-browser-") as temp:
        cfg = {"root": temp, "state_dir": str(Path(temp) / "state"),
               "relay_base_url": "https://127.0.0.1:9",
               "current_session_id": "ses_mock", "current_folder_rel": ".",
               "general_title": "Mock conversation"}
        cfg_path = Path(temp) / "config.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        state_dir = Path(cfg["state_dir"])
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "tasks.json").write_text(json.dumps({
            "subtasks": {"sub_test": {"id": "sub_test", "title": "synthetic raw task text", "status": "running"}},
            "approvals": {"job_test": {"job_id": "job_test", "state": "blocked-approval", "reason": "synthetic private reasoning"}},
        }), encoding="utf-8")
        port = free_port()
        server = subprocess.Popen(["node", str(HERE / "ui_server.js"), "--port", str(port),
                                   "--config", str(cfg_path)], cwd=ROOT,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{port}"
        try:
            for _ in range(60):
                if server.poll() is not None:
                    raise RuntimeError("Node UI server stopped before becoming ready")
                try:
                    with urllib.request.urlopen(base + "/", timeout=1):
                        break
                except Exception:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Node UI server did not become ready")

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, executable_path=CHROMIUM_PATH,
                                                     args=["--no-sandbox"])
                page = browser.new_page(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
                page.goto(base, wait_until="domcontentloaded")
                page.locator("#compose").wait_for()
                page.locator(".empty-title").wait_for()
                assert page.locator("#text").is_visible()
                assert page.locator("#send").count() == 0  # the actual Send button is the form submit button
                assert page.locator('#compose button[type="submit"]').is_visible()
                delivery_note = page.locator("#deliverynote").inner_text()
                assert "#muse:verify" in delivery_note and "members can see" in delivery_note
                assert "client-selected metadata" in delivery_note and "authenticated identity" in delivery_note
                assert "Cue wake" in delivery_note

                # Exercise the real scheduler without waiting for any polling interval.
                poll_delays = page.evaluate("""() => {
                    const nativeSetTimeout = window.setTimeout;
                    const hiddenDescriptor = Object.getOwnPropertyDescriptor(document, "hidden");
                    const delays = [];
                    window.setTimeout = (callback, delay, ...args) => {
                        delays.push(delay);
                        return nativeSetTimeout(callback, delay, ...args);
                    };
                    try {
                        Object.defineProperty(document, "hidden", {configurable: true, value: false});
                        [0, 1, 2].forEach(tier => { idleTier = tier; schedule(); });
                        Object.defineProperty(document, "hidden", {configurable: true, value: true});
                        idleTier = 0;
                        schedule();
                        return delays;
                    } finally {
                        clearTimeout(pollTimer);
                        window.setTimeout = nativeSetTimeout;
                        if (hiddenDescriptor) Object.defineProperty(document, "hidden", hiddenDescriptor);
                        else delete document.hidden;
                        pollNow();
                    }
                }""")
                assert poll_delays == [15000, 30000, 60000, 60000], poll_delays

                # Hostile markup inside math delimiters must stay text when KaTeX is unavailable.
                page.route("**/vendor/katex.min.js", lambda route: route.abort())
                hostile_math = '$<img src=x onerror="window.mathXss=true">$'
                page.evaluate("window.mathXss = false")
                page.locator("#text").fill(hostile_math)
                page.locator('#compose button[type="submit"]').click()
                page.get_by_text(hostile_math, exact=True).wait_for()
                hostile_body = page.locator(".message-body").last
                assert hostile_body.inner_text() == hostile_math
                assert hostile_body.locator("img").count() == 0
                assert page.evaluate("window.mathXss") is False
                assert page.evaluate("typeof window.katex") == "undefined"
                page.unroute("**/vendor/katex.min.js")

                page.get_by_role("button", name="＋ New conversation").click()
                page.get_by_text("New conversation ready.").wait_for()
                conversation_id = page.locator("#conversation-id-label").inner_text()
                assert conversation_id.startswith("ui-")
                message = "Sandbox-only conversation check: newest messages should stay in view."
                page.locator("#text").fill(message)
                page.locator('#compose button[type="submit"]').click()
                page.get_by_text(message).wait_for()
                page.locator("#pingresult").wait_for()
                assert "Local echo only; bus receipt" in page.locator("#pingresult").inner_text()
                cli = ["node", str(HERE / "relay-ui-cli.js"), "--base-url", base, "--json"]
                status = subprocess.run(cli + ["status"], cwd=ROOT, check=True,
                                        capture_output=True, text=True)
                cli_status = json.loads(status.stdout)
                assert cli_status["source"] == "local-fallback"
                assert cli_status["tasks"]["subtasks"][0]["status"] == "In progress"
                assert "synthetic raw task text" not in status.stdout
                assert "synthetic private reasoning" not in status.stdout
                summary = api_json(base + "/api/tasks")
                assert summary["subtasks"][0]["status"] == "In progress"
                assert "synthetic raw task text" not in json.dumps(summary)
                assert "synthetic private reasoning" not in json.dumps(summary)
                found = subprocess.run(cli + ["search", "newest messages"], cwd=ROOT, check=True,
                                       capture_output=True, text=True)
                assert json.loads(found.stdout)[0]["conversation_id"] == conversation_id
                shown = subprocess.run(cli + ["show", "--conversation", conversation_id], cwd=ROOT,
                                        check=True, capture_output=True, text=True)
                assert json.loads(shown.stdout)["messages"][0]["body"] == message
                page.wait_for_timeout(250)
                bottom = page.locator("#thread").evaluate("e => e.scrollHeight - e.scrollTop - e.clientHeight")
                assert bottom < 45, f"initial/new messages did not auto-follow: {bottom}px from bottom"

                rows = page.locator("#tree .conversation-row")
                assert rows.count() >= 2
                page.locator("#conversation-search").fill(conversation_id)
                expect(page.locator("#tree .conversation-row")).to_have_count(1)
                assert conversation_id in page.locator("#tree .conversation-row").first.inner_text()
                page.locator("#conversation-search").fill("newest messages")
                expect(page.locator("#tree .conversation-row")).to_have_count(1)
                expect(page.locator("#tree .conversation-row").first).to_contain_text("Message match")
                assert conversation_id in page.locator("#tree .conversation-row").first.inner_text()

                page.locator("#conversation-search").fill("")
                page.wait_for_timeout(250)
                page.keyboard.press("Control+k")
                assert page.locator("#conversation-search").evaluate("e => document.activeElement === e")
                recipient = page.locator("#to-picker option[value='vm:perihel']")
                assert recipient.is_disabled()
                assert "offline" in page.locator("#to-picker option[value='muse:cloud']").inner_text()
                assert page.locator(".message-id").count() == 1
                assert "2026-" not in page.locator("#thread").inner_text()

                page.get_by_text("Work status", exact=True).click()
                expect(page.locator("#tasks")).to_contain_text("In progress")
                expect(page.locator("#tasks")).to_contain_text("Work is underway.")
                assert "synthetic raw task text" not in page.locator("#tasks").inner_text()
                assert "synthetic private reasoning" not in page.locator("#tasks").inner_text()

                # Long unbroken text must wrap inside the message, not create page overflow.
                long_body = "wrapcheck" + "x" * 700
                page.locator("#text").fill(long_body)
                page.locator('#compose button[type="submit"]').click()
                page.get_by_text(long_body).wait_for()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                thread = page.locator("#thread")
                thread.evaluate("e => e.scrollTop = 0")
                old_top = thread.evaluate("e => e.scrollTop")
                page.locator("#text").fill("Preserve my place while I read the earlier message.")
                page.locator('#compose button[type="submit"]').click()
                page.get_by_text("Preserve my place while I read the earlier message.").wait_for()
                page.wait_for_timeout(250)
                assert thread.evaluate("e => e.scrollTop") <= old_top + 1

                # Narrow layout keeps the composer visible and avoids horizontal overflow.
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(200)
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                assert page.locator("#text").is_visible()
                assert page.locator('#compose button[type="submit"]').is_visible()

                # Delayed mocked send verifies the submit guard blocks duplicate requests.
                sends = {"count": 0}
                def delayed_mock(route):
                    sends["count"] += 1
                    time.sleep(0.35)
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({
                        "ok": True, "delivered_via": "local-echo", "delivery_status": "Mock response only."}))
                page.route("**/api/ping", delayed_mock)
                page.locator("#text").fill("Duplicate guard mock only")
                page.locator('#compose button[type="submit"]').click()
                page.wait_for_timeout(50)
                page.locator("#compose").evaluate("form => form.requestSubmit()")
                page.wait_for_timeout(600)
                assert sends["count"] == 1, f"send count was {sends['count']}"
                page.unroute("**/api/ping", delayed_mock)

                # Capture a clean, representative desktop screen using one short mock message.
                page.set_viewport_size({"width": 1440, "height": 1000})
                page.locator("#conversation-search").fill("")
                page.get_by_role("button", name="＋ New conversation").click()
                page.get_by_text("New conversation ready.").wait_for()
                page.locator("#text").fill("Sandbox mock: conversation, search, and bottom-follow checks passed.")
                page.locator('#compose button[type="submit"]').click()
                page.get_by_text("Sandbox mock: conversation, search, and bottom-follow checks passed.").wait_for()
                page.locator("#thread").evaluate("e => e.scrollTop = e.scrollHeight")
                page.screenshot(path=str(Path(temp) / "ui-preview.png"), full_page=True)
                browser.close()
        finally:
            server.terminate()
            try:
                server.wait(timeout=4)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=2)
    print("Browser UI checks passed; screenshot kept in temporary test directory.")


class BrowserUiTests(unittest.TestCase):
    @unittest.skipUnless(PLAYWRIGHT_AVAILABLE and CHROMIUM_PATH,
                         "optional browser suite requires Playwright and local Chromium")
    def test_chromium_ui_regressions(self):
        run_browser_suite()

if __name__ == "__main__":
    unittest.main(verbosity=2)
