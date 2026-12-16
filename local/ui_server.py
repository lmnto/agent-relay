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
import argparse, json, os, subprocess, sys, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm
import identities as idm
import tasks as tsk
from bus_relay_bridge import parse_bus_history

LOCAL_EVENTS = []  # in-memory pings when bus unavailable
import time as _time_mod
_STARTED_AT = _time_mod.time()

_RELAY_CLIENT = None
_EVENT_CURSOR = 0
_EVENT_CACHE = []


def relay_client(cfg):
    """One cached client per process so ETag state survives across polls."""
    global _RELAY_CLIENT
    if _RELAY_CLIENT is None:
        tok = dm.ensure_token(cfg["state_dir"])
        _RELAY_CLIENT = dm.RelayClient(cfg["relay_base_url"], tok)
    return _RELAY_CLIENT


def relay_try(cfg, path):
    return relay_client(cfg)._call("GET", path, timeout=4)


def fetch_events_incremental(cfg):
    """Events via since cursor (limit 50, ETag/304 inside RelayClient).

    Merges into the in-process cache; cursor advances only on success.
    410 CursorTooOld -> one explicit resync from 0, rarely. Returns cache copy.
    """
    global _EVENT_CURSOR, _EVENT_CACHE
    evs = []
    try:
        for _ in range(20):  # cold-start catch-up to head; steady-state is 1 page
            page = relay_client(cfg).list_events(since=_EVENT_CURSOR, limit=50) or []
            evs.extend(page)
            if len(page) < 50:
                break
            _EVENT_CURSOR = max(e.get("seq", 0) for e in page)
    except dm.CursorTooOld:
        _EVENT_CURSOR = 0
        _EVENT_CACHE = []
        evs = relay_client(cfg).list_events(since=0, limit=50) or []
    for e in evs:
        _EVENT_CURSOR = max(_EVENT_CURSOR, int(e.get("seq") or 0))
    if evs:
        seen = {e.get("seq") for e in _EVENT_CACHE}
        _EVENT_CACHE = [e for e in _EVENT_CACHE]
        for e in evs:
            if e.get("seq") not in seen:
                _EVENT_CACHE.append(e)
                seen.add(e.get("seq"))
        _EVENT_CACHE = _EVENT_CACHE[-80:]
    return list(_EVENT_CACHE)


def bus_history(cfg):
    bus = os.path.join(cfg.get("root", dm.ROOT_DEFAULT), "doing-projects", "agent-bus",
                       "target", "debug", "bus.exe")
    if not os.path.exists(bus):
        return []
    try:
        out = subprocess.run([bus, "history", "--room", "#muse:verify",
                              "--since", "0", "--limit", "200"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=8).stdout
    except Exception:
        return []
    events = [{"seq": m["seq"], "author_id": m["author_id"], "kind": "message",
               "conversation_id": "general", "body": m["body"]}
              for m in parse_bus_history(out)]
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
            events = fetch_events_incremental(cfg)
        except Exception:
            events = list(_EVENT_CACHE)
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
            return "relay-v4", projects, events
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
                     "last_seen": i.get("last_seen"), "harness": i.get("harness"),
                     "device": i.get("device"), "capabilities": i.get("capabilities"),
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
                    "last_seen": i.get("last_seen"), "harness": i.get("harness"),
                    "device": i.get("device"), "capabilities": i.get("capabilities"),
                    "trust": i.get("trust")})
    return out


_HEALTH_CACHE = {"ts": 0.0, "data": None}
HEALTH_TTL_S = 30


def health_summary(cfg, now=None):
    """Relay v5 status -> small health object. Cached 30s (egress discipline).

    Data source is the existing /relay/status only; no new external calls.
    """
    import time as _time
    now = _time.time() if now is None else now
    if _HEALTH_CACHE["data"] is not None and now - _HEALTH_CACHE["ts"] < HEALTH_TTL_S:
        return _HEALTH_CACHE["data"]
    try:
        st = relay_try(cfg, "/relay/status")
    except Exception as e:
        err = {"error": str(e)[:160], "version": None, "egress": None}
        _HEALTH_CACHE.update(ts=now, data=err)  # cache failures too (dead relay)
        return err
    daemon = st.get("daemon") or {}
    jobs = st.get("jobs") or {}
    egress = st.get("egress") or {}

    def _fresh(entry):
        if entry.get("fresh") is not None:
            return bool(entry.get("fresh"))
        try:
            from datetime import datetime, timezone
            ref = datetime.strptime(st.get("server_time"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            hb = datetime.strptime(entry.get("last_heartbeat"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            return (ref - hb).total_seconds() < 180
        except Exception:
            return None

    out = {
        "version": st.get("version"),
        "server_time": st.get("server_time"),
        "daemons": [{"agent_id": d.get("agent_id"), "machine": d.get("machine"),
                     "fresh": _fresh(d), "last_heartbeat": d.get("last_heartbeat")}
                    for d in (daemon.get("daemons") or [])],
        "local_daemon_fresh": daemon.get("fresh"),
        "jobs_by_state": jobs.get("by_state") or {},
        "pending": jobs.get("pending"),
        "dead": jobs.get("dead"),
        "dead_letter_alerts": (st.get("events") or {}).get("dead_letter_alerts"),
        "egress": {"month": egress.get("month"),
                   "bytes_out_estimate": egress.get("bytes_out_estimate"),
                   "budget_bytes": egress.get("budget_bytes"),
                   "pct": egress.get("pct"), "level": egress.get("level")},
        "caps": st.get("caps") or {},
    }
    _HEALTH_CACHE.update(ts=now, data=out)
    return out


def capability_cards(cfg):
    """Machine-readable capability cards (loopback JSON + sidebar source)."""
    folders = sorted({e.get("folder_rel", ".")
                      for e in dm.ConversationMap(cfg["state_dir"]).data.values()})
    cards = []
    for i in identities_view(cfg):
        cards.append({
            "agent_id": i["agent_id"], "display_name": i["display_name"],
            "harness": i.get("harness"), "device": i.get("device"),
            "capabilities": i.get("capabilities") or [],
            "presence": i.get("presence"), "last_seen": i.get("last_seen"),
            "trust": i.get("trust"), "folder_scopes": folders or ["."],
            "parent_id": i.get("parent_id"),
        })
    return cards


def tasks_summary(cfg):
    task_store = tsk.TaskStore(cfg["state_dir"])
    store = task_store.data
    subs = store.get("subtasks", {})
    tree = []
    for s in subs.values():
        tree.append({"id": s["id"], "parent_id": s.get("parent_id"),
                     "title": s.get("title"), "status": s.get("status"),
                     "job_id": s.get("job_id")})
    return {"subtasks": tree, "approvals": list(store.get("approvals", {}).values()),
            "assignments": store.get("assignments", [])[-10:],
            "todos": task_store.list_todos(),
            "bid_notices": store.get("bid_notices", [])[-10:]}


MAX_EVENTS = 80
MAX_BODY_CHARS = 20000


def cap_events(events):
    """Payload cap: last MAX_EVENTS, each body truncated server-side."""
    out = []
    for e in events[-MAX_EVENTS:]:
        e = dict(e)
        body = e.get("body") or ""
        if len(body) > MAX_BODY_CHARS:
            e["body"] = body[:MAX_BODY_CHARS]
            e["body_truncated"] = True
        out.append(e)
    return out


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>agent-relay</title>
<link rel="stylesheet" href="/vendor/katex.min.css">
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
<h2>Identities</h2><div id="idents"></div><h2>Health</h2><div id="health"></div><h2>Tasks</h2><div id="tasks"></div><h2>Schedule</h2><div id="todos"></div>
<form id="todoform"><input id="todotext" type="text" placeholder="Todo" aria-label="Todo text" style="width:100%">
<input id="tododue" type="datetime-local" aria-label="Due">
<button type="submit">Add</button></form></aside>
<main><h1 id="ptitle">agent-bus</h1><div id="relaybanner" class="card" style="display:none;border-color:var(--ink)"></div><div id="thread"></div>
<form id="compose"><label for="picker">From</label>
<select id="picker"><option value="human:manto" selected>Man To</option>
<option value="computer:manto">Man To, this computer</option></select>
<label for="scope">Scope</label><select id="scope"><option value="conversation">Conversation</option>
<option value="broadcast">Broadcast</option></select>
<textarea id="text" aria-label="Message" placeholder="Message"></textarea>
<button type="submit">Send</button><span class="meta" id="pingresult"></span></form></main></div>
<script src="/vendor/markdown-it.min.js"></script>
<script src="/vendor/purify.min.js"></script>
<!-- KaTeX lazy-loaded on first math (see renderMd): saves 277KB parse on math-free views. -->
<script>
"use strict";
function el(tag, cls, text){var e=document.createElement(tag); if(cls)e.className=cls; if(text!=null)e.textContent=text; return e;}
var md = (window.markdownit) ? window.markdownit({html:false, linkify:true, breaks:true}) : null;
var PURIFY_CFG = {ALLOWED_TAGS:["p","br","strong","em","code","pre","a","ul","ol","li","blockquote","h1","h2","h3","h4","table","thead","tbody","tr","th","td","hr"],
  ALLOWED_ATTR:["href","title"], ADD_ATTR:["target"]};
function renderPlain(container, src){
  src.split("\\n").forEach(function(line){ if(line.trim()!=="") container.appendChild(el("p",null,line)); });
}
function renderMd(container, src){
  // Escape-first pipeline: extract math, markdown escapes raw HTML (html:false),
  // DOMPurify allowlist-sanitizes, KaTeX renders last into sanitized DOM.
  // Any library missing/failing -> plain text. Fail closed, never innerHTML raw src.
  if(!md || !window.DOMPurify){ renderPlain(container, src); return; }
  var maths = [];
  var work = src.replace(/\\$\\$([\\s\\S]+?)\\$\\$|\\$([^$\\n]+?)\\$/g, function(m, d, i){
    maths.push({tex:(d!=null?d:i), display:d!=null}); return "\\u0001MATH"+(maths.length-1)+"\\u0001"; });
  var clean = window.DOMPurify.sanitize(md.render(work), PURIFY_CFG);
  if(!window.katex){
    clean = clean.replace(/\\u0001MATH(\\d+)\\u0001/g, function(m2, idx){
      return "$" + maths[Number(idx)].tex + "$"; });
  }
  container.innerHTML = clean;
  container.querySelectorAll("a").forEach(function(a){ a.setAttribute("rel","noopener"); a.setAttribute("target","_blank"); });
  if(!window.katex && maths.length && !window._katexLoading){
    window._katexLoading = true;
    var ks = document.createElement("script"); ks.src = "/vendor/katex.min.js";
    ks.onload = function(){ if(window.pollNow) window.pollNow(); };
    document.head.appendChild(ks);
  }
  if(window.katex){
    // Replace ONLY placeholder text nodes (never innerHTML from textContent:
    // that would un-escape escaped markup). KaTeX HTML goes in via a span 
    // created for that purpose; surrounding text stays text nodes.
    var walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    var targets = [];
    while(walker.nextNode()){ if(walker.currentNode.nodeValue.indexOf("\\u0001MATH")>=0) targets.push(walker.currentNode); }
    targets.forEach(function(node){
      var frag = document.createDocumentFragment();
      node.nodeValue.split(/\\u0001MATH(\\d+)\\u0001/).forEach(function(part, i){
        if(i%2===1){ var mm=maths[Number(part)]; var span=document.createElement("span");
          try{ span.innerHTML=window.katex.renderToString(mm.tex,{displayMode:mm.display,throwOnError:false}); }
          catch(e){ span.textContent=part; }
          frag.appendChild(span); }
        else if(part){ frag.appendChild(document.createTextNode(part)); } });
      node.parentNode.replaceChild(frag, node); });
  }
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
  var byId0={}; st.identities.forEach(function(x){byId0[x.agent_id]=x;});
  function depthOf(it){ var n=0, cur=it, guard=0; while(cur&&cur.parent_id&&byId0[cur.parent_id]&&guard++<8){ n++; cur=byId0[cur.parent_id]; } return n; }
  st.identities.forEach(function(it){ var d=el("div","person");
    d.style.paddingLeft=(depthOf(it)*14)+"px";
    var a=el("span","avatar",it.symbol); a.style.background=it.color||"var(--mut)"; d.appendChild(a);
    var mid=el("span"); mid.appendChild(el("span","meta",it.display_name));
    var sub=[]; if(it.presence)sub.push(it.presence); if(it.harness)sub.push(it.harness);
    if(it.device)sub.push(it.device); if(it.trust)sub.push(it.trust);
    mid.appendChild(el("div","meta",sub.join(" ")));
    if(it.last_seen) mid.appendChild(el("div","meta","seen "+it.last_seen));
    mid.title=it.agent_id; d.appendChild(mid); idents.appendChild(d); });
  var healthEl=document.getElementById("health"); healthEl.textContent="";
  var hh=st.health||{};
  function hline(t){ var d=el("div","meta",t); healthEl.appendChild(d); return d; }
  if(hh.error){ hline("relay status unavailable"); }
  else{
    hline("relay v"+(hh.version||"?"));
    (hh.daemons||[]).forEach(function(d){ hline(d.agent_id+" "+(d.machine||"")+" "+(d.fresh?"fresh":"stale")); });
    var js=hh.jobs_by_state||{}; var parts=[];
    Object.keys(js).sort().forEach(function(k){ parts.push(k+" "+js[k]); });
    hline("jobs "+parts.join(" "));
    hline("dead letters "+(hh.dead==null?"?":hh.dead));
    var eg=hh.egress||{}; var pct=(eg.pct==null?0:eg.pct);
    hline("egress "+pct+"% of "+(eg.budget_bytes||"?")+"B ("+(eg.level||"")+") warn 70% block 90%");
    var meter=el("div"); meter.style.cssText="position:relative;height:8px;border:1px solid var(--line);border-radius:4px;margin:2px 0 6px;background:var(--surface)";
    var fill=el("div"); fill.style.cssText="position:absolute;left:0;top:0;bottom:0;background:var(--mut);width:"+Math.min(100,pct)+"%";
    meter.appendChild(fill);
    [70,90].forEach(function(pctmark){ var tick=el("span"); tick.title=pctmark+"%";
      tick.style.cssText="position:absolute;top:-2px;bottom:-2px;width:2px;background:var(--ink);left:"+pctmark+"%"; meter.appendChild(tick); });
    healthEl.appendChild(meter);
    var caps=hh.caps||{};
    if(caps.max_event_body) hline("caps event "+caps.max_event_body+" final "+(caps.max_final_text||"?"));
  }
  var banner=document.getElementById("relaybanner");
  if(hh.error){ banner.textContent="Relay unreachable — showing local bus fallback. Daemon keeps retrying; work continues locally."; banner.style.display="block"; }
  else { banner.style.display="none"; }
  var tasksEl=document.getElementById("tasks"); tasksEl.textContent="";
  var tk=st.tasks||{subtasks:[],approvals:[]};
  (tk.subtasks||[]).forEach(function(s){
    var d=el("div","conv"); d.appendChild(el("b",null,s.title||s.id));
    d.appendChild(el("div","meta",s.id+" "+s.status+(s.parent_id?" parent "+s.parent_id:"")));
    tasksEl.appendChild(d); });
  (tk.approvals||[]).forEach(function(a){
    var d=el("div","conv"); d.appendChild(el("b",null,a.job_id));
    d.appendChild(el("div","meta",a.state+" "+(a.decided_by||""))); tasksEl.appendChild(d); });
  var todosEl=document.getElementById("todos"); todosEl.textContent="";
  (tk.todos||[]).forEach(function(t){
    var d=el("div","conv");
    var cb=document.createElement("input"); cb.type="checkbox"; cb.checked=!!t.done;
    cb.addEventListener("change",function(){
      fetch("/api/todo",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({action:"toggle",id:t.id,done:cb.checked,
          author_id:document.getElementById("picker").value})}).then(function(){pollNow();}); });
    d.appendChild(cb); d.appendChild(el("b",null,t.text));
    var meta=(t.due_at?"due "+new Date(t.due_at*1000).toLocaleString():"")+(t.overdue?" OVERDUE":"");
    if(meta) d.appendChild(el("div","meta",meta));
    todosEl.appendChild(d); });
  var th=document.getElementById("thread"); th.textContent="";
  var byId={}; st.identities.forEach(function(x){byId[x.agent_id]=x;});
  st.events.slice(-60).forEach(function(ev){ var card=el("div","card");
    var it=byId[ev.author_id]; var av=el("span","avatar",it?it.symbol:"?"); av.style.background=it&&it.color?it.color:"var(--mut)";
    var who=el("span","who"); who.appendChild(av);
    who.appendChild(el("span","meta",(it?it.display_name:ev.author_id)+" "+ev.author_id+(it&&it.presence?" "+it.presence:"")+(ev.kind?" · "+ev.kind:""))); card.appendChild(who);
    var txt=ev.body||ev.final_text||"";
    var baton=null;
    try{var p=JSON.parse(txt); if(p&&p.kind==="baton") baton=p; else if(p&&p.final_text) txt=p.final_text;}catch(e){}
    var body=el("div");
    if(baton){
      body.appendChild(el("p",null,"BATON R"+baton.round+" "+(baton.from_agent||"")+" -> "+(baton.to_agent||"")));
      var mk=(baton.markers||[]); if(mk.length) body.appendChild(el("p","meta",mk[mk.length-1]));
      if(baton.summary) body.appendChild(el("p",null,baton.summary));
      if(baton.next_step) body.appendChild(el("p","meta","next: "+baton.next_step));
      card.appendChild(body); th.appendChild(card); return;
    }
    var full=txt, shown=txt.slice(0,6000);
    renderMd(body, shown); card.appendChild(body);
    if(full.length>6000){ var b=el("button",null,"Expand"); b.type="button";
      b.addEventListener("click",function(){ body.textContent=""; renderMd(body, full); b.remove(); });
      card.appendChild(b); }
    th.appendChild(card); });
  return st.events.length+":"+st.source+":"+(st.events[st.events.length-1]||{}).author_id+":"+(st.identities||[]).map(function(i){return i.agent_id+i.presence;}).join(",");
}
document.getElementById("compose").addEventListener("submit", async function(e){ e.preventDefault();
  var body={author_id:document.getElementById("picker").value, scope:document.getElementById("scope").value,
            text:document.getElementById("text").value};
  var r=await (await fetch("/api/ping",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})).json();
  document.getElementById("pingresult").textContent=r.ok?r.delivered_via||"sent":(r.error||"failed"); pollNow(); });
document.getElementById("todoform").addEventListener("submit", async function(e){ e.preventDefault();
  var txt=document.getElementById("todotext").value.trim(); if(!txt) return;
  var dueRaw=document.getElementById("tododue").value;
  var due=dueRaw?new Date(dueRaw).getTime()/1000:null;
  await fetch("/api/todo",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({action:"add",text:txt,due_at:due,
      author_id:document.getElementById("picker").value})});
  document.getElementById("todotext").value=""; document.getElementById("tododue").value="";
  pollNow(); });
var pollTimer=null, idleTier=0, lastSig="";
var TIERS=[3000,10000,30000,60000];
function schedule(){ clearTimeout(pollTimer);
  pollTimer=setTimeout(tick, document.hidden?5000:TIERS[idleTier]); }
function tick(){ if(document.hidden){ schedule(); return; }
  refresh().then(function(sig){
    if(sig&&sig===lastSig){ idleTier=Math.min(idleTier+1,TIERS.length-1); }
    else { idleTier=0; lastSig=sig||lastSig; }
    schedule(); }).catch(function(){ idleTier=Math.min(idleTier+1,TIERS.length-1); schedule(); }); }
function pollNow(){ idleTier=0; clearTimeout(pollTimer); tick(); }
document.addEventListener("visibilitychange", function(){ if(!document.hidden) pollNow(); });
tick();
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

    def _vendor(self, rel):
        """Serve vendored libs loopback-only. Allowlist by extension + realpath."""
        import urllib.parse
        rel = urllib.parse.unquote(rel)
        if ".." in rel.split("/") or rel.startswith("/"):
            return self._json({"ok": False, "error": "bad path"}, 404)
        exts = {".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2"}
        ext = os.path.splitext(rel)[1].lower()
        if ext not in exts:
            return self._json({"ok": False, "error": "not found"}, 404)
        base = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
        path = os.path.realpath(os.path.join(base, rel))
        if not path.startswith(base + os.sep) or not os.path.isfile(path):
            return self._json({"ok": False, "error": "not found"}, 404)
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", exts[ext])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = PAGE.encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif self.path in ("/.well-known/agent-card.json", "/agent-card.json"):
            card_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent-card.json")
            try:
                with open(card_path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                self._json({"ok": False, "error": "agent card unavailable"}, 404)
        elif self.path.startswith("/vendor/"):
            self._vendor(self.path[len("/vendor/"):].split("?")[0])
        elif self.path.startswith("/api/state"):
            source, projects, events = collect_state(self.cfg)
            self._json({"source": source, "projects": projects, "events": cap_events(events),
                        "identities": identities_view(self.cfg),
                        "health": health_summary(self.cfg),
                        "tasks": tasks_summary(self.cfg)})
        elif self.path.startswith("/api/ping-local"):
            import time as _t
            self._json({"ok": True, "service": "project-view",
                        "uptime_s": round(_t.time() - _STARTED_AT, 1),
                        "time": int(_t.time())})
        elif self.path.startswith("/api/capabilities"):
            self._json({"capabilities": capability_cards(self.cfg)})
        elif self.path.startswith("/api/tasks"):
            self._json(tasks_summary(self.cfg))
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def _relay_event(self, kind, body, mentions=None):
        try:
            r = relay_client(self.cfg)._call("POST", "/relay/events", {
                "project_id": "agent-bus", "kind": kind, "visibility": "project",
                "mentions": mentions or [], "body": body}, timeout=15)
            return {"seq": r.get("seq"), "event_id": r.get("event_id")}
        except Exception as e:
            return {"error": str(e)[:200]}

    def _task_post(self, req):
        author = req.get("author_id") or "human:manto"
        if author not in ("human:manto", "computer:manto", "phone:manto"):
            return self._json({"ok": False, "error": f"channel cannot stamp author {author!r}"}, 403)
        store = tsk.TaskStore(self.cfg["state_dir"])
        if self.path == "/api/todo":
            action = str(req.get("action") or "add")
            if action == "toggle":
                try:
                    rec = store.set_todo_done(str(req.get("id") or ""),
                                               bool(req.get("done", True)))
                except KeyError:
                    return self._json({"ok": False, "error": "unknown todo id"}, 400)
                return self._json({"ok": True, "record": rec})
            if action == "delete":
                return self._json({"ok": True,
                                   "deleted": store.delete_todo(str(req.get("id") or ""))})
            due = req.get("due_at")
            if isinstance(due, str) and due:
                try:
                    from datetime import datetime
                    due = datetime.fromisoformat(due).timestamp()
                except Exception:
                    return self._json({"ok": False, "error": "bad due_at"}, 400)
            try:
                rec = store.add_todo(req.get("text") or "", due_at=due, author=author)
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            return self._json({"ok": True, "record": rec})
        if self.path == "/api/assign":
            assignee = str(req.get("assignee") or "local:opencode:general")[:200]
            text = str(req.get("text") or "")[:4000]
            if not text.strip():
                return self._json({"ok": False, "error": "empty text"}, 400)
            rec = store.assign_direct(text, assignee, author)
            ev = self._relay_event("message", f"[direct-assign] to={assignee} by={author}: {text}")
            return self._json({"ok": True, "record": rec, "event": ev})
        if self.path == "/api/bid-notice":
            text = str(req.get("text") or "")[:4000]
            if not text.strip():
                return self._json({"ok": False, "error": "empty text"}, 400)
            rec = store.bid_notice(text, author)
            ev = self._relay_event("message", f"[bid-notice] by={author}: {text} (notice only, no auto-assign)")
            return self._json({"ok": True, "record": rec, "event": ev})
        # /api/approve
        job_id = str(req.get("job_id") or "")
        if not job_id:
            return self._json({"ok": False, "error": "job_id required"}, 400)
        try:
            rec = store.decide_approval(job_id, bool(req.get("approve", True)), author)
        except (KeyError, ValueError) as e:
            return self._json({"ok": False, "error": str(e)}, 400)
        ev = self._relay_event("message", f"[approval] job={job_id} {rec['decision']} by={author}")
        return self._json({"ok": True, "record": rec, "event": ev})

    def do_POST(self):
        if self.path not in ("/api/ping", "/api/assign", "/api/bid-notice", "/api/approve", "/api/todo"):
            return self._json({"ok": False, "error": "not found"}, 404)
        n = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json({"ok": False, "error": "bad json"}, 400)
        if self.path in ("/api/assign", "/api/bid-notice", "/api/approve", "/api/todo"):
            return self._task_post(req)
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
