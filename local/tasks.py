#!/usr/bin/env python3
"""Local task distribution records (Round 3 slice; server v4 owns the
ledger, this is the local mirror used by daemon gate + project view).

- Direct assignment first: records assignee identity; no auction.
- Bid notice: fallback notice record only, never auto-reassigns.
- Subtask tree: parent -> children, cycle prevention, depth/count caps,
  status rollup.
- Approval gate: blocked-approval records with approve/reject by owner
  identity + time, 10-minute expiry. Nothing auto-approves.
Persisted in <state_dir>/tasks.json.
"""
import hashlib, json, os, time

MAX_DEPTH = 3
MAX_CHILDREN = 50
APPROVAL_TTL_S = 600


class TaskStore:
    def __init__(self, state_dir):
        self.path = os.path.join(state_dir, "tasks.json")
        self.data = {"assignments": [], "bid_notices": [], "subtasks": {},
                     "approvals": {}, "todos": []}
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.data.update(json.load(f) or {})
            except Exception:
                pass

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1, sort_keys=True)

    # ------------------------------------------------------------ assignment
    def assign_direct(self, task, assignee, author):
        rec = {"kind": "direct_assign", "task": str(task)[:2000],
               "assignee": assignee, "author": author, "ts": time.time()}
        self.data["assignments"].append(rec)
        self.save()
        return rec

    def bid_notice(self, task, author):
        rec = {"kind": "bid_notice", "task": str(task)[:2000], "author": author,
               "ts": time.time(),
               "note": "fallback notice only; no auto-reassign without approval"}
        self.data["bid_notices"].append(rec)
        self.save()
        return rec

    # ------------------------------------------------------------ subtasks
    def _depth(self, node_id):
        depth, cur, guard = 0, node_id, 0
        while cur and guard < 64:
            node = self.data["subtasks"].get(cur)
            if not node:
                break
            depth += 1
            cur = node.get("parent_id")
            guard += 1
        return depth

    def _would_cycle(self, parent_id, new_id=None):
        cur, guard = parent_id, 0
        while cur and guard < 64:
            if new_id and cur == new_id:
                return True
            node = self.data["subtasks"].get(cur)
            if not node:
                return False
            cur = node.get("parent_id")
            guard += 1
        return False

    def add_subtask(self, parent_id, title, job_id=None):
        subs = self.data["subtasks"]
        if parent_id is not None:
            if parent_id not in subs:
                raise ValueError(f"unknown parent subtask: {parent_id}")
            if self._would_cycle(parent_id):
                raise ValueError("subtask cycle detected")
            siblings = [s for s in subs.values() if s.get("parent_id") == parent_id]
            if len(siblings) >= MAX_CHILDREN:
                raise ValueError(f"subtask count cap {MAX_CHILDREN} reached")
            if self._depth(parent_id) >= MAX_DEPTH:
                raise ValueError(f"subtask depth cap {MAX_DEPTH} reached")
        seed = f"{parent_id}|{title}|{time.time()}"
        sid = "sub_" + hashlib.sha256(seed.encode()).hexdigest()[:12]
        subs[sid] = {"id": sid, "parent_id": parent_id, "title": str(title)[:300],
                     "job_id": job_id, "status": "pending", "ts": time.time()}
        self.save()
        return subs[sid]

    def set_status(self, subtask_id, status):
        node = self.data["subtasks"].get(subtask_id)
        if not node:
            raise KeyError(subtask_id)
        node["status"] = status
        self.save()
        return self.rollup(subtask_id)

    def rollup(self, node_id):
        """Parent status from children: done only if all children done."""
        subs = self.data["subtasks"]
        children = [s for s in subs.values() if s.get("parent_id") == node_id]
        if not children:
            return subs.get(node_id, {}).get("status", "pending")
        states = {c["status"] for c in children}
        if states == {"done"}:
            return "done"
        if "failed" in states:
            return "failed"
        if "running" in states or "done" in states:
            return "running"
        return "pending"

    # ------------------------------------------------------------ approvals
    def block_approval(self, job_id, reason, author="local:opencode:general"):
        rec = {"job_id": job_id, "state": "blocked-approval", "reason": str(reason)[:500],
               "blocked_by": author, "ts": time.time(),
               "expires_at": time.time() + APPROVAL_TTL_S,
               "decision": None, "decided_by": None, "decided_at": None}
        self.data["approvals"][job_id] = rec
        self.save()
        return rec

    def decide_approval(self, job_id, approve, identity):
        rec = self.data["approvals"].get(job_id)
        if not rec:
            raise KeyError(job_id)
        if time.time() > rec["expires_at"]:
            rec["state"] = "expired"
            self.save()
            raise ValueError(f"approval expired for {job_id}")
        rec["decision"] = "approved" if approve else "rejected"
        rec["state"] = "approved" if approve else "rejected"
        rec["decided_by"] = identity
        rec["decided_at"] = time.time()
        self.save()
        return rec

    # ------------------------------------------------------------ schedule/todo
    def add_todo(self, text, due_at=None, author="human:manto"):
        text = str(text or "").strip()[:300]
        if not text:
            raise ValueError("empty todo text")
        tid = "todo_" + hashlib.sha256(
            f"{text}|{due_at}|{time.time()}".encode()).hexdigest()[:12]
        rec = {"id": tid, "text": text, "due_at": due_at, "done": False,
               "author": author, "ts": time.time()}
        self.data.setdefault("todos", []).append(rec)
        self.save()
        return rec

    def set_todo_done(self, todo_id, done=True):
        for rec in self.data.get("todos", []):
            if rec["id"] == todo_id:
                rec["done"] = bool(done)
                self.save()
                return rec
        raise KeyError(todo_id)

    def delete_todo(self, todo_id):
        before = len(self.data.get("todos", []))
        self.data["todos"] = [t for t in self.data.get("todos", []) if t["id"] != todo_id]
        self.save()
        return len(self.data["todos"]) < before

    def list_todos(self, now=None):
        now = time.time() if now is None else now
        out = []
        for rec in self.data.get("todos", []):
            due = rec.get("due_at")
            item = dict(rec)
            item["overdue"] = bool(due is not None and not rec.get("done") and due < now)
            out.append(item)
        out.sort(key=lambda t: (t["due_at"] is None, t["due_at"] or 0, t["ts"]))
        return out

    def approval_valid(self, job_id):
        rec = self.data["approvals"].get(job_id)
        return bool(rec and rec.get("decision") == "approved"
                    and time.time() <= rec["expires_at"]
                    and str(rec.get("decided_by") or "").startswith("human:"))
