import { test } from "node:test";
import assert from "node:assert/strict";
import { Mailbox } from "../src/core.js";
import { flattenState, unflattenState, diffRows } from "../src/storage.js";

test("state round-trips through rows, no single huge value", () => {
  const box = new Mailbox();
  box.makePairingCode("codehash", "local:opencode:general");
  box.pair("codehash", "tokenhash", "Toto");
  box.heartbeat("local:opencode:general", { machine: "Toto" });
  const job = box.createJob({ title: "t", instruction: "do it", assignee_id: "local:opencode:general" });
  for (let i = 0; i < 300; i++)
    box.createEvent("muse:cloud", { kind: "note", body: "x".repeat(500) + i });
  const rows = flattenState(box.s);
  // Every row stays far under the 128 KiB DO value cap that the old
  // single-value save would have blown past with this many events.
  for (const v of rows.values()) assert.ok(v.length < 128 * 1024);
  const back = unflattenState(rows);
  assert.equal(back.jobs[job.job_id].title, "t");
  assert.equal(back.events.length, 300);
  assert.equal(back.events[299].seq > back.events[0].seq, true);
  assert.equal(back.daemonTokens["local:opencode:general"].hash, "tokenhash");
  assert.equal(back.seq, box.s.seq);
});

test("diff writes only changed rows, deletes pruned rows", () => {
  const box = new Mailbox();
  const before = flattenState(box.s);
  box.createJob({ title: "t", instruction: "do it" });
  const after = flattenState(box.s);
  const { puts, deletes } = diffRows(before, after);
  assert.equal(deletes.length, 0);
  assert.ok(puts.length <= 2); // meta seq + the new job row
  assert.ok(puts.some(([k]) => k.startsWith("job:")));
  const back = diffRows(after, before);
  assert.ok(back.deletes.some((k) => k.startsWith("job:")));
});
