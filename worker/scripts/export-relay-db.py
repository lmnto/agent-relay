#!/usr/bin/env python3
"""Export relay.db (SQLite) to Worker import JSON. Token hashes only, no secrets.
Usage: export-relay-db.py /path/relay.db > import.json   (chmod 600 import.json)
Then:  curl -X POST $WORKER/relay/admin/import -H "Authorization: Bearer $ADMIN" --data @import.json
Import is one-time: Worker refuses when mailbox non-empty."""
import json, sqlite3, sys

db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
db.row_factory = sqlite3.Row
rows = lambda q: [dict(r) for r in db.execute(q)] if db.execute(
    "select 1 from sqlite_master where type='table' and name=?", (q.split()[3],)).fetchone() else []

jobs = []
for j in rows("select * from jobs"):
    j["limits"] = json.loads(j.pop("limits_json") or "{}")
    j["result"] = json.loads(j.pop("result_json") or "null")
    j["status"] = j["state"]
    j["claimed_by"] = None
    if j["state"] in ("claimed", "admitted", "working"):
        j["state"] = j["status"] = "pending"  # lease does not survive migration
        j["lease_expires_at"] = None
    j["suggested_admission_id"] = f"adm_{j['job_id']}"
    jobs.append(j)

events = []
for e in rows("select * from events"):
    e["mentions"] = json.loads(e["mentions"] or "[]")
    events.append(e)

identities = []
for i in rows("select * from identities"):
    i["capabilities"] = json.loads(i.pop("capabilities_json") or "[]")
    identities.append(i)

token_hashes = {r["agent_id"]: r["token_hash"] for r in rows("select * from daemon_tokens")}

json.dump({"jobs": jobs, "events": events, "identities": identities,
           "daemon_token_hashes": token_hashes}, sys.stdout)
print(f"\njobs={len(jobs)} events={len(events)} identities={len(identities)} tokens={len(token_hashes)}", file=sys.stderr)
