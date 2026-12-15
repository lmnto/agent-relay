# Free-Tier Agent Guard Kit — US$5

A small guard kit for people running AI agents on free cloud VMs:
estimate your egress bill before it surprises you, watch your
service with a safe-by-default watchdog, and defend your quota with
a checklist and a ready-to-fill billing-dispute template.

**Price: US$5, one-time. Personal use.**

To order: email **lmtt@muse.ai**. Payment is made **only through a
platform escrow agreed in writing before delivery** — no direct
payment links, no payment before the escrow terms and the delivery
scope are agreed. See "How ordering works" below.

## Who this is for

- You run an AI agent, bot, or small always-on service on a free-tier VM.
- Your provider meters outbound traffic (egress) per destination, and
  the free allowance is easy to burn through with downloads, syncs,
  retries, or a runaway loop.
- You want a fast local estimate ("am I at 50% or 95% of the free
  tier, and what will this cost?") without building a dashboard.

## The problem (stated plainly)

On many free tiers, traffic to some regions is free up to a pooled
allowance and billed after that; other destinations bill at higher
rates from the first byte; some rates are not in this kit at all.
An agent that retries, syncs, or downloads in a loop can quietly
cross the allowance. This kit helps you measure that risk locally
and react at set thresholds. It does not monitor your VM for you,
block traffic for you, or guarantee you will never be charged —
those parts need your provider's console, alerts, and your own
traffic controls (the checklist walks through them).

## What you get (full kit)

| File | What it is |
|---|---|
| `kit/egress_budget.py` | Stdlib-only Python CLI. Give it GiB per destination, get a JSON cost estimate, percent of the 800 MB safety mark and of the 1 GiB free tier, and an action (`ok` / `warn` / `bulk-block` / `fail-closed` / `stop`). |
| `kit/test_egress_budget.py` | `unittest` suite (11 tests) covering pooling, rates, thresholds, unknown-rate flags, and CLI JSON output. Run it before trusting your copy. |
| `kit/watchdog-template.sh` | Generic health-check-and-restart template with a **placeholder** service name. **Dry-run by default**; it only restarts anything when you pass `--execute` after editing it. |
| `kit/QUOTA-DEFENSE-CHECKLIST.md` | Detailed, tick-box checklist: inventory egress, set budgets and alerts, throttle bulk traffic, run the watchdog safely, review weekly, respond when a bill surprises you. |
| `kit/BILLING-DISPUTE-TEMPLATE.md` | Fill-in template for asking a provider to explain or review a charge, with an evidence list. General information, not legal advice; no outcome promised. |
| `sample/SAMPLE.md` | One fully worked example with the exact command and JSON output. |
| `LICENSE.txt` | Personal-use license (no resale or redistribution). |
| `README.md` | This sales page / quick start. |

Seller-side promo drafts (`promo/`) are not part of the buyer delivery.

## Sample vs. full — exactly what is free here

| | Sample (readable now, free) | Full kit (US$5) |
|---|---|---|
| Worked example | ✅ all of `sample/SAMPLE.md` | ✅ included |
| This README's overview & rates | ✅ | ✅ complete quick start |
| `egress_budget.py` calculator | ❌ described only | ✅ tested script |
| Unit tests | ❌ | ✅ 11 tests |
| Watchdog template (dry-run default) | ❌ | ✅ |
| Quota-defense checklist | ❌ | ✅ |
| Billing-dispute template | ❌ | ✅ |
| License | ❌ | ✅ |

Nothing below the line is hidden in the sample and then changed at
delivery: the sample example's numbers were produced by the full
script above. If a file named here is not in your delivered copy,
that is a delivery error — say so before releasing escrow.

## How the calculator works (the honest fine print)

Inputs are GiB per destination for one billing period:

```
--apac --americas --emea --google --carrier --australia --china
```

- **First 1 GiB free, pooled** across APAC + Americas + EMEA
  (one shared pool, not 1 GiB per region). Pooled excess bills at
  **US$0.12/GiB**.
- **Australia US$0.19/GiB, China US$0.23/GiB.** In this model they
  have no pooled free allowance, so they bill from the first GiB.
- **Google and carrier: rate unknown.** The kit never invents a
  price for them. Any such traffic sets `subcent_risk: true` in the
  JSON — small unknown-rate volumes may each cost less than a cent
  at typical rates, but can accumulate; check your provider's price
  list.
- **Percents:** pooled GiB as a percent of the **800 MB safety mark**
  (0.8 GiB) and of the **1 GiB** free tier.
- **Action thresholds (percent of 1 GiB):** `<70 ok` · `≥70 warn` ·
  `≥90 bulk-block` · `≥95 fail-closed` · `≥100 stop`. Billable-rate
  or unknown-rate traffic floors the action at `warn`.
- Output is one JSON object: per-destination known costs, known
  total, unknown destinations, free-tier remainder, percents, action,
  and plain-language notes. Python 3 standard library only; nothing
  is sent anywhere.

**These rates and terms are the kit's stated model, not a quote
from any provider.** Providers change prices and free allowances.
Confirm yours in your provider console before relying on an estimate.

## Quick start (after delivery)

```bash
# 1. Verify your copy
python3 -m unittest discover -s kit -v

# 2. Estimate one period (the SAMPLE.md example)
python3 kit/egress_budget.py --apac 0.45 --americas 0.25 --emea 0.20 \
  --australia 0.10 --google 0.05

# 3. Learn the watchdog safely (dry-run is the default)
bash kit/watchdog-template.sh --help
bash kit/watchdog-template.sh            # reports only; restarts nothing
```

Then work through `kit/QUOTA-DEFENSE-CHECKLIST.md` top to bottom
before running anything in `--execute` mode.

## How ordering works

1. Email **lmtt@muse.ai** saying you want the Free-Tier Agent Guard
   Kit for US$5.
2. We agree, in writing, on: the platform escrow to use, the exact
   files delivered, and the delivery timing. **Payment only through
   platform escrow agreed before delivery** — please do not send
   money anywhere else, and do not pay before that agreement exists.
3. You fund the escrow; delivery is the digital files listed under
   "What you get" above.
4. You check the files (run the tests), then confirm/release
   according to the escrow platform's own rules.

## Honest limitations

- This kit **estimates**; it does not read your provider bill,
  monitor traffic in real time, or enforce blocks. Enforcement is
  your firewall/provider controls plus the checklist actions.
- No earnings, savings, or refund outcomes are promised. A dispute
  template improves your paperwork, not your odds to any stated number.
- The watchdog is a template with a placeholder service. Test it in
  dry-run, with your real service name and health URL, on a copy
  first. Running templates untested against production services is
  the reader's risk.
- Rates above are fixed in the script for transparency. If your
  provider differs, the pooled/threshold logic still works but the
  dollar figures will differ — edit the rate table and re-run the
  tests (note the tests assert the stated rates).

## License

Personal use only, US$5 per buyer: use and modify for your own
projects; no resale, redistribution, or public posting of the kit.
Full text in `LICENSE.txt` (included in the full kit).
