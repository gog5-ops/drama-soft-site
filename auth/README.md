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
