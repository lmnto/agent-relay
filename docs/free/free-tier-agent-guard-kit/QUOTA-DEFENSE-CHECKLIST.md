# Quota-Defense Checklist — Free-Tier Agent Guard Kit

Detailed tick-box checklist for running an AI agent on a free cloud
VM without burning your egress allowance by accident. Work top to
bottom once, then re-run the weekly section.

> Honest scope: this checklist reduces surprise-bill risk. It cannot
> guarantee zero charges. Provider terms, destinations, and rates
> differ — confirm yours in your provider console, and re-check when
> the provider changes them.

Kit thresholds used throughout (percent of the 1 GiB pooled free
tier for APAC / Americas / EMEA):

| Percent | Action | Meaning |
|---:|---|---|
| < 70% | `ok` | Normal operation. |
| ≥ 70% | `warn` | Notice it, check the trend, plan a cut. |
| ≥ 90% | `bulk-block` | Stop bulk/non-essential transfers now. |
| ≥ 95% | `fail-closed` | Essential traffic only; everything else off. |
| ≥ 100% | `stop` | Stop sending; assess cost before resuming. |

## 1. Know your actual terms (before anything else)

- [ ] Open your provider's pricing/usage page for *your* VM type and
      region. Do not rely on blog posts (including this kit) for rates.
- [ ] Write down, per destination: free allowance (if any), price
      after/before the allowance, and reset date/timezone.
- [ ] Note whether the free allowance is pooled across regions (this
      kit models APAC/Americas/EMEA as one 1 GiB pool) or per-region.
- [ ] Note which destinations bill from the first GiB (this kit models
      Australia at $0.19/GiB and China at $0.23/GiB that way).
- [ ] Note destinations whose rate you could not confirm (this kit's
      Google/carrier case). Treat unknown-rate traffic as guilty
      until priced: keep it near zero until you know.
- [ ] Confirm whether billing is per GiB, per GB, or minimum increments,
      and whether inbound, internal, or same-region traffic counts.
      The calculator takes GiB; convert GB→GiB if your console says GB
      (1 GiB ≈ 1.074 GB).
- [ ] Save a dated screenshot/export of the terms page you relied on.

## 2. Inventory your agent's egress

- [ ] List every outbound destination: model/API providers, package
      registries, sync/storage, chat/frontend integrations, backups,
      telemetry, DNS-over-HTTPS, update checks.
- [ ] For each: who initiates it, approximate GiB per day, retry
      behaviour on failure, and whether it is essential.
- [ ] Find the silent senders: retries with no backoff, debug/log
      uploads, "sync everything" jobs, heartbeats to chatty endpoints,
      model/dataset downloads, container image pulls.
- [ ] Check for loops: sync A→B and B→A, watchers re-uploading on
      change events, agents re-sending oversized contexts/prompts.
- [ ] Record last period's GiB per destination from the provider
      console (or your own proxy/log totals if the console lags).
- [ ] Feed those numbers to the calculator (step 4). "Unknown" in the
      console is a finding, not a zero.

## 3. Set budgets and alerts in the provider console

- [ ] Enable provider billing/usage alerts if offered; set the first
      alert well below the free-tier limit (this kit's 70% warn line
      is a reasonable default).
- [ ] Set a hard spending cap / budget limit if the provider offers
      one, and understand what it does (alert only vs. suspend).
- [ ] Know exactly which button stops the VM / outbound traffic, and
      how long a stop takes to take effect.
- [ ] Bookmark the per-destination usage view; know its update lag
      (near-real-time vs. hourly vs. daily) and plan around the lag.
- [ ] Put the period reset date in a calendar with a weekly review
      (section 8).

## 4. Measure with the calculator (weekly, or after any change)

- [ ] Run `python3 -m unittest discover -s kit -v` once on a new copy
      so you trust the arithmetic (11 tests).
- [ ] Run the calculator with the period-to-date GiB per destination:

  ```bash
  python3 kit/egress_budget.py --apac 0.45 --americas 0.25 --emea 0.20 \
    --australia 0.10 --china 0 --google 0.05 --carrier 0
  ```

- [ ] Read all four outputs: known cost, `percent_of_800mb_safety`,
      `percent_of_1gib`, and `action`. The 800 MB mark is your early
      warning: past it, under 200 MB of free tier remains.
- [ ] If `subcent_risk` is true (any Google/carrier GiB), price that
      destination from the provider page before letting it grow — the
      kit deliberately will not invent a rate.
- [ ] Save the JSON output (dated) in your notes folder. A trend of
      saved JSONs beats memory.
- [ ] Project the period-end number: current GiB ÷ days elapsed ×
      days in period. Act on the projection, not just the present.

## 5. Cut egress at the source (before you need controls)

- [ ] Cache: model files, packages, and repeated API responses locally;
      don't re-download per run.
- [ ] Compress where both ends support it (logs, backups, sync payloads).
- [ ] Batch and throttle non-essential syncs/uploads; move them to
      off-peak or to the period's start when the budget is fresh.
- [ ] Cap retries with backoff + jitter + a max attempt count. A retry
      storm is the classic quota killer.
- [ ] Trim chatty payloads: smaller contexts, fewer verbose logs,
      no full-history re-sends.
- [ ] Self-host or mirror heavy assets (images, datasets) once,
      instead of pulling per instance/per restart.
- [ ] Audit systemd units, cron jobs, and containers for forgotten
      jobs still phoning home.
- [ ] Log egress per job (bytes out per timer/unit) where you can.
      What is measured per-job gets fixed per-job.

## 6. Enforce at thresholds (decide now, not at 95%)

Pre-commit these actions so nobody improvises during an incident:

- [ ] **70% — warn:** notify yourself, check the projection, identify
      the top sender, schedule the cut.
- [ ] **90% — bulk-block:** disable bulk jobs (syncs, downloads, log
      shipping, model pulls). Essential agent traffic continues.
- [ ] **95% — fail-closed:** essential traffic only. Pause schedulers,
      webhooks that trigger heavy work, and non-essential integrations.
- [ ] **100% — stop:** stop outbound work entirely until you have read
      the bill/usage, priced the overage, and chosen to resume or wait
      for reset. Note: stopping the agent may not refund already-billed
      GiB — it stops the meter growing.
- [ ] Write down who/what flips each switch (a script flag, a cron
      comment, a provider toggle) and test that the switch works
      *before* you need it — in dry-run first.
- [ ] Keep one cheap, reliable alert path (e.g. the provider's email
      alert) that does not depend on the agent itself staying up.

## 7. Watchdog, safely

- [ ] Read `kit/watchdog-template.sh` fully before running it.
- [ ] Replace the placeholder service name and health URL with yours.
- [ ] Run it in **dry-run** (the default) several times, including
      with the service deliberately stopped, and confirm the output
      says "would restart" — never run `--execute` first.
- [ ] Only after dry-run looks right, test `--execute` once while you
      are watching, ideally with a restart you can afford.
- [ ] If you schedule it (cron/systemd timer), add logging, a sane
      interval (not every minute), and a restart-rate limit so a
      crash-loop doesn't become an egress loop.
- [ ] Remember: a watchdog restarts a *service*; it does not enforce
      egress budgets. Pair it with section 6, don't substitute it.

## 8. Weekly review (15 minutes, same day each week)

- [ ] Pull period-to-date GiB per destination; run the calculator;
      file the JSON with the date.
- [ ] Compare with last week: which destination grew, and why?
- [ ] Check projection vs. thresholds; raise next week's cut early if
      the projection crosses 90%.
- [ ] Skim provider announcements for price/terms changes; update
      your notes (section 1) if anything moved.
- [ ] Glance at spending-cap and alert settings — did an alert actually
      fire at 70%? Test alerts quarterly.
- [ ] Rotate/retire forgotten jobs found in section 2 found again.

## 9. When a bill surprises you anyway

- [ ] Stop the meter first (section 6, 100% step), then investigate.
      Arguing about the bill while traffic runs is how small becomes big.
- [ ] Export the invoice/usage breakdown per destination and date.
      Screenshot the terms that were in effect during the period.
- [ ] Run the calculator on the billed GiB. If the kit's model matched
      your forecast, the issue is traffic, not arithmetic. If it did
      not, find which rate/allowance assumption differs — that gap is
      the core of any dispute.
- [ ] Preserve evidence: agent logs, job schedules, deploy history,
      watchdog logs, alert emails (or their absence).
- [ ] Fill in `kit/BILLING-DISPUTE-TEMPLATE.md` factually; attach the
      evidence; ask one clear question (see template).
- [ ] Send through the provider's official support/billing channel;
      keep the ticket ID and every reply.
- [ ] Do not promise yourself an outcome. Providers may explain,
      adjust, credit, or decline; the template improves the quality
      of the request, not the odds to any number.
- [ ] After resolution (any outcome), fix the cause from sections
      2/5/6 and note the lesson where future-you will see it.

## 10. Period reset ritual

- [ ] Confirm usage reset in the console; run the calculator at zero
      as a sanity check (`python3 kit/egress_budget.py` → `ok`, $0).
- [ ] Re-enable bulk jobs deliberately, one at a time if the last
      period overran.
- [ ] Clear stale alerts/notes from the previous period.
- [ ] Update the dated terms snapshot (section 1) if prices changed.
