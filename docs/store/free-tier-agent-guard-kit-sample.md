# Sample — one worked example (free preview)

This is the sample you can read before buying: one complete run of the
calculator from the full kit, with every number checked against the
script. The full kit adds the tested script itself, the watchdog
template, the defense checklist, and the billing-dispute template
(see the table in `README.md`).

## Scenario

One billing period on a free-tier VM. Egress measured per destination
(from your provider's usage breakdown, or your own transfer logs):

| Destination | GiB |
|---|---:|
| APAC | 0.45 |
| Americas | 0.25 |
| EMEA | 0.20 |
| Australia | 0.10 |
| China | 0 |
| Google | 0.05 |
| Carrier | 0 |

## Command (full kit)

```bash
python3 kit/egress_budget.py \
  --apac 0.45 --americas 0.25 --emea 0.20 \
  --australia 0.10 --china 0 --google 0.05 --carrier 0
```

## Result (key fields, abridged JSON)

```json
{
  "pooled_free_tier_regions_gib": 0.9,
  "free_remaining_gib": 0.1,
  "billable_pooled_gib": 0.0,
  "percent_of_800mb_safety": 112.5,
  "percent_of_1gib": 90.0,
  "cost_usd": {
    "pooled_billable": 0.0,
    "australia": 0.019,
    "china": 0.0,
    "known_total": 0.019,
    "google": null,
    "carrier": null,
    "unknown_note": "rate unknown; not estimated"
  },
  "unknown_destinations": ["google"],
  "subcent_risk": true,
  "action": "bulk-block"
}
```

## How to read it

- **Pooled free tier:** APAC + Americas + EMEA = 0.45 + 0.25 + 0.20 =
  **0.90 GiB**. The first 1 GiB is free pooled across those three
  regions, so pooled cost is **$0** and **0.10 GiB** of free tier
  remains. (It is one shared pool — not 1 GiB per region.)
- **800 MB safety mark:** 0.90 GiB is **112.5%** of the 0.8 GiB safety
  mark — you are inside the last 200 MB before the free tier ends.
- **1 GiB tier:** 0.90 GiB is **90.0%** of the free tier. At the kit's
  thresholds that is exactly the **bulk-block** line
  (70 warn · 90 bulk-block · 95 fail-closed · 100 stop).
- **Australia:** 0.10 GiB × $0.19/GiB = **$0.019**. In this kit's model
  Australia (and China) have no pooled free allowance, so they bill
  from the first GiB at their own rates.
- **Known total:** $0.019. That is the estimate from known rates only.
- **Google 0.05 GiB:** rate **unknown** in this kit, so no price is
  invented. It is flagged `subcent_risk: true` — small unknown-rate
  volumes may each cost less than a cent at typical rates, but they
  can accumulate, so check your provider's price list before letting
  this grow.

## What you would do next

At "bulk-block": stop bulk/non-essential transfers (large syncs,
model downloads, log uploads), keep only essential agent traffic,
and re-check usage before the period resets. If pooled usage hits
95% switch to fail-closed, and at 100% stop — those actions are
defined in the checklist in the full kit.

---

*Sample numbers are an illustration of the calculator's arithmetic
with the kit's stated rates (APAC/Americas/EMEA $0.12/GiB after the
free tier, Australia $0.19, China $0.23, Google/carrier unknown).
They are not a quote from any provider. Verify rates and free-tier
terms in your own provider console.*
