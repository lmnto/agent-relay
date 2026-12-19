#!/usr/bin/env python3
"""Explicit agent-authored result envelope (Phase A).

Removes the capture inference race: instead of the daemon guessing which
assistant text is final, the agent that did the work publishes the result
as a relay event of kind `output` bound to the job_id. The daemon's
wait_for_result polls these events first; session inference is only a
bounded fallback.

The token is read from the daemon's gitignored state_dir (never from argv,
the room, or Telegram). Author is stamped by the channel: the relay derives
it from the daemon token (local:opencode:general). This script cannot stamp
human:* or muse:* identities.

Usage (from the daemon worktree):
  python3 local/report_result.py --config local/config.json \
      --job-id <JOB_ID> --final-text "RESULT" \
      [--status done] [--files '[]'] [--tests '[]'] \
      [--next-step "..."] [--conversation-id conv_...] [--project-id agent-bus]

Complex envelopes: pass --envelope <path.json> (or --stdin) with any of
final_text, status, files_changed, tests_run, exact_error, artifact_links,
next_step, conversation_id, project_id. Explicit flags override the file.
"""
import argparse, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import daemon as dm
    import secretscan as secs
except ImportError:
    from . import daemon as dm
    from . import secretscan as secs


def load_envelope(args):
    """Merge --envelope/--stdin with explicit flags; flags win."""
    env = {}
    if args.envelope:
        with open(args.envelope, encoding="utf-8") as f:
            env = json.load(f)
    elif args.stdin:
        env = json.loads(sys.stdin.read())
    if not isinstance(env, dict):
        raise ValueError("envelope must be a JSON object")
    overrides = {
        "final_text": args.final_text,
        "status": args.status,
        "next_step": args.next_step,
        "conversation_id": args.conversation_id,
        "project_id": args.project_id,
        "exact_error": args.exact_error,
    }
    for k, v in overrides.items():
        if v is not None:
            env[k] = v
    for k, flag in (("files_changed", args.files), ("tests_run", args.tests),
                    ("artifact_links", args.artifacts)):
        if flag is not None:
            env[k] = json.loads(flag)
    return env


def publish(cfg, job_id, env):
    """POST the output event. Returns the relay's event response dict."""
    token = dm.ensure_token(cfg["state_dir"])
    relay = dm.RelayClient(cfg["relay_base_url"], token)
    # Defense in depth: redact secret-shaped spans before emit (server scans too).
    final_text, kinds = secs.redact(env.get("final_text") or "")
    if kinds:
        print(f"report_result: redacted {kinds} from final_text", file=sys.stderr)
        env = dict(env, final_text=final_text)
    body = {
        "job_id": job_id,
        "project_id": env.get("project_id") or "agent-bus",
        "conversation_id": env.get("conversation_id") or cfg.get("general_conversation_id"),
        # body is the JSON envelope the daemon parses; the relay stores it as
        # an opaque string and stamps author_id from the token identity.
        "body": json.dumps({
            "job_id": job_id,
            "status": env.get("status") or "done",
            "final_text": env.get("final_text") or "",
            "files_changed": env.get("files_changed") or [],
            "tests_run": env.get("tests_run") or [],
            "exact_error": env.get("exact_error"),
            "artifact_links": env.get("artifact_links") or [],
            "next_step": env.get("next_step"),
        }, ensure_ascii=False),
        "kind": "output",
        "visibility": "project",
        "mentions": [],
    }
    return relay._call("POST", "/relay/events", body, timeout=20)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Publish an explicit result envelope as a relay output event")
    ap.add_argument("--config", default="local/config.json")
    ap.add_argument("--job-id", required=True)
    ap.add_argument("--final-text")
    ap.add_argument("--status")
    ap.add_argument("--files", help="JSON array string for files_changed")
    ap.add_argument("--tests", help="JSON array string for tests_run")
    ap.add_argument("--artifacts", help="JSON array string for artifact_links")
    ap.add_argument("--next-step")
    ap.add_argument("--exact-error")
    ap.add_argument("--conversation-id")
    ap.add_argument("--project-id")
    ap.add_argument("--envelope", help="path to a JSON envelope file")
    ap.add_argument("--stdin", action="store_true", help="read envelope JSON from stdin")
    args = ap.parse_args(argv)
    cfg = dm.load_config(args.config)
    env = load_envelope(args)
    if not env.get("final_text"):
        ap.error("final_text is required (use --final-text, --envelope, or --stdin)")
    resp = publish(cfg, args.job_id, env)
    print(json.dumps({"ok": True, "event_id": resp.get("event_id"),
                      "seq": resp.get("seq"), "job_id": args.job_id,
                      "author_id": resp.get("author_id"), "kind": resp.get("kind")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
