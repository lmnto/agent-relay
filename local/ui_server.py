#!/usr/bin/env python3
"""Localhost project-view MVP for agent-relay.

Binds 127.0.0.1 ONLY (default port 47121). No inbound internet exposure.
Data: tries relay v3 contract (GET /relay/projects, /relay/events,
/relay/jobs — daemon-token auth, server-side only, token never sent to
the browser); falls back to local state (daemon conversations map +
loopback bus room history) and says so in the UI.

Composer ping/broadcast: manual browser typing is stamped human:manto
by channel; delivery goes to the loopback bus room via the human surface
identity (human@telegram token is read by the bus CLI itself, never by
this server). If the bus is unavailable the ping is echoed locally and
the response says so.

Run: python ui_server.py [--port 47121] [--config config.json]
"""
import argparse, html, json, os, re, subprocess, sys, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm
import identities as idm

LOCAL_EVENTS = []  # in-memory pings when bus unavailable


def relay_try(cfg, path):
    tok = dm.ensure_token(cfg["state_dir"])
    r = dm.RelayClient(cfg["relay_base_url"], tok)
    return r._call("GET", path, timeout=4)


def bus_history(cfg):
    bus = os.path.join(cfg.get("root", dm.ROOT_DEFAULT), "doing-projects", "agent-bus",
                       "target", "debug", "bus.exe")
    if not os.path.exists(bus):
        return []
    try:
        out = subprocess.run([bus, "history", "--room", "#muse:verify"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=8).stdout
    except Exception:
        return []
    events = []
    for line in out.splitlines():
        m = re.match(r"\[(\d+)\]\s+(\S+)\s+\(([^)]+)\):\s?(.*)", line)
        if m:
            events.append({"seq": int(m.group(1)), "author_id": m.group(2),
                           "kind": "message", "conversation_id": "general",
                           "body": m.group(4)})
    return events[-40:]


def bus_ping(cfg, text):
    bus = os.path.join(cfg.get("root", dm.ROOT_DEFAULT), "doing-projects", "agent-bus",
                       "target", "debug", "bus.exe")
    if not os.path.exists(bus):
        return False
    env = dict(os.environ, AGENT_ID="human@telegram")  # human surface token inside bus CLI
    r = subprocess.run([bus, "send", "--room", "#muse:verify", "--kind", "chat",
                        "--text", text], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=10, env=env)
    return r.returncode == 0


def collect_state(cfg):
    """Returns (source, projects, events). Relay v3 preferred, local fallback."""
    # --- try relay v3 contract ---
    try:
        proj = relay_try(cfg, "/relay/projects")
        projects = proj.get("projects") or proj.get("data") or []
        local_map = dm.ConversationMap(cfg["state_dir"]).data
        for p in projects:  # normalize conversation entries (ids or objects)
            norm = []
            for c in p.get("conversations") or []:
                if not isinstance(c, dict):
                    c = {"conversation_id": c, "session_id": None, "folder": None, "title": c}
                e = local_map.get(c.get("conversation_id")) or {}
                if not c.get("session_id"):
                    c["session_id"] = e.get("session_id")
                if not c.get("folder"):
                    c["folder"] = e.get("folder_rel")
                if not c.get("title") or c.get("title") == c.get("conversation_id"):
                    c["title"] = e.get("title") or c.get("title")
                norm.append(c)
            p["conversations"] = norm
        try:
            ev = relay_try(cfg, "/relay/events?limit=50")
            events = ev.get("events") or ev.get("data") or []
        except Exception:
            events = []
        # Job input/output as events, so the view shows Muse instruction ->
        # local result even where no explicit event was emitted.
        try:
            jobs = (relay_try(cfg, "/relay/jobs?limit=20").get("jobs") or [])
            for j in reversed(jobs):
                events.append({"author_id": j.get("author_id") or "muse:cloud",
                               "kind": "message", "conversation_id": j.get("conversation_id"),
                               "job_id": j.get("job_id"),
                               "body": f"[{j.get('title') or j.get('job_id')}] {j.get('instruction', '')}"})
                res = j.get("result") or {}
                if res.get("final_text"):
                    events.append({"author_id": res.get("author_id") or "local:opencode:general",
                                   "kind": "message", "conversation_id": j.get("conversation_id"),
                                   "job_id": j.get("job_id"), "body": res["final_text"]})
        except Exception:
            pass
        if projects:
            return "relay-v3", projects, events
    except Exception:
        pass
    # --- local fallback ---
    cmap = dm.ConversationMap(cfg["state_dir"])
    convs = [{"conversation_id": cid, "session_id": e.get("session_id"),
              "folder": e.get("folder_rel", "."), "title": e.get("title")}
             for cid, e in sorted(cmap.data.items())]
    if cfg.get("current_session_id") and all(c["session_id"] != cfg["current_session_id"] for c in convs):
        convs.insert(0, {"conversation_id": cfg.get("general_conversation_id") or "general",
                         "session_id": cfg["current_session_id"],
                         "folder": cfg.get("current_folder_rel", "."),
                         "title": cfg.get("general_title") or "OpenCode general"})
    projects = [{"project_id": "agent-bus", "title": "agent-bus (general)",
                 "conversations": convs}]
    events = bus_history(cfg) + LOCAL_EVENTS
    return "local-fallback", projects, events


def identities_view(cfg):
    try:  # relay v3 registry preferred when live
        rel = relay_try(cfg, "/relay/identities").get("identities") or []
        if rel:
            return [{"agent_id": i.get("agent_id"), "display_name": i.get("display_name"),
                     "kind": i.get("kind"), "symbol": i.get("symbol"),
                     "color": (i.get("avatar") or {}).get("color") or i.get("color"),
                     "parent_id": i.get("parent_id"), "presence": i.get("presence"),
                     "trust": i.get("trust")} for i in rel]
    except Exception:
        pass
    seeds = idm.seed_identities(cfg.get("current_session_id", ""), cfg.get("general_title", ""))
    out = []
    for i in seeds:
        av = i.get("avatar") or {}
        out.append({"agent_id": i["agent_id"], "display_name": i["display_name"],
                    "kind": i["kind"], "symbol": i["symbol"], "color": av.get("color"),
                    "parent_id": i.get("parent_id"), "presence": i.get("presence"),
                    "trust": i.get("trust")})
    return out


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>agent-relay</title>
<style>
/* Hallmark · app screen · genre: modern-minimal · shape: app screen · theme: utilitarian · contrast: pass · v2.0.0 */
:root{--ink:#1a1a1a;--mut:#47514b;--line:#cfd6cc;--bg:#f7f6f1;--surface:#ffffff;--codebg:#101613;--codeink:#e8f0e9;--focus:#2563eb;--font:system-ui,sans-serif;--mono:ui-monospace,Consolas,monospace}
html,body{overflow-x:clip}
body{margin:0;font:15px/1.55 var(--font);background:var(--bg);color:var(--ink)}
.wrap{display:flex;max-width:1180px;margin:0 auto}
aside{flex:0 0 248px;padding:16px;border-right:1px solid var(--line)}
main{flex:1;min-width:0;padding:16px}
h1{font-size:17px;margin:0 0 4px;overflow-wrap:break-word;min-width:0}
h2{font-size:13px;margin:18px 0 6px;font-weight:600}
.src{font-size:12px;color:var(--mut)}
.card{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:10px 12px;margin:0 0 8px}
.meta{font-size:12px;color:var(--mut);line-height:1.4}
.who{display:block;margin-bottom:4px}
.avatar{display:inline-flex;width:26px;height:26px;border-radius:50%;color:var(--surface);align-items:center;justify-content:center;font-weight:700;font-size:11px;vertical-align:middle;margin-right:6px}
pre{background:var(--codebg);color:var(--codeink);border-radius:6px;padding:10px;overflow-x:auto}
code{font-family:var(--mono);font-size:13px}
.conv{padding:6px 0;border-bottom:1px solid var(--line)} .conv b{color:var(--ink);overflow-wrap:break-word}
.person{display:flex;align-items:center;gap:6px;padding:4px 0;min-width:0}
.person .meta{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
textarea{width:100%;min-height:44px;border:1px solid var(--line);border-radius:6px;padding:8px;font:inherit;background:var(--surface);box-sizing:border-box}
button,select{border:1px solid var(--line);background:var(--surface);border-radius:6px;padding:7px 12px;cursor:pointer;font:inherit}
button{background:var(--ink);color:var(--surface);border-color:var(--ink)}
button:focus-visible,textarea:focus-visible,select:focus-visible{outline:3px solid var(--focus);outline-offset:1px}
form{display:flex;flex-wrap:wrap;gap:8px;align-items:start;margin-top:12px}
form textarea{flex:1 1 100%}
label{font-size:13px;color:var(--mut);align-self:center}
@media (prefers-reduced-motion: reduce){*{transition:none!important;animation:none!important}}
</style></head><body>
<div class="wrap">
<aside><h1>agent-relay</h1><div class="src" id="src"></div><h2>Conversations</h2><div id="tree"></div>
<h2>Identities</h2><div id="idents"></div></aside>
<main><h1 id="ptitle">agent-bus</h1><div id="thread"></div>
<form id="compose"><label for="picker">From</label>
<select id="picker"><option value="human:manto" selected>Man To</option>
<option value="computer:manto">Man To, this computer</option></select>
<label for="scope">Scope</label><select id="scope"><option value="conversation">Conversation</option>
<option value="broadcast">Broadcast</option></select>
<textarea id="text" aria-label="Message" placeholder="Message"></textarea>
<button type="submit">Send</button><span class="meta" id="pingresult"></span></form></main></div>
<script>
"use strict";
function el(tag, cls, text){var e=document.createElement(tag); if(cls)e.className=cls; if(text!=null)e.textContent=text; return e;}
function renderMd(container, src){
  // textContent only: no HTML injection path. Code fences rendered as pre/code text.
  var lines=src.split("\\n"), i=0;
  while(i<lines.length){ var line=lines[i];
    if(line.indexOf("```")===0){ var buf=[]; i++; while(i<lines.length&&lines[i].indexOf("```")!==0)buf.push(lines[i++]); i++;
      var pre=el("pre"); pre.appendChild(el("code",null,buf.join("\\n"))); container.appendChild(pre); continue; }
    if(line.trim()===""){i++;continue;}
    var p=el("p"); var t=line.replace(/\\*\\*([^*]+)\\*\\*/g,"$1").replace(/`([^`]+)`/g,"$1").replace(/\\$([^$]+)\\$/g,"$1 (math fallback)");
    p.textContent=t; container.appendChild(p); i++; }
}
async function refresh(){
  var st=await (await fetch("/api/state")).json();
  document.getElementById("src").textContent=st.source;
  var tree=document.getElementById("tree"); tree.textContent="";
  st.projects.forEach(function(p){
    (p.conversations||[]).forEach(function(c){ var d=el("div","conv");
      d.appendChild(el("b",null,c.title||c.conversation_id));
      if(c.conversation_id&&c.title!==c.conversation_id) d.appendChild(el("div","meta",c.conversation_id));
      if(c.folder&&c.folder!==".") d.appendChild(el("div","meta",c.folder));
      tree.appendChild(d); }); });
  var idents=document.getElementById("idents"); idents.textContent="";
  st.identities.forEach(function(it){ var d=el("div","person");
    var a=el("span","avatar",it.symbol); a.style.background=it.color||"var(--mut)"; d.appendChild(a);
    var t=el("span","meta",it.display_name); t.title=it.agent_id+" "+(it.presence||""); d.appendChild(t); idents.appendChild(d); });
  var th=document.getElementById("thread"); th.textContent="";
  var byId={}; st.identities.forEach(function(x){byId[x.agent_id]=x;});
  st.events.forEach(function(ev){ var card=el("div","card");
    var it=byId[ev.author_id]; var av=el("span","avatar",it?it.symbol:"?"); av.style.background=it&&it.color?it.color:"var(--mut)";
    var who=el("span","who"); who.appendChild(av);
    who.appendChild(el("span","meta",(it?it.display_name:ev.author_id)+" "+ev.author_id)); card.appendChild(who);
    var txt=ev.body||ev.final_text||"";
    try{var p=JSON.parse(txt); if(p&&p.final_text) txt=p.final_text;}catch(e){}
    var body=el("div"); renderMd(body, txt); card.appendChild(body); th.appendChild(card); });
}
document.getElementById("compose").addEventListener("submit", async function(e){ e.preventDefault();
  var body={author_id:document.getElementById("picker").value, scope:document.getElementById("scope").value,
            text:document.getElementById("text").value};
  var r=await (await fetch("/api/ping",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})).json();
  document.getElementById("pingresult").textContent=r.ok?r.delivered_via||"sent":(r.error||"failed"); refresh(); });
refresh(); setInterval(refresh,3000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    cfg = {}

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = PAGE.encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif self.path.startswith("/api/state"):
            source, projects, events = collect_state(self.cfg)
            self._json({"source": source, "projects": projects, "events": events,
                        "identities": identities_view(self.cfg)})
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        if self.path != "/api/ping":
            return self._json({"ok": False, "error": "not found"}, 404)
        n = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json({"ok": False, "error": "bad json"}, 400)
        # Channel stamp: manual browser typing defaults human:manto; picker may
        # only choose human/human-device identities (UI offers only those).
        author = req.get("author_id") or "human:manto"
        if author not in ("human:manto", "computer:manto", "phone:manto"):
            return self._json({"ok": False, "error": f"channel cannot stamp author {author!r}"}, 403)
        scope = "broadcast" if req.get("scope") == "broadcast" else "conversation"
        text = str(req.get("text") or "")[:4000]
        if not text.strip():
            return self._json({"ok": False, "error": "empty text"}, 400)
        wire = f"[ui {scope} {author}] {text}"
        delivered = bus_ping(self.cfg, wire)
        ev = {"author_id": author, "kind": "message", "conversation_id": "general",
              "body": text, "scope": scope}
        if not delivered:
            LOCAL_EVENTS.append(ev)
        self._json({"ok": True, "delivered_via": "bus-loopback" if delivered else "local-echo",
                    "author_id": author, "scope": scope})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=47121)
    ap.add_argument("--config", default="config.json")
    a = ap.parse_args()
    Handler.cfg = dm.load_config(a.config)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"agent-relay ui on http://127.0.0.1:{a.port}/ (loopback only)")
    srv.serve_forever()


if __name__ == "__main__":
    main()
