// Durable Object SQLite row layout for mailbox state.
//
// Why not one storage.put("state", wholeState): the key-value API on a
// Durable Object caps a value at 128 KiB. Jobs plus events pass that
// quickly, then every save fails. SQLite-backed DOs (the only kind on
// Workers Free) expose ctx.storage.sql, so state is split into rows:
// one row per job/event/identity/token/heartbeat, plus a meta row.
// Saves diff against the last serialized rows and only write changes,
// which keeps rows-written quota use low on heartbeat/claim polls.

export function flattenState(s) {
  const rows = new Map();
  rows.set("meta", JSON.stringify({
    version: s.version, seq: s.seq, importedAt: s.importedAt,
  }));
  for (const [id, v] of Object.entries(s.jobs ?? {})) rows.set(`job:${id}`, JSON.stringify(v));
  for (const e of s.events ?? []) rows.set(`event:${e.seq}`, JSON.stringify(e));
  for (const [id, v] of Object.entries(s.identities ?? {})) rows.set(`identity:${id}`, JSON.stringify(v));
  for (const [id, v] of Object.entries(s.daemonTokens ?? {})) rows.set(`token:${id}`, JSON.stringify(v));
  for (const [id, v] of Object.entries(s.pairingCodes ?? {})) rows.set(`pair:${id}`, JSON.stringify(v));
  for (const [id, v] of Object.entries(s.heartbeats ?? {})) rows.set(`heartbeat:${id}`, JSON.stringify(v));
  for (const [day, v] of Object.entries(s.usage ?? {})) rows.set(`usage:${day}`, JSON.stringify(v));
  return rows;
}

export function unflattenState(rows) {
  if (!rows.size) return null;
  const s = {
    version: 5, seq: 0, jobs: {}, events: [], identities: {},
    daemonTokens: {}, pairingCodes: {}, heartbeats: {}, usage: {},
    importedAt: null,
  };
  for (const [k, v] of rows) {
    const val = JSON.parse(v);
    if (k === "meta") { s.version = val.version ?? 5; s.seq = val.seq ?? 0; s.importedAt = val.importedAt ?? null; }
    else if (k.startsWith("job:")) s.jobs[k.slice(4)] = val;
    else if (k.startsWith("event:")) s.events.push(val);
    else if (k.startsWith("identity:")) s.identities[k.slice(9)] = val;
    else if (k.startsWith("token:")) s.daemonTokens[k.slice(6)] = val;
    else if (k.startsWith("pair:")) s.pairingCodes[k.slice(5)] = val;
    else if (k.startsWith("heartbeat:")) s.heartbeats[k.slice(10)] = val;
    else if (k.startsWith("usage:")) s.usage[k.slice(6)] = val;
  }
  s.events.sort((a, b) => a.seq - b.seq);
  return s;
}

// Returns {puts: [[key, value]...], deletes: [key...]} to go prev -> next.
export function diffRows(prev, next) {
  const puts = [], deletes = [];
  for (const [k, v] of next) if (prev.get(k) !== v) puts.push([k, v]);
  for (const k of prev.keys()) if (!next.has(k)) deletes.push(k);
  return { puts, deletes };
}
