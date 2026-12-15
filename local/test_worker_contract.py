"""Mock-Worker contract tests: real daemon code vs loopback Worker-shaped
HTTP server implementing WORKER-CONTRACT.md. No external network."""
import gzip, json, os, sys, tempfile, threading, time, unittest, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm
from test_daemon import FakeOpenCode


class MockWorker:
    def __init__(self):
        self.token = None
        self.jobs = {}          # job_id -> job dict
        self.order = []
        self.events = []
        self.seq = 0
        self.lease_s = 120

    def add_job(self, job):
        job = dict(job)
        job.setdefault("state", "pending")
        job.setdefault("attempts", 0)
        self.jobs[job["job_id"]] = job
        self.order.append(job["job_id"])

    def _expire(self):
        now = time.time()
        for j in self.jobs.values():
            if j["state"] == "claimed" and j.get("lease_expires", 0) <= now:
                j["state"] = "pending"

    def handle(self, method, path, body, headers):
        parsed = urllib.parse.urlparse(path)
        q = urllib.parse.parse_qs(parsed.query)
        route = parsed.path
        if route == "/relay/health" and method == "GET":
            return 200, {"ok": True, "service": "agent-relay-wiki", "version": 5}, {}
        if route == "/relay/pair" and method == "POST":
            self.token = body.get("token")
            return 200, {"paired": True, "machine": body.get("machine")}, {}
        auth = (headers.get("Authorization") or "")
        if self.token is None or auth != f"Bearer {self.token}":
            return 401, {"error": "unauthorized"}, {}
        self._expire()
        if route == "/relay/daemon/heartbeat":
            return 200, {"ok": True, "pending": 0, "lease_seconds": self.lease_s,
                         "identities_upserted": [], "identities_rejected": []}, {}
        if route == "/relay/daemon/claim":
            wait = min(int(body.get("wait_seconds") or 0), 2)
            deadline = time.time() + wait
            while True:
                for jid in self.order:
                    j = self.jobs[jid]
                    if j["state"] == "pending":
                        j["state"] = "claimed"
                        j["lease_expires"] = time.time() + self.lease_s
                        return 200, {"job": j}, {}
                if time.time() >= deadline:
                    return 200, {"job": None}, {}
                time.sleep(0.05)
        if route.startswith("/relay/jobs/") and route.endswith("/admitted"):
            j = self.jobs[route.split("/")[3]]
            j["state"] = "admitted"; j["admission_id"] = body.get("admission_id")
            return 200, {"ok": True}, {}
        if route.startswith("/relay/jobs/") and route.endswith("/release"):
            j = self.jobs[route.split("/")[3]]
            j["state"] = "pending"; j["attempts"] += 1
            return 200, {"ok": True}, {}
        if route.startswith("/relay/jobs/") and route.endswith("/result"):
            j = self.jobs[route.split("/")[3]]
            j["state"] = "done"; j["result"] = body
            return 200, {"ok": True}, {}
        if route == "/relay/jobs/" or route == "/relay/jobs":
            return 200, {"jobs": [self.jobs[k] for k in reversed(self.order)]}, {}
        if route == "/relay/events" and method == "GET":
            since = int((q.get("since") or [0])[0])
            limit = min(int((q.get("limit") or [50])[0]), 50)
            etag = f'"seq{self.seq}"'
            if headers.get("If-None-Match") == etag and since == self.seq:
                return 304, None, {"ETag": etag}
            evs = [e for e in self.events if e["seq"] > since][:limit]
            return 200, {"events": evs, "next_since": self.seq}, {"ETag": etag}
        if route == "/relay/events" and method == "POST":
            if body.get("kind") == "ping" and not body.get("mentions"):
                return 400, {"error": "ping requires at least one mention"}, {}
            if body.get("job_id") and body["job_id"] not in self.jobs:
                return 400, {"error": f"unknown job_id: {body['job_id']}"}, {}
            self.seq += 1
            ev = {"seq": self.seq, "event_id": f"evt_{self.seq}",
                  "kind": body.get("kind"), "body": body.get("body"),
                  "job_id": body.get("job_id"), "author_id": "local:opencode:general"}
            self.events.append(ev)
            return 201, ev, {}
        if route == "/relay/identities":
            return 200, {"identities": []}, {}
        return 404, {"error": "not found"}, {}


def make_handler(worker):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _reply(self, code, obj, extra):
            raw = b"" if obj is None else json.dumps(obj).encode()
            hdrs = dict(extra or {})
            if raw and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                raw = gzip.compress(raw)
                hdrs["Content-Encoding"] = "gzip"
            self.send_response(code)
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            code, obj, extra = worker.handle("GET", self.path, {}, self.headers)
            self._reply(code, obj, extra)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            code, obj, extra = worker.handle("POST", self.path, body, self.headers)
            self._reply(code, obj, extra)
    return H


class WorkerContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.worker = MockWorker()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.worker))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.cfg = {"root": self.tmp, "state_dir": os.path.join(self.tmp, ".st"),
                    "relay_base_url": self.base,
                    "result_poll_seconds": 0.05, "result_settle_seconds": 0.1}

    def tearDown(self):
        self.srv.shutdown()

    def _daemon(self, oc, token="tok-worker-1"):
        tok = dm.ensure_token(self.cfg["state_dir"])
        # deterministic token for the mock pairing
        with open(os.path.join(self.cfg["state_dir"], "token.txt"), "w") as f:
            f.write(token)
        relay = dm.RelayClient(self.base, token)
        return dm.Daemon(self.cfg, relay, oc), relay

    def test_pair_claim_ack_explicit_result_end_to_end(self):
        worker = self.worker
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        self.cfg["current_session_id"] = sid

        class AgentOC(FakeOpenCode):
            pass

        agent_oc = AgentOC()
        agent_oc.sessions = oc.sessions
        agent_oc.create_session = oc.create_session

        orig_admit = agent_oc.admit_synthetic

        def admit(sid_, text, adm_id):
            # simulate agent running report_result.py: publish output event
            relay._call("POST", "/relay/events", {
                "kind": "output", "job_id": "wj1",
                "body": json.dumps({"final_text": "worker done",
                                    "files_changed": ["x.py"]})}, timeout=10)
            return orig_admit(sid_, text, adm_id)

        agent_oc.admit_synthetic = admit
        d, relay = self._daemon(agent_oc)
        self.assertTrue(relay.register_pairing("CODE", "Toto")["paired"])
        worker.add_job({"job_id": "wj1", "conversation_id": "cw1",
                        "session_mode": "current", "folder": ".",
                        "type": "task", "instruction": "do", "timeout_s": 10})
        done = d.run(max_jobs=1)
        self.assertEqual(done, 1)
        self.assertEqual(worker.jobs["wj1"]["state"], "done")
        self.assertEqual(worker.jobs["wj1"]["result"]["final_text"], "worker done")
        self.assertTrue(worker.jobs["wj1"]["admission_id"].startswith("msg_"))

    def test_lease_expiry_redelivers_with_same_admission_id(self):
        d, relay = self._daemon(FakeOpenCode())
        relay.register_pairing("CODE", "Toto")
        self.worker.lease_s = 1
        self.worker.add_job({"job_id": "wj2", "conversation_id": "cw2",
                             "session_mode": "current", "folder": "."})
        self.cfg["current_session_id"] = "ses_x"
        d.cfg["current_session_id"] = "ses_x"
        j1 = relay.claim_next(0)
        time.sleep(1.2)  # lease lapses without ack
        j2 = relay.claim_next(0)
        self.assertEqual(j1["job_id"], j2["job_id"])  # redelivered
        a1 = dm.deterministic_admission_id("wj2", "cw2", "ses_x")
        a2 = dm.deterministic_admission_id("wj2", "cw2", "ses_x")
        self.assertEqual(a1, a2)  # idempotent admission id

    def test_auth_failure_and_events_etag(self):
        d, relay = self._daemon(FakeOpenCode())
        relay.register_pairing("CODE", "Toto")
        bad = dm.RelayClient(self.base, "wrong-token")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            bad.heartbeat({})
        self.assertEqual(cm.exception.code, 401)
        self.worker.seq = 3
        self.worker.events = [{"seq": 3, "kind": "ping", "body": "x"}]
        evs = relay.list_events(since=0, limit=50)
        self.assertEqual(len(evs), 1)
        # cursor advanced to 3: repeat poll sends stored ETag -> 304 -> []
        self.assertEqual(relay.list_events(since=3, limit=50), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
