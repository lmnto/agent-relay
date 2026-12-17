#!/usr/bin/env python3
"""Egress budget estimator for a free-tier cloud VM (stdlib only).

Estimates USD cost from GiB transferred per destination, applies the
first 1 GiB free (pooled across APAC / Americas / EMEA), and reports an
action level against the 1 GiB free tier:

    < 70%    ok
    >= 70%   warn
    >= 90%   bulk-block
    >= 95%   fail-closed
    >= 100%  stop

Rates (USD/GiB, as specified for this kit):
    apac / americas / emea  0.12  (after the pooled 1 GiB free tier)
    australia               0.19  (no pooled free allowance applied)
    china                   0.23  (no pooled free allowance applied)
    google / carrier        unknown -- flagged, never priced here

Percentages reported:
    percent_of_800mb_safety  pooled GiB as % of a 0.8 GiB safety mark
    percent_of_1gib          pooled GiB as % of the 1 GiB free tier

The action is governed by percent_of_1gib. Any billable-rate traffic
(australia / china) or unknown-rate traffic (google / carrier) floors
the action at "warn", because that traffic has no free allowance (or
no known price) in this model.

Output is a single JSON object on stdout. This tool estimates only;
it does not monitor a VM, block traffic, or read provider billing.
"""

import argparse
import json
import sys

FREE_TIER_GIB = 1.0
SAFETY_MARK_GIB = 0.8  # 800 MB safety mark, treated as 0.8 GiB

RATES_USD_PER_GIB = {
    "apac": 0.12,
    "americas": 0.12,
    "emea": 0.12,
    "australia": 0.19,
    "china": 0.23,
    # "google" and "carrier" intentionally absent: rate unknown.
}

POOLED_REGIONS = ("apac", "americas", "emea")
PAID_RATE_REGIONS = ("australia", "china")
UNKNOWN_REGIONS = ("google", "carrier")
ALL_DESTINATIONS = POOLED_REGIONS + UNKNOWN_REGIONS + PAID_RATE_REGIONS

# Ordered escalation ladder; thresholds are lower bounds (percent of 1 GiB).
ACTION_LADDER = ("ok", "warn", "bulk-block", "fail-closed", "stop")
THRESHOLDS = (
    (100.0, "stop"),
    (95.0, "fail-closed"),
    (90.0, "bulk-block"),
    (70.0, "warn"),
)


def action_for_percent(percent_of_1gib):
    """Return the action string for a percent-of-free-tier value."""
    for threshold, action in THRESHOLDS:
        if percent_of_1gib >= threshold:
            return action
    return "ok"


def _escalate(action, floor):
    """Raise `action` to at least `floor` on the escalation ladder."""
    if ACTION_LADDER.index(action) < ACTION_LADDER.index(floor):
        return floor
    return action


def estimate(apac=0.0, americas=0.0, emea=0.0, google=0.0, carrier=0.0,
             australia=0.0, china=0.0):
    """Compute the cost estimate dict from GiB per destination.

    Raises ValueError on any negative input.
    """
    inputs = {
        "apac": float(apac),
        "americas": float(americas),
        "emea": float(emea),
        "google": float(google),
        "carrier": float(carrier),
        "australia": float(australia),
        "china": float(china),
    }
    for name, value in inputs.items():
        if value < 0:
            raise ValueError(f"--{name} must be >= 0, got {value}")

    pooled_gib = sum(inputs[r] for r in POOLED_REGIONS)
    free_used_gib = min(pooled_gib, FREE_TIER_GIB)
    free_remaining_gib = max(0.0, FREE_TIER_GIB - pooled_gib)
    billable_pooled_gib = max(0.0, pooled_gib - FREE_TIER_GIB)

    pooled_rate = RATES_USD_PER_GIB["apac"]  # same rate for all three
    cost_pooled = billable_pooled_gib * pooled_rate
    cost_australia = inputs["australia"] * RATES_USD_PER_GIB["australia"]
    cost_china = inputs["china"] * RATES_USD_PER_GIB["china"]
    known_cost = cost_pooled + cost_australia + cost_china

    unknown_gib = sum(inputs[r] for r in UNKNOWN_REGIONS)
    unknown_destinations = [r for r in UNKNOWN_REGIONS if inputs[r] > 0]
    # Sub-cent risk: unknown-rate destinations cannot be priced from the
    # rates above, so even a small volume is an unquantified exposure
    # (at the $0.12/GiB reference rate, < ~0.083 GiB would cost < $0.01,
    # but the true rate is unknown, so no cent-level estimate is made).
    subcent_risk = unknown_gib > 0

    percent_of_1gib = pooled_gib / FREE_TIER_GIB * 100.0
    percent_of_800mb = pooled_gib / SAFETY_MARK_GIB * 100.0

    action = action_for_percent(percent_of_1gib)
    paid_or_unknown = (
        inputs["australia"] > 0 or inputs["china"] > 0 or unknown_gib > 0
    )
    if paid_or_unknown:
        action = _escalate(action, "warn")

    notes = []
    if billable_pooled_gib > 0:
        notes.append(
            "Pooled APAC/Americas/EMEA usage exceeds the 1 GiB free tier; "
            "excess is billed at USD 0.12/GiB."
        )
    else:
        notes.append(
            "Pooled APAC/Americas/EMEA usage is within the 1 GiB free tier."
        )
    if inputs["australia"] > 0:
        notes.append(
            "Australia egress billed at USD 0.19/GiB from the first GiB "
            "(no pooled free allowance applied in this model)."
        )
    if inputs["china"] > 0:
        notes.append(
            "China egress billed at USD 0.23/GiB from the first GiB "
            "(no pooled free allowance applied in this model)."
        )
    if subcent_risk:
        notes.append(
            "google/carrier rate is UNKNOWN in this kit: cost is not "
            "estimated. Flagged as sub-cent/unknown-rate risk -- verify "
            "the provider price list; small volumes may each cost less "
            "than one cent at typical rates but can accumulate."
        )
    if percent_of_800mb >= 100.0:
        notes.append(
            "Usage has passed the 800 MB safety mark, leaving less than "
            "200 MB of the 1 GiB free tier."
        )

    return {
        "inputs_gib": {name: inputs[name] for name in ALL_DESTINATIONS},
        "pooled_free_tier_regions_gib": round(pooled_gib, 6),
        "free_tier_gib": FREE_TIER_GIB,
        "free_used_gib": round(free_used_gib, 6),
        "free_remaining_gib": round(free_remaining_gib, 6),
        "billable_pooled_gib": round(billable_pooled_gib, 6),
        "percent_of_800mb_safety": round(percent_of_800mb, 2),
        "percent_of_1gib": round(percent_of_1gib, 2),
        "safety_mark_gib": SAFETY_MARK_GIB,
        "rates_usd_per_gib": {
            "apac": RATES_USD_PER_GIB["apac"],
            "americas": RATES_USD_PER_GIB["americas"],
            "emea": RATES_USD_PER_GIB["emea"],
            "australia": RATES_USD_PER_GIB["australia"],
            "china": RATES_USD_PER_GIB["china"],
            "google": None,
            "carrier": None,
        },
        "cost_usd": {
            "pooled_billable": round(cost_pooled, 4),
            "australia": round(cost_australia, 4),
            "china": round(cost_china, 4),
            "known_total": round(known_cost, 4),
            "google": None,
            "carrier": None,
            "unknown_note": (
                "rate unknown; not estimated" if subcent_risk else "no usage"
            ),
        },
        "unknown_destinations": unknown_destinations,
        "unknown_gib": round(unknown_gib, 6),
        "subcent_risk": subcent_risk,
        "action": action,
        "thresholds_percent_of_1gib": {
            "warn": 70,
            "bulk-block": 90,
            "fail-closed": 95,
            "stop": 100,
        },
        "total_gib_all_destinations": round(sum(inputs.values()), 6),
        "notes": notes,
    }


def build_parser():
    parser = argparse.ArgumentParser(
        description=(
            "Estimate egress cost (JSON) from GiB per destination. "
            "First 1 GiB free pooled across apac/americas/emea; then "
            "USD 0.12/GiB. Australia USD 0.19/GiB, China USD 0.23/GiB. "
            "Google/carrier rates are unknown and flagged, not priced."
        )
    )
    for name in ALL_DESTINATIONS:
        extra = ""
        if name in UNKNOWN_REGIONS:
            extra = " (rate unknown; flagged sub-cent risk)"
        parser.add_argument(
            f"--{name}",
            type=float,
            default=0.0,
            metavar="GIB",
            help=f"GiB sent to {name} in the period{extra}",
        )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    values = {name: getattr(args, name) for name in ALL_DESTINATIONS}
    try:
        result = estimate(**values)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
