import json, os, sys, tempfile, threading, unittest, urllib.request, urllib.error
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm
import mcp_facade as mf
from test_worker_contract import MockWorker, make_handler as mock_handler


class McpFacadeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.worker = MockWorker()
        self.wsrv = ThreadingHTTPServer(("127.0.0.1", 0), mock_handler(self.worker))
        threading.Thread(target=self.wsrv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.wsrv.server_address[1]}"
        self.relay = dm.RelayClient(self.base, "tok-mcp")
        self.relay.register_pairing("CODE", "Toto")
        self.facade = ThreadingHTTPServer(
            ("127.0.0.1", 0), mf.make_handler(self.relay, expected_token="tok-mcp"))
        self.fport = self.facade.server_address[1]
        threading.Thread(target=self.facade.serve_forever, daemon=True).start()

    def tearDown(self):
        self.facade.shutdown()
        self.wsrv.shutdown()

    def rpc(self, msg, token="tok-mcp"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.fport}/mcp",
            data=json.dumps(msg).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def test_initialize_and_tools_list(self):
        init = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "agent-relay-mailbox")
        tools = self.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(names, {"list_recent_events", "post_event", "get_status"})

    def test_post_and_list_roundtrip_with_secret_redaction(self):
        out = self.rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "post_event",
                                   "arguments": {"body": "hello AKIAIOSFODNN7EXAMPLE world",
                                                 "kind": "message"}}})
        text = out["result"]["content"][0]["text"]
        self.assertEqual(json.loads(text)["seq"], 1)
        evs = json.loads(self.rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                   "params": {"name": "list_recent_events",
                                              "arguments": {"since": 0}}})
                         ["result"]["content"][0]["text"])["events"]
        self.assertEqual(len(evs), 1)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", evs[0]["body"])
        self.assertIn("[redacted:aws-access-key]", evs[0]["body"])
        # incremental: since=head -> empty
        nxt = json.loads(self.rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                   "params": {"name": "list_recent_events",
                                              "arguments": {"since": 1}}})
                       ["result"]["content"][0]["text"])
        self.assertEqual(nxt["events"], [])

    def test_auth_required(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token="wrong")
        self.assertEqual(cm.exception.code, 401)

    def test_agent_card_file_shape(self):
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent-card.json")
        card = json.load(open(p))
        self.assertEqual(card["name"], "agent-relay local")
        self.assertIn("skills", card)
        self.assertEqual(card["authentication"]["type"], "bearer")


if __name__ == "__main__":
    unittest.main(verbosity=2)
