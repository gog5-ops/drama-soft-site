# Cloudflare domain for cheesedramalibrary

## Quick Tunnel (current)
- Free, no account.
- Hostname random: `*.trycloudflare.com`
- **Cannot** set custom name like `cheesedramalibrary`.
- URL changes when the process restarts.

Current: see PUBLIC_URL.txt

## Named Tunnel + custom hostname (what you want)
Requires:
1. Cloudflare account login (`cloudflared tunnel login`) → creates `~/.cloudflared/cert.pem`
2. A domain on Cloudflare (free plan OK), e.g. `example.com`
3. Then:
   ```bash
   cloudflared tunnel create cheese-drama
   cloudflared tunnel route dns cheese-drama cheesedramalibrary.example.com
   # config.yml ingress -> http://127.0.0.1:8076
   cloudflared tunnel run cheese-drama
   ```
Result examples:
- `https://cheesedramalibrary.example.com`
- or apex if you own `cheesedramalibrary.com` and add it to Cloudflare

Without a domain you control, Cloudflare will not give a permanent custom free subdomain under trycloudflare.com.
