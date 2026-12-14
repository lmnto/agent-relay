# Egress and free tier

Scope: the Muse VM OpenCode setup on the free tier. Relay v5 on the
Perihel VM.

## VM

- Relay v5 on the Perihel VM: GCP e2-micro in us-west1-b, Premium static IP.
- December egress: 23.8MB, 2.97% of the 800MB safety budget, 2.38% of the 1GB Always Free limit.
- The month used about 11099 requests, average ~2.1KB per response.
- Projected ~52MB/month.

## Egress counting

- Two bases: the 800MB safety budget (800,000,000 bytes by default, settable with RELAY_EGRESS_BUDGET_BYTES) and the 1GB Always Free limit (1,000,000,000 bytes).
- Bytes are counted per UTC month in egress_month.
- The count is an estimate of response payload bytes; when a response is gzip encoded, the compressed size is counted.
- Only responses that leave the VM count: forwarded by Caddy, or from a non-loopback client.

## Thresholds and levels

- Alert thresholds: 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100.
- When used reaches a threshold percent of a basis, one alert event fires for that threshold and basis.
- It fires once per month per (basis, threshold); a recrossed threshold does not fire again.
- Status level: warn at >=70% of the 800MB budget, blocked at >=90%.
- At >=90%, bulk reads (GET /relay/jobs, /relay/projects, /relay/events, /relay/identities, /relay/capabilities) return 429. Heartbeat, claim, result, and status keep working.
- At >=95%, nonessential POST events and bids are blocked (fail closed) until below 95% or next month.
- alert, approval, and status events, and daemon heartbeat/claim/result, stay allowed.
- Alert events carry notify=deferred. The relay sends no Telegram.
- Telegram notify is private: only post-exam or for approval/blocked events.

## Payload caps

- body: 131072
- instruction: 32768
- event body: 8192
- final text: 16384

## Transport

- Events are polled incrementally with a since cursor.
- ETag/304: repeating the same event query with the stored ETag returns 304 and no events.
- Responses over 1KB are gzip encoded when the client sends Accept-Encoding: gzip.

## Artifacts

- artifact_links are references only: path, url, sha, size.
- No blob content through the relay.
- Large files, screenshots, transcripts: send an artifact link.

## Relay is text only

Jobs, events, bids, and results travel as JSON text. No binary blobs through the relay.

## External contact

- No external website pinging from Perihel.
- The only external endpoints Perihel contacts: OpenCode, GitHub, Telegram relay.
- No uptime ping service.
- Cloudflare: free plan only.
- Bulk UI/static goes to Cloudflare Pages (static only).
- No Workers Paid, no paid add-ons, no R2 over free, no large media through free paths.
- A Cloudflare Tunnel is free in the plan, but a Tunnel does not remove VM egress; the bytes still leave GCP.
- No large Tunnel traffic.
- cloudflared is inactive.

## Premium to Standard: do not switch

Switching Premium to Standard requires removing the external IP and then adding a Standard IP.

- The new IP is probably different.
- sslip DNS and the certificate would need renewal; the daemon URL would break.
- Public internet latency would change.
- This needs proof of rollback.
- Requires Man To approval.

MUSEVM-DOCS-OK
