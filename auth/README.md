# Drama Soft Site Auth Gateway

Port: `8076`
Site root: delivery-soft static package
DB: `data/auth.db`

## Roles
- guest: `/board/` only
- user: play + library + wishlist (register with invite password, max 50)
- admin: status/queue/admin + enqueue

## Invite password
Default: `MayTheCheeseBeWithYou` (env `DRAMA_INVITE_PASSWORD`)

## Admin
username: `admin` (same password by default)

## Cloudflare
Quick tunnel free hostname under `*.trycloudflare.com` (no custom domain unless Cloudflare account named tunnel).

## Visitor stats (privacy-preserving, IP-deduped)

`today` / `total` / `online` visitor counts (`/api/stats`, updated by
`/api/visit` and `/api/heartbeat`) identify a visitor by a **salted HMAC of
their effective public client IP** — `HMAC(stats_salt, "ip:" + normalized_ip)`.
Only that hash is ever stored; plaintext IP and User-Agent are never written
to disk. The salt lives in `data/stats-salt` (mode `0600`, generated on first
use) and stats are kept in an isolated `data/stats.db`, separate from
`auth.db`.

### Effective client IP

1. `CF-Connecting-IP` is trusted **only** when the TCP peer is loopback
   (`127.0.0.1` / `::1`) — that's the local `cloudflared` process, the one
   trusted proxy in front of this gateway.
2. Any other (direct) peer is untrusted: forwarded headers are ignored
   entirely and `self.client_address[0]` is used, so a direct connection
   cannot spoof its identity via that header.
3. IPv4/IPv6 values are normalized with Python's `ipaddress` module; an
   invalid/unparseable value falls back safely to the peer address.

### Same IP = one visitor (NAT tradeoff, intentional)

Because identity is per public IP rather than per browser/cookie, the same
person switching browsers or clearing cookies no longer counts twice — but
multiple people sharing one NAT'd public IP (office wifi, campus network,
some mobile carriers) will undercount. This is an intentional privacy/accuracy
tradeoff: it trades a small amount of undercounting for not persisting any
reversible per-browser identifier. A changed IP (VPN, mobile network, new
public IP) is counted as a new visitor. `online` uses the same IP identity
with a 5-minute heartbeat window, so multiple tabs/sessions from one IP also
count once.

### Versioned schema — legacy cookie history is never touched or mixed

Before this change, visitor identity was a random first-party `drama_vid`
cookie hash, stored in `visitors` / `daily` / `online` tables inside
`stats.db`. Those tables are **kept as-is** for audit/rollback — nothing in
the gateway writes to them anymore. All new reads/writes go through
versioned `visitors_ip_v1` / `daily_ip_v1` / `online_ip_v1` tables, and
`/api/stats` reports only from those. The two identity spaces are never
merged, so pre-existing cookie-based history and new IP-based history don't
mix, and no history is deleted.

### Capacity + fail-safe

The 5-minute-window online cap (`DRAMA_VISITOR_CAP`, default 50) is enforced
atomically via `BEGIN IMMEDIATE` so concurrent arrivals can't overshoot it.
Admin sessions are always exempt and never counted. Every stats code path
fails open/safe on error (returns `{"ok": false}` or simply skips the
counter) — a stats-db hiccup must never block login, library, or playback.

### Tests

`auth/tests/test_ip_visitor_stats.py` (run with `pytest auth/tests`) covers:
trusted-proxy vs. direct-peer handling, spoofed-header rejection, IPv4/IPv6
normalization + invalid-value fallback, same-IP dedup across different
cookies, 5-minute online expiry, admin capacity exemption, atomic 50-slot cap
under concurrency, absence of plaintext IP/UA in SQLite, and that legacy
cookie tables stay untouched while `/api/stats` reports only the versioned
IP tables. All tests run against a throwaway tmp directory and never touch
the real `data/` path.
