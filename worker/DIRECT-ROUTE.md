# Direct local daemon to Muse VM, route check 2026-12-15

Relay health ok v5, loopback 127.0.0.1:47120 only, verified.

1. Tailscale: Muse built-in client outgoing only, accepts none, hosts
nothing, status Not connected. Local daemon cannot dial in. Joining
also needs Man To approve device link. Out.
2. Cloudflare Tunnel: cloudflared not installed, named tunnel needs
Muse Cloudflare account token, sign-in blocked clean profile.
Quick tunnel public ephemeral URL, no auth, violates no public port.
Out.
3. Worker mailbox: safest, code ready tests pass, daemon config only
relay_base_url, pair code single use, daemon token hash only, admin
hash secret only, free tier math in README. Deploy blocked Muse
Google lmntofu Cloudflare sign-in, no Man To login help allowed.
No secret exposure route found deploy without that sign-in.
