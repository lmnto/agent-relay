#!/usr/bin/env python3
"""Telegram mirror (one-way notification only, Round 4).

Mirrors ONLY: task, result, approval, blocked, done, error.
Never transport/control: nothing received from Telegram is executed.
Secret scan (secretscan.redact) runs before every send. Dedupe by event
id (persisted), rate-limit by coalescing bursts into one message.
Length cap 1000 chars per message (compact vs Telegram's 4096 limit).

Live sending requires ALL of: enabled flag, token file present, chat id
configured. The token is read only inside the real sender at send time
and never logged. Unit tests inject a mock sender; no live send happens
unless a caller explicitly enables it outside exam prep.
"""
import json, os, time, urllib.request

try:
    import secretscan as secs
except ImportError:
    from . import secretscan as secs

MIRROR_TYPES = {"task", "result", "approval", "blocked", "done", "error"}
MAX_LEN = 1000
MIN_INTERVAL_S = 5.0


def format_event(ev):
    """One mirrorable event -> compact text, or None if type not mirrored."""
    etype = str(ev.get("type") or "")
    if etype not in MIRROR_TYPES:
        return None
    # Collapse newlines: a forged newline in title/body must not fake
    # additional mirror lines or types in the outgoing message.
    title = " ".join(str(ev.get("title") or ev.get("job_id") or etype).split())[:120]
    body = " ".join(str(ev.get("text") or ev.get("status") or "").split())[:600]
    line = f"[{etype}] {title}"
    if body:
        line += f" — {body}"
    line, _kinds = secs.redact(line)
    return line[:MAX_LEN]


def load_chat_id(agent_bus_home):
    """Chat id from telegram.json (value used only by the sender path)."""
    p = os.path.join(agent_bus_home, "telegram.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f).get("chat_id")
    except Exception:
        return None


def telegram_send_factory(token_path):
    """Real sender: reads token at send time, posts via Bot API. Never logs it."""
    def send(chat_id, text):
        with open(token_path, encoding="utf-8") as f:
            token = f.read().strip()
        data = json.dumps({"chat_id": chat_id, "text": text,
                           "disable_web_page_preview": True}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            resp = json.loads(r.read().decode("utf-8", "replace"))
        return (resp.get("result") or {}).get("message_id")
    return send


class TelegramMirror:
    def __init__(self, state_dir, send_fn=None, chat_id=None, enabled=False,
                 min_interval_s=MIN_INTERVAL_S):
        self.send_fn = send_fn
        self.chat_id = chat_id
        self.enabled = enabled and send_fn is not None
        self.min_interval_s = min_interval_s
        self.state_path = os.path.join(state_dir, "telegram-mirror-seen.json")
        self.seen = []
        self.buffer = []  # [(key, text)] persisted; seen marks only after send
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    saved = json.load(f)
                if isinstance(saved, dict):
                    self.seen = saved.get("seen") or []
                    self.buffer = [tuple(x) for x in (saved.get("buffer") or [])]
                elif isinstance(saved, list):  # legacy format: seen only
                    self.seen = saved
            except Exception:
                self.seen, self.buffer = [], []
        self._last_sent = 0.0

    def _save(self):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"seen": self.seen[-500:],
                       "buffer": [list(x) for x in self.buffer]}, f)

    def queue(self, ev):
        """Queue a mirror event. Returns True if accepted (new, mirrorable).

        Seen is marked ONLY after a successful flush; until then the event
        lives in the persisted buffer, so a crash before send loses nothing
        and a crash after send cannot re-send (buffer cleared on success).
        Empty event_id dedupes by content hash of the formatted text.
        """
        text = format_event(ev)
        if text is None:
            return False
        eid = str(ev.get("event_id") or ev.get("job_id") or "")
        if eid:
            key = eid + ":" + str(ev.get("type") or "")
        else:
            import hashlib
            key = "hash:" + hashlib.sha256(text.encode()).hexdigest()[:16]
        if key in self.seen or any(k == key for k, _t in self.buffer):
            return False
        self.buffer.append((key, text))
        self._save()
        return True

    def flush(self, now=None):
        """Send buffered events coalesced into one message, rate-limited.

        Returns list of message_ids sent (0 or 1). No-op when disabled.
        A sender exception or a None message_id is a failure: buffer and
        seen are left untouched so the next flush retries the same events.
        """
        if not self.enabled or not self.buffer:
            return []
        now = time.time() if now is None else now
        if now - self._last_sent < self.min_interval_s:
            return []
        text = "\n".join(t for _k, t in self.buffer)[:MAX_LEN]
        try:
            mid = self.send_fn(self.chat_id, text)
        except Exception:
            return []
        if mid is None:
            return []
        self.seen.extend(k for k, _t in self.buffer)
        self.buffer = []
        self._save()
        self._last_sent = now
        return [mid]
