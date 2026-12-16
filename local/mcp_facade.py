#!/usr/bin/env python3
"""MCP facade over the relay mailbox (loopback reference implementation).

Lets MCP-capable web agents (Claude/ChatGPT/Gemini connectors, local MCP
hosts) chat with us: tools list_events / post_event / get_status map onto
the same relay contract the daemon uses (since cursor + ETag handled by
RelayClient). This exact surface is what Muse should expose on the
Cloudflare Worker at /mcp (streamable HTTP, static Bearer auth) — this
loopback server is the testable reference, run on demand only:

  python3 local/mcp_facade.py --config local/config.json [--port 47123]

No polling loops, no egress beyond explicit tool calls. Bearer token is
read from the daemon state_dir/token.txt (same file as the daemon).
"""
import argparse, json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import daemon as dm
    import secretscan as secs
except ImportError:
    from . import daemon as dm
    from . import secretscan as secs

TOOLS = [
    {"name": "list_recent_events",
     "description": "List relay events after a since cursor (incremental, deduped).",
     "inputSchema": {"type": "object",
                     "properties": {"since": {"type": "integer", "default": 0},
                                    "limit": {"type": "integer", "default": 20}},
                     "required": []}},
    {"name": "post_event",
     "description": "Post a chat/status/ping event to the project (secret-scanned).",
     "inputSchema": {"type": "object",
                     "properties": {"body": {"type": "string"},
                                    "kind": {"type": "string", "default": "message"},
                                    "mentions": {"type": "array", "items": {"type": "string"}}},
                     "required": ["body"]}},
    {"name": "get_status",
     "description": "Relay status: version, jobs by state, egress, caps.",
     "inputSchema": {"type": "object", "properties": {}, "required": []}},
]


def call_tool(relay, name, args):
    args = args or {}
    if name == "list_recent_events":
        since = int(args.get("since") or 0)
        limit = min(int(args.get("limit") or 20), 50)
        evs = relay.list_events(since=since, limit=limit)
        return {"events": evs, "since": since,
                "next_since": max([e.get("seq", 0) for e in evs], default=since)}
    if name == "post_event":
        body = str(args.get("body") or "")
        body, kinds = secs.redact(body)
        if not body.strip():
            raise ValueError("empty body")
        kind = str(args.get("kind") or "message")
        mentions = list(args.get("mentions") or [])
        if kind == "ping" and not mentions:
            mentions = ["muse:cloud"]
        resp = relay._call("POST", "/relay/events", {
            "project_id": "agent-bus", "kind": kind, "visibility": "project",
            "mentions": mentions, "body": body}, timeout=15)
        return {"seq": resp.get("seq"), "event_id": resp.get("event_id"),
                "redacted": kinds}
    if name == "get_status":
        return relay._call("GET", "/relay/status", timeout=15)
    raise ValueError(f"unknown tool: {name}")


def handle_rpc(relay, msg):
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid,
                "result": {"protocolVersion": "2025-03-26",
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "agent-relay-mailbox",
                                          "version": "1.0.0"}}}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        try:
            out = call_tool(relay, params.get("name"), params.get("arguments"))
            text = json.dumps(out, ensure_ascii=False)
            return {"jsonrpc": "2.0", "id": mid,
                    "result": {"content": [{"type": "text", "text": text}]}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": mid,
                    "result": {"content": [{"type": "text", "text": f"error: {e}"}],
                               "isError": True}}
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def make_handler(relay, expected_token=None):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _reply(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if expected_token:
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {expected_token}":
                    return self._reply(401, {"error": "unauthorized"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                msgs = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._reply(400, {"error": "bad json"})
            if isinstance(msgs, list):
                outs = [o for o in (handle_rpc(relay, m) for m in msgs) if o]
                return self._reply(200, outs)
            out = handle_rpc(relay, msgs)
            if out is None:
                self.send_response(202); self.end_headers(); return
            self._reply(200, out)

        def do_GET(self):
            self._reply(405, {"error": "POST only (streamable HTTP facade)"})
    return H


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="local/config.json")
    ap.add_argument("--port", type=int, default=47123)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args(argv)
    cfg = dm.load_config(a.config)
    relay = dm.RelayClient(cfg["relay_base_url"], dm.ensure_token(cfg["state_dir"]))
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(relay))
    print(f"mcp facade on http://{a.host}:{a.port}/mcp (loopback only)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
