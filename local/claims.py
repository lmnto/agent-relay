#!/usr/bin/env python3
"""Scoped claim leases (Round 2): first writer wins, conflicts are explicit.

busd has no claim subcommand in this build, so the bridge owns a small
persisted lease registry in <state_dir>/claims.json. The daemon checks it
before admitting write jobs; the bridge acquires/releases it from bus
`[claim]`/`[release]` commands. Expired claims are purged on load.
"""
import json, os, time


def normalize_scope(scope):
    s = str(scope or ".").replace("\\", "/").strip().lower()
    while s.startswith("./"):
        s = s[2:]
    return s.rstrip("/") or "."


def scopes_overlap(a, b):
    a, b = normalize_scope(a), normalize_scope(b)
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


class ClaimStore:
    def __init__(self, state_dir):
        self.path = os.path.join(state_dir, "claims.json")
        self.data = {}
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.data = json.load(f) or {}
            except Exception:
                self.data = {}

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1, sort_keys=True)

    def _purge(self, now=None):
        now = time.time() if now is None else now
        dead = [s for s, r in self.data.items() if r.get("expires_at", 0) <= now]
        for s in dead:
            del self.data[s]
        return dead

    def conflict_for(self, scope, identity):
        """Existing unexpired conflicting claim by someone else, or None."""
        self._purge()
        for held_scope, rec in self.data.items():
            if rec.get("identity") != identity and scopes_overlap(held_scope, scope):
                return (f"claim conflict: scope '{scope}' held by {rec.get('identity')} "
                        f"(claim '{held_scope}' until {rec.get('expires_at')})")
        return None

    def acquire(self, scope, identity, ttl_s=900):
        """-> (True, record) or (False, conflict_message)."""
        scope = normalize_scope(scope)
        conflict = self.conflict_for(scope, identity)
        if conflict:
            return False, conflict
        now = time.time()
        rec = {"identity": identity, "scope": scope,
               "acquired_at": now, "expires_at": now + int(ttl_s)}
        self.data[scope] = rec
        self.save()
        return True, rec

    def release(self, scope, identity):
        scope = normalize_scope(scope)
        rec = self.data.get(scope)
        if rec and rec.get("identity") == identity:
            del self.data[scope]
            self.save()
            return True
        return False
