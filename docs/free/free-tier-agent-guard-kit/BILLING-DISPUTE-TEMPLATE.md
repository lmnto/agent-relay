# Billing Dispute Template — request for explanation / review

Copy this file, fill every `[bracket]`, delete the guidance lines in
italics, and send through your provider's official support/billing
channel. Keep factual and short. This template is general information,
not legal advice, and it does not guarantee a credit or any outcome.

---

**Subject:** Request for explanation and review of egress charge
`[invoice/ticket reference]` — account `[account ID/email]`

Hello `[provider]` billing team,

I am writing about egress charge(s) on invoice `[invoice #] dated
[date]`, totalling `[amount + currency]`, for the VM
`[instance name/ID, region]`, billing period `[start]–[end]`
(`[timezone]`, as shown in the console).

**What the console/invoice shows** (per destination, as billed):

| Destination | GiB billed | Rate applied | Charge |
|---|---:|---:|---:|
| APAC / Americas / EMEA (pooled) | [ ] | [ ] | [ ] |
| Australia | [ ] | [ ] | [ ] |
| China | [ ] | [ ] | [ ] |
| Google / carrier (if any) | [ ] | [ ] | [ ] |
| **Total** | [ ] | | **[ ]** |

**What I expected, and why:** `[one or two sentences: e.g. "My
understanding from the pricing page snapshot dated [date] was that
the first 1 GiB pooled across APAC/Americas/EMEA was free, so usage
of [X] GiB pooled should have cost [Y]."]`

**My own estimate** (attach calculator JSON if you have it):
`[paste/run: python3 kit/egress_budget.py --apac ... and summarise
known total, percents, and any unknown-rate destinations here]`

**What I am asking:**

1. Please confirm the rate(s) and free allowance applied to each
   destination above, and where they are published.
2. Please confirm whether any charge includes traffic I cannot
   attribute to the VM (e.g. `[no outbound jobs scheduled on dates /
   VM stopped during period — only if true]`).
3. If any part was billed differently from the published terms above,
   please review and adjust it. If the billing is correct as charged,
   please point me to the governing terms so I can correct my records.

**Timeline:** `[date]` VM created · `[date]` first alert/usage seen ·
`[date]` traffic stopped/changed · `[date]` invoice issued.

**Evidence attached:**

- [ ] Invoice / billing export for the period
- [ ] Per-destination usage export (with dates)
- [ ] Dated snapshot of the pricing/terms page relied on
- [ ] Calculator JSON output for the same GiB figures
- [ ] Agent/job logs showing outbound activity (or absence) per date
- [ ] Alert emails received (or note that none were received, if true)

I have stopped/reduced outbound traffic while this is reviewed
`[only if true — state what you actually did]`. Please reference
`[invoice #]` in your reply. Thank you for checking.

`[Name]`
`[Account email]`
`[Optional: phone / preferred contact]`

---

## Before you send — checklist

- [ ] Every bracket filled; no `[ ]` left behind.
- [ ] Figures copied from the invoice/console, not from memory.
- [ ] Attachments actually attached and named clearly.
- [ ] Tone factual; no threats, no invented entitlements, no claims
      you cannot evidence (e.g. "service was down" needs logs).
- [ ] You have asked for the governing rate/terms, not just a refund —
      providers answer verifiable questions better.
- [ ] Sent via the official channel; ticket/reference ID saved.
- [ ] Follow-ups kept in the same thread, with dates.

## If they decline

- [ ] Ask once, politely, which published term governs the charge.
- [ ] Save the full thread and the final invoice.
- [ ] Fix the traffic cause (see `QUOTA-DEFENSE-CHECKLIST.md`
      sections 5–6) so the next period is a non-event.
- [ ] Consider your provider's formal complaint/escalation or
      payment-provider options if you believe one genuinely applies;
      general information only — seek qualified advice for your
      situation before asserting legal rights.
