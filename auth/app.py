#!/usr/bin/env python3
"""Drama soft-site auth gateway.

Roles:
  guest  - board only (no password)
  user   - detail/play/wishlist after shared password
  admin  - full ops (status/queue/downloads)

Registration temporarily disabled. Shared password unlocks detail pages.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse, unquote

ROOT = Path("/opt/opshub/state/drama/soft-site-auth")
DATA = ROOT / "data"
DB = DATA / "auth.db"
SITE = Path(
    os.environ.get(
        "DRAMA_SOFT_SITE",
        "/opt/opshub/state/drama/subtitles/the-devil-s-little-prince-is-hiding-again/delivery-soft",
    )
)
# Soft batch media for multi-title catalogs lives as symlinks under SITE/titles/<slug>/EP..
# that resolve into per-title soft-batches dirs. Allow serving those real files.
SOFT_MEDIA_ROOT = Path(
    os.environ.get(
        "DRAMA_SOFT_MEDIA_ROOT",
        "/opt/opshub/state/drama/subtitles",
    )
).resolve()
SOFT_QUEUE_PY = Path("/opt/opshub/state/drama/soft-queue/soft_queue.py")
WISHLIST_JSON = DATA / "wishlist.json"
NARTO_DL = Path("/opt/opshub/releases/drama/current/scripts/narto-drama-download.py")
PY = sys.executable

INVITE_PASSWORD = os.environ.get("DRAMA_INVITE_PASSWORD") or ""
ADMIN_USERNAME = os.environ.get("DRAMA_ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("DRAMA_ADMIN_PASSWORD") or INVITE_PASSWORD
MAX_USERS = int(os.environ.get("DRAMA_MAX_USERS", "50"))
SESSION_DAYS = 14
HOST = os.environ.get("DRAMA_AUTH_HOST", "0.0.0.0")
PORT = int(os.environ.get("DRAMA_AUTH_PORT", "8076"))

# path prefixes by minimum role
# guest=0 user=1 admin=2
ROLE_LEVEL = {"guest": 0, "user": 1, "admin": 2}

# Public paths (no login)
PUBLIC_EXACT = {
    "/",
    "/login",
    "/api/health",
    "/api/me",
    "/api/login",
    "/api/logout",
    "/favicon.ico",
}
PUBLIC_PREFIX = (
    "/board/",
    "/static/",
)

# user+
USER_PREFIX = (
    "/play/",
    "/library/",
    "/title/",
    "/wishlist/",
    "/api/wishlist",
    "/api/comments",
    "/titles/",  # media catalogs + soft videos
    "/downloads/",
    "/EP",  # legacy devil batches at root
    "/player/",
    "/drive-player/",
    "/today/",
)

# admin+
ADMIN_PREFIX = (
    "/status/",
    "/queue/",
    "/admin/",
    "/api/admin",
    "/api/enqueue",
    "/queue-status.json",
    "/today-recommend.json",
)

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".vtt": "text/vtt; charset=utf-8",
    ".srt": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".zip": "application/zip",
}


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    con = db()
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT NOT NULL UNIQUE,
          pass_hash TEXT NOT NULL,
          salt TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT 'user',
          created_at REAL NOT NULL,
          last_login REAL
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL,
          created_at REAL NOT NULL,
          expires_at REAL NOT NULL,
          FOREIGN KEY(user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS wishlist (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL,
          url TEXT NOT NULL,
          slug TEXT,
          title TEXT,
          status TEXT NOT NULL DEFAULT 'queued',
          note TEXT DEFAULT '',
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL,
          FOREIGN KEY(user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS comments (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          slug TEXT NOT NULL,
          user_id INTEGER NOT NULL,
          author TEXT NOT NULL,
          body TEXT NOT NULL,
          created_at REAL NOT NULL,
          FOREIGN KEY(user_id) REFERENCES users(id)
        );
        CREATE INDEX IF NOT EXISTS idx_comments_slug ON comments(slug, id DESC);
        """
    )
    # seed admin
    row = con.execute("SELECT id FROM users WHERE username=?", (ADMIN_USERNAME,)).fetchone()
    if not row:
        salt = secrets.token_hex(16)
        ph = hash_password(ADMIN_PASSWORD, salt)
        con.execute(
            "INSERT INTO users(username, pass_hash, salt, role, created_at) VALUES (?,?,?,?,?)",
            (ADMIN_USERNAME, ph, salt, "admin", time.time()),
        )
        con.commit()
    con.close()
    if not WISHLIST_JSON.exists():
        WISHLIST_JSON.write_text(json.dumps({"items": []}, indent=2), encoding="utf-8")


def hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000).hex()


def verify_password(password: str, salt: str, pass_hash: str) -> bool:
    return hmac.compare_digest(hash_password(password, salt), pass_hash)


def user_count(con: sqlite3.Connection) -> int:
    return int(con.execute("SELECT count(*) FROM users WHERE role!='admin'").fetchone()[0])


def get_session_user(token: str | None) -> dict | None:
    if not token:
        return None
    con = db()
    row = con.execute(
        """
        SELECT u.id, u.username, u.role, s.expires_at
        FROM sessions s JOIN users u ON u.id=s.user_id
        WHERE s.token=?
        """,
        (token,),
    ).fetchone()
    if not row:
        con.close()
        return None
    if row["expires_at"] < time.time():
        con.execute("DELETE FROM sessions WHERE token=?", (token,))
        con.commit()
        con.close()
        return None
    con.close()
    return {"id": row["id"], "username": row["username"], "role": row["role"]}


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    con = db()
    con.execute(
        "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
        (token, user_id, now, now + SESSION_DAYS * 86400),
    )
    con.execute("UPDATE users SET last_login=? WHERE id=?", (now, user_id))
    con.commit()
    con.close()
    return token


def parse_narto(url: str) -> dict:
    url = (url or "").strip()
    # https://narto-drama.com/detail/watch/{slug}/{ep}
    # https://narto-drama.com/detail/{slug}
    m = re.search(r"narto-drama\.com/detail/watch/([^/?#]+)", url, re.I)
    if m:
        return {"ok": True, "slug": m.group(1), "kind": "watch", "url": url}
    m = re.search(r"narto-drama\.com/detail/([^/?#]+)", url, re.I)
    if m:
        slug = m.group(1)
        if slug != "watch":
            return {"ok": True, "slug": slug, "kind": "detail", "url": url}
    # bare slug
    if re.fullmatch(r"[a-z0-9][a-z0-9\-]{1,80}", url):
        return {"ok": True, "slug": url, "kind": "slug", "url": f"https://narto-drama.com/detail/{url}"}
    return {"ok": False, "error": "not a narto url/slug"}


def required_role_for(path: str) -> str:
    if path in PUBLIC_EXACT or path.startswith(PUBLIC_PREFIX):
        return "guest"
    # board.json and board assets
    if path.startswith("/board"):
        return "guest"
    for p in ADMIN_PREFIX:
        if path == p or path.startswith(p):
            return "admin"
    for p in USER_PREFIX:
        if path == p or path.startswith(p):
            return "user"
    # default deny to user for unknown site paths (safer)
    if path.startswith("/api/"):
        return "user"
    return "user"


def role_ok(user_role: str, need: str) -> bool:
    return ROLE_LEVEL.get(user_role, 0) >= ROLE_LEVEL.get(need, 0)


LOGIN_HTML = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>输入密码 · Drama</title>
<style>
:root{color-scheme:dark;--bg:#0a0c11;--panel:#141925;--text:#eef2ff;--muted:#9aa6bf;--line:#2a3142;--accent:#3ddc84}
body{margin:0;font-family:system-ui,sans-serif;background:radial-gradient(900px 500px at 40% -10%,#1a2438,var(--bg));color:var(--text);min-height:100vh;display:flex;align-items:center;justify-content:center}
.card{width:min(420px,92vw);background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:22px}
h1{margin:0 0 8px;font-size:1.2rem} .muted{color:var(--muted);font-size:.9rem}
label{display:block;margin:12px 0 6px;color:var(--muted);font-size:.85rem}
input{width:100%;box-sizing:border-box;background:#10141d;border:1px solid var(--line);border-radius:10px;color:var(--text);padding:11px 12px}
button,.btn{margin-top:14px;width:100%;padding:11px;border-radius:10px;border:1px solid var(--accent);background:#12241b;color:var(--accent);font-weight:700;cursor:pointer}
a{color:var(--accent)} .err{color:#ff8e8e;margin-top:10px;min-height:1.2em}
.nav{display:flex;gap:10px;margin-bottom:10px;font-size:.9rem}
</style></head><body>
<div class="card">
  <div class="nav"><a href="/board/">榜单(访客可看)</a></div>
  <h1>输入密码进入详情</h1>
  <div class="muted">榜单无需密码。详情 / 播放 / Wishlist 需要共享密码。注册暂未开放。</div>
  <label>密码</label><input id="p" type="password" autocomplete="current-password" autofocus/>
  <label class="muted">管理员可选用户名（默认留空=普通访问）</label>
  <input id="u" autocomplete="username" placeholder="admin（可选）"/>
  <button id="go">解锁详情</button>
  <div class="err" id="err"></div>
</div>
<script>
const usp=new URLSearchParams(location.search);
const next=usp.get('next')||'/board/';
document.getElementById('go').onclick=async()=>{
  const username=document.getElementById('u').value.trim();
  const password=document.getElementById('p').value;
  const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username,password})});
  const j=await r.json();
  if(!j.ok){document.getElementById('err').textContent=j.error||'fail';return}
  location.href=next.startsWith('/')?next:'/board/';
};
document.getElementById('p').addEventListener('keydown',e=>{if(e.key==='Enter')document.getElementById('go').click();});
</script></body></html>
"""

REGISTER_HTML = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>注册 · Drama</title>
<style>
:root{color-scheme:dark;--bg:#0a0c11;--panel:#141925;--text:#eef2ff;--muted:#9aa6bf;--line:#2a3142;--accent:#3ddc84}
body{margin:0;font-family:system-ui,sans-serif;background:radial-gradient(900px 500px at 40% -10%,#1a2438,var(--bg));color:var(--text);min-height:100vh;display:flex;align-items:center;justify-content:center}
.card{width:min(420px,92vw);background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:22px}
h1{margin:0 0 8px;font-size:1.2rem} .muted{color:var(--muted);font-size:.9rem}
label{display:block;margin:12px 0 6px;color:var(--muted);font-size:.85rem}
input{width:100%;box-sizing:border-box;background:#10141d;border:1px solid var(--line);border-radius:10px;color:var(--text);padding:11px 12px}
button{margin-top:14px;width:100%;padding:11px;border-radius:10px;border:1px solid var(--accent);background:#12241b;color:var(--accent);font-weight:700;cursor:pointer}
a{color:var(--accent)} .err{color:#ff8e8e;margin-top:10px;min-height:1.2em}
</style></head><body>
<div class="card">
  <div><a href="/login">← 登录</a> · <a href="/board/">访客榜单</a></div>
  <h1>注册 User</h1>
  <div class="muted">简单注册：用户名 + 邀请密码。上限 50 人。无需邮箱验证。</div>
  <label>用户名</label><input id="u" autocomplete="username"/>
  <label>邀请密码</label><input id="p" type="password" autocomplete="new-password"/>
  <button id="go">注册并登录</button>
  <div class="err" id="err"></div>
</div>
<script>
document.getElementById('go').onclick=async()=>{
  const username=document.getElementById('u').value.trim();
  const password=document.getElementById('p').value;
  const r=await fetch('/api/register',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username,password})});
  const j=await r.json();
  if(!j.ok){document.getElementById('err').textContent=j.error||'fail';return}
  location.href='/play/?id=the-devil-s-little-prince-is-hiding-again';
};
</script></body></html>
"""

WISHLIST_HTML = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Wishlist</title>
<style>
:root{color-scheme:dark;--bg:#0a0c11;--panel:#141925;--text:#eef2ff;--muted:#9aa6bf;--line:#2a3142;--accent:#3ddc84}
body{margin:0;font-family:system-ui,sans-serif;background:radial-gradient(900px 500px at 40% -10%,#1a2438,var(--bg));color:var(--text)}
.wrap{max-width:900px;margin:0 auto;padding:16px}
a{color:var(--accent)} .panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px;margin:12px 0}
input,textarea{width:100%;box-sizing:border-box;background:#10141d;border:1px solid var(--line);border-radius:10px;color:var(--text);padding:11px 12px}
button{margin-top:10px;padding:10px 14px;border-radius:10px;border:1px solid var(--accent);background:#12241b;color:var(--accent);font-weight:700;cursor:pointer}
table{width:100%;border-collapse:collapse;font-size:.9rem} th,td{border-bottom:1px solid var(--line);padding:8px 6px;text-align:left;vertical-align:top}
.muted{color:var(--muted)} .err{color:#ff8e8e}
</style></head><body>
<div class="wrap">
  <div><a href="/board/">榜单</a> · <a href="/library/">剧库</a> · <a href="/admin/" id="adminLink" hidden>Admin</a> · <a href="#" id="logout">退出</a></div>
  <h1>Wishlist · Narto 自动下载</h1>
  <div class="muted" id="me">加载中…</div>
  <div class="panel">
    <div class="muted">粘贴 narto-drama.com 链接或 slug，入队后后台按 narto 链路下载。</div>
    <label class="muted">Narto URL / slug</label>
    <input id="url" placeholder="https://narto-drama.com/detail/watch/some-slug/1 或 some-slug"/>
    <label class="muted">备注（可选）</label>
    <input id="note" placeholder="想看 / 优先级说明"/>
    <button id="add">加入 Wishlist</button>
    <div class="err" id="err"></div>
  </div>
  <div class="panel"><div id="list">加载中…</div></div>
</div>
<script>
async function me(){const r=await fetch('/api/me');const j=await r.json();
  document.getElementById('me').textContent=`已登录 ${j.user?.username||'-'} · 角色 ${j.user?.role||'guest'}`;
  if(j.user?.role==='admin') document.getElementById('adminLink').hidden=false;
  if(!j.user||j.user.role==='guest'){location.href='/login?next=/wishlist/';}
}
async function load(){
  const r=await fetch('/api/wishlist'); const j=await r.json();
  if(!j.ok){document.getElementById('list').textContent=j.error||'fail';return}
  const items=j.items||[];
  if(!items.length){document.getElementById('list').textContent='暂无 wishlist';return}
  document.getElementById('list').innerHTML=`<table><thead><tr><th>时间</th><th>slug</th><th>状态</th><th>URL</th><th>备注</th></tr></thead><tbody>
  ${items.map(it=>`<tr><td class="muted">${new Date((it.created_at||0)*1000).toLocaleString()}</td>
  <td><code>${it.slug||''}</code></td><td>${it.status||''}</td>
  <td style="max-width:240px;word-break:break-all">${it.url||''}</td><td class="muted">${it.note||''}</td></tr>`).join('')}
  </tbody></table>`;
}
document.getElementById('add').onclick=async()=>{
  document.getElementById('err').textContent='';
  const r=await fetch('/api/wishlist',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({url:document.getElementById('url').value, note:document.getElementById('note').value})});
  const j=await r.json();
  if(!j.ok){document.getElementById('err').textContent=j.error||'fail';return}
  document.getElementById('url').value=''; document.getElementById('note').value=''; load();
};
document.getElementById('logout').onclick=async(e)=>{e.preventDefault();await fetch('/api/logout',{method:'POST'});location.href='/board/';};
me(); load();
// prefill from query
(()=>{const u=new URLSearchParams(location.search).get('prefill'); if(u){document.getElementById('url').value=u;}})();
</script></body></html>
"""

ADMIN_HTML = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Admin · Drama</title>
<style>
:root{color-scheme:dark;--bg:#0a0c11;--panel:#141925;--text:#eef2ff;--muted:#9aa6bf;--line:#2a3142;--accent:#3ddc84}
body{margin:0;font-family:system-ui,sans-serif;background:radial-gradient(900px 500px at 40% -10%,#1a2438,var(--bg));color:var(--text)}
.wrap{max-width:1000px;margin:0 auto;padding:16px}
a{color:var(--accent)} .panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px;margin:12px 0}
.btn{display:inline-block;padding:8px 12px;border-radius:10px;border:1px solid var(--line);color:var(--text);background:#10141d;margin:4px 6px 4px 0;text-decoration:none}
.btn.primary{border-color:var(--accent);background:#12241b;color:var(--accent)}
table{width:100%;border-collapse:collapse;font-size:.88rem} th,td{border-bottom:1px solid var(--line);padding:7px 5px;text-align:left}
.muted{color:var(--muted)} input{background:#10141d;border:1px solid var(--line);border-radius:8px;color:var(--text);padding:8px}
</style></head><body>
<div class="wrap">
  <div>
    <a class="btn" href="/board/">榜单</a>
    <a class="btn" href="/status/">状态机详情</a>
    <a class="btn" href="/queue/">字幕队列</a>
    <a class="btn" href="/wishlist/">Wishlist</a>
    <a class="btn" href="/library/">剧库</a>
    <a class="btn" href="#" id="logout">退出</a>
  </div>
  <h1>Admin 控制台</h1>
  <div class="muted" id="me">加载中…</div>
  <div class="panel">
    <div><b>资源 / 下载</b></div>
    <div class="muted">查看流水线状态、触发 soft 入队、查看 wishlist。</div>
    <p>
      <a class="btn primary" href="/status/?id=the-devil-s-little-prince-is-hiding-again">Devil Prince 状态</a>
      <a class="btn" href="/queue/">字幕队列</a>
      <a class="btn" href="/board/">榜单趋势</a>
    </p>
    <div>
      soft 入队 slug:
      <input id="slug" placeholder="some-slug" style="min-width:220px"/>
      <button class="btn primary" id="enq">Enqueue soft</button>
      <span id="enqMsg" class="muted"></span>
    </div>
  </div>
  <div class="panel">
    <div><b>用户</b> <span class="muted" id="ucount"></span></div>
    <div id="users">-</div>
  </div>
  <div class="panel">
    <div><b>Wishlist（全局）</b></div>
    <div id="wl">-</div>
  </div>
</div>
<script>
async function boot(){
  const me=await fetch('/api/me').then(r=>r.json());
  if(!me.user||me.user.role!=='admin'){location.href='/login?next=/admin/';return}
  document.getElementById('me').textContent=`admin: ${me.user.username}`;
  const st=await fetch('/api/admin/overview').then(r=>r.json());
  document.getElementById('ucount').textContent=`users=${st.user_count||0}/${st.max_users||50} · sessions=${st.sessions||0}`;
  document.getElementById('users').innerHTML=`<table><thead><tr><th>id</th><th>user</th><th>role</th><th>created</th><th>last_login</th></tr></thead><tbody>
    ${(st.users||[]).map(u=>`<tr><td>${u.id}</td><td>${u.username}</td><td>${u.role}</td><td class="muted">${u.created_at?new Date(u.created_at*1000).toLocaleString():''}</td><td class="muted">${u.last_login?new Date(u.last_login*1000).toLocaleString():''}</td></tr>`).join('')}
  </tbody></table>`;
  document.getElementById('wl').innerHTML=`<table><thead><tr><th>user</th><th>slug</th><th>status</th><th>url</th></tr></thead><tbody>
    ${(st.wishlist||[]).map(w=>`<tr><td>${w.username||w.user_id}</td><td><code>${w.slug||''}</code></td><td>${w.status}</td><td class="muted" style="word-break:break-all">${w.url||''}</td></tr>`).join('')||'<tr><td colspan=4 class="muted">empty</td></tr>'}
  </tbody></table>`;
}
document.getElementById('enq').onclick=async()=>{
  const slug=document.getElementById('slug').value.trim();
  const r=await fetch('/api/admin/enqueue',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({slug,priority:5})});
  const j=await r.json();
  document.getElementById('enqMsg').textContent=j.ok?('ok '+JSON.stringify(j.item||{})): (j.error||'fail');
};
document.getElementById('logout').onclick=async(e)=>{e.preventDefault();await fetch('/api/logout',{method:'POST'});location.href='/board/';};
boot();
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "DramaAuthGateway/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _token(self) -> str | None:
        c = SimpleCookie(self.headers.get("Cookie", ""))
        if "drama_session" in c:
            return c["drama_session"].value
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth.split(" ", 1)[1].strip()
        return None

    def _user(self) -> dict:
        u = get_session_user(self._token())
        return u or {"id": 0, "username": "guest", "role": "guest"}

    def _set_cookie(self, token: str | None, max_age: int = SESSION_DAYS * 86400):
        if token:
            self.send_header(
                "Set-Cookie",
                f"drama_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}",
            )
        else:
            self.send_header(
                "Set-Cookie",
                "drama_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
            )

    def _json(self, code: int, obj: dict, set_token: str | None = None, clear_cookie: bool = False):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if set_token is not None:
            self._set_cookie(set_token)
        if clear_cookie:
            self._set_cookie(None)
        self.end_headers()
        self.wfile.write(body)

    def _html(self, code: int, html: str):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, loc: str, code: int = 302):
        self.send_response(code)
        self.send_header("Location", loc)
        self.end_headers()

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def _deny(self, need: str):
        accept = self.headers.get("Accept", "")
        if "text/html" in accept or not self.path.startswith("/api/"):
            nxt = self.path if self.path.startswith("/") else "/board/"
            self._redirect(f"/login?next={nxt}&need={need}")
            return
        self._json(401, {"ok": False, "error": f"login required ({need})", "need": need})

    def _check(self, path: str) -> tuple[bool, str, dict]:
        need = required_role_for(path)
        user = self._user()
        if role_ok(user["role"], need):
            return True, need, user
        return False, need, user

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin", "*"))
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        if path == "/api/login":
            data = self._read_json()
            username = (data.get("username") or "").strip()
            password = data.get("password") or ""
            if not password:
                self._json(400, {"ok": False, "error": "请输入密码"})
                return
            # Admin explicit login
            if username and username.lower() == ADMIN_USERNAME.lower():
                con = db()
                row = con.execute("SELECT * FROM users WHERE username=?", (ADMIN_USERNAME,)).fetchone()
                con.close()
                if not row or not verify_password(password, row["salt"], row["pass_hash"]):
                    # also accept plain ADMIN_PASSWORD if admin row hash outdated
                    if password != ADMIN_PASSWORD:
                        self._json(401, {"ok": False, "error": "管理员密码错误"})
                        return
                    # ensure admin row exists/updated
                    con = db()
                    salt = secrets.token_hex(16)
                    ph = hash_password(password, salt)
                    if row:
                        con.execute("UPDATE users SET pass_hash=?, salt=? WHERE id=?", (ph, salt, row["id"]))
                        uid = row["id"]
                    else:
                        con.execute(
                            "INSERT INTO users(username, pass_hash, salt, role, created_at) VALUES (?,?,?,?,?)",
                            (ADMIN_USERNAME, ph, salt, "admin", time.time()),
                        )
                        uid = con.execute("SELECT id FROM users WHERE username=?", (ADMIN_USERNAME,)).fetchone()["id"]
                    con.commit(); con.close()
                    token = create_session(uid)
                    self._json(200, {"ok": True, "role": "admin", "username": ADMIN_USERNAME}, set_token=token)
                    return
                token = create_session(row["id"])
                self._json(200, {"ok": True, "role": "admin", "username": ADMIN_USERNAME}, set_token=token)
                return
            # Shared password unlocks detail pages as "user" (no registration)
            if password != INVITE_PASSWORD:
                self._json(401, {"ok": False, "error": "密码错误"})
                return
            con = db()
            row = con.execute("SELECT * FROM users WHERE username=?", ("member",)).fetchone()
            if not row:
                salt = secrets.token_hex(16)
                con.execute(
                    "INSERT INTO users(username, pass_hash, salt, role, created_at) VALUES (?,?,?,?,?)",
                    ("member", hash_password(password, salt), salt, "user", time.time()),
                )
                con.commit()
                row = con.execute("SELECT * FROM users WHERE username=?", ("member",)).fetchone()
            else:
                # keep member password in sync with invite password
                salt = secrets.token_hex(16)
                con.execute(
                    "UPDATE users SET pass_hash=?, salt=?, role='user' WHERE id=?",
                    (hash_password(password, salt), salt, row["id"]),
                )
                con.commit()
                row = con.execute("SELECT * FROM users WHERE username=?", ("member",)).fetchone()
            con.close()
            token = create_session(row["id"])
            self._json(200, {"ok": True, "role": "user", "username": "member"}, set_token=token)
            return
        if path == "/api/register":
            self._json(403, {"ok": False, "error": "注册暂未开放，请使用共享密码进入详情"})
            return
        if path == "/api/logout":
            token = self._token()
            if token:
                con = db()
                con.execute("DELETE FROM sessions WHERE token=?", (token,))
                con.commit()
                con.close()
            self._json(200, {"ok": True}, clear_cookie=True)
            return
        if path == "/api/wishlist":
            ok, need, user = self._check(path)
            if not ok:
                self._deny(need)
                return
            data = self._read_json()
            parsed = parse_narto(data.get("url") or "")
            if not parsed.get("ok"):
                self._json(400, {"ok": False, "error": parsed.get("error") or "invalid url"})
                return
            now = time.time()
            con = db()
            con.execute(
                """INSERT INTO wishlist(user_id,url,slug,title,status,note,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    user["id"],
                    parsed["url"],
                    parsed["slug"],
                    parsed["slug"].replace("-", " ").title(),
                    "queued",
                    (data.get("note") or "")[:200],
                    now,
                    now,
                ),
            )
            con.commit()
            wid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            con.close()
            # best-effort enqueue download in background
            self._spawn_wishlist_download(parsed["slug"], wid)
            self._json(200, {"ok": True, "id": wid, "slug": parsed["slug"], "status": "queued"})
            return
        if path == "/api/comments":
            ok, need, user = self._check(path)
            if not ok:
                self._deny(need)
                return
            data = self._read_json()
            slug = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]", "", (data.get("slug") or "").strip())[:120]
            body = (data.get("body") or "").strip()
            author = (data.get("author") or user.get("username") or "member").strip()[:40]
            author = re.sub(r"[\r\n\t]+", " ", author) or user.get("username") or "member"
            if not slug:
                self._json(400, {"ok": False, "error": "missing slug"})
                return
            if len(body) < 1 or len(body) > 2000:
                self._json(400, {"ok": False, "error": "评论 1-2000 字"})
                return
            body = body.replace("\x00", "")
            now = time.time()
            con = db()
            con.execute(
                "INSERT INTO comments(slug,user_id,author,body,created_at) VALUES (?,?,?,?,?)",
                (slug, user["id"], author, body, now),
            )
            con.commit()
            cid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            con.close()
            self._json(
                200,
                {
                    "ok": True,
                    "item": {
                        "id": cid,
                        "slug": slug,
                        "author": author,
                        "body": body,
                        "created_at": now,
                    },
                },
            )
            return
        if path == "/api/admin/enqueue":
            ok, need, user = self._check(path)
            if not ok:
                self._deny(need)
                return
            data = self._read_json()
            slug = (data.get("slug") or "").strip()
            if not slug:
                self._json(400, {"ok": False, "error": "missing slug"})
                return
            priority = int(data.get("priority") or 5)
            try:
                out = subprocess.check_output(
                    [PY, str(SOFT_QUEUE_PY), "enqueue", "--slug", slug, "--priority", str(priority), "--source", "admin", "--note", f"admin:{user['username']}"],
                    text=True,
                    timeout=30,
                )
                self._json(200, {"ok": True, "item": json.loads(out)})
            except Exception as e:
                self._json(500, {"ok": False, "error": str(e)})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def _spawn_wishlist_download(self, slug: str, wid: int) -> None:
        log = ROOT / "logs" / f"wishlist-{wid}-{slug}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["DISPLAY"] = env.get("DISPLAY", ":103")
        env["DRAMA_STATE_DIR"] = "/opt/opshub/state/drama"
        cmd = (
            f"{PY} {NARTO_DL} --slug {slug} >> {log} 2>&1; "
            f"ec=$?; {PY} - <<'PY'\n"
            f"import sqlite3,time\n"
            f"con=sqlite3.connect('{DB}')\n"
            f"con.execute('UPDATE wishlist SET status=?, updated_at=? WHERE id=?', ('done' if $ec==0 else 'failed', time.time(), {wid}))\n"
            f"con.commit()\n"
            f"PY\n"
        )
        # simpler status update without shell var issues
        script = f"""#!/bin/bash
set -e
{PY} {NARTO_DL} --slug {slug} >> {log} 2>&1
ec=$?
{PY} -c "import sqlite3,time; con=sqlite3.connect(r'{DB}'); con.execute('UPDATE wishlist SET status=?, updated_at=? WHERE id=?', ('done' if $ec==0 else 'failed', time.time(), {wid})); con.commit()"
exit $ec
"""
        # fix: use python wrapper instead
        wrapper = ROOT / "logs" / f"run-wishlist-{wid}.py"
        wrapper.write_text(
            f"""#!/usr/bin/env python3
import sqlite3, subprocess, time, sys
from pathlib import Path
log=Path({str(log)!r})
slug={slug!r}
wid={wid}
cmd=[{PY!r}, {str(NARTO_DL)!r}, '--slug', slug]
with log.open('a') as f:
    f.write(f'START {{slug}}\\n'); f.flush()
    p=subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT)
    status='done' if p.returncode==0 else 'failed'
    f.write(f'END rc={{p.returncode}} status={{status}}\\n')
con=sqlite3.connect({str(DB)!r})
con.execute('UPDATE wishlist SET status=?, updated_at=? WHERE id=?', (status, time.time(), wid))
con.commit()
sys.exit(p.returncode)
""",
            encoding="utf-8",
        )
        subprocess.Popen([PY, str(wrapper)], env=env, start_new_session=True)

    def do_GET(self):
        u = urlparse(self.path)
        path = unquote(u.path)
        qs = parse_qs(u.query)

        # auth pages
        if path == "/login":
            self._html(200, LOGIN_HTML)
            return
        if path == "/register":
            self._redirect("/login")
            return
        if path in ("/wishlist", "/wishlist/"):
            ok, need, user = self._check("/wishlist/")
            if not ok:
                self._deny(need)
                return
            self._html(200, WISHLIST_HTML)
            return
        if path in ("/admin", "/admin/"):
            ok, need, user = self._check("/admin/")
            if not ok:
                self._deny(need)
                return
            self._html(200, ADMIN_HTML)
            return

        # APIs
        if path == "/api/health":
            self._json(200, {"ok": True, "service": "drama-auth-gateway", "site": str(SITE)})
            return
        if path == "/api/me":
            user = self._user()
            self._json(200, {"ok": True, "user": user if user["role"] != "guest" else None, "role": user["role"], "max_users": MAX_USERS})
            return
        if path == "/api/wishlist":
            ok, need, user = self._check(path)
            if not ok:
                self._deny(need)
                return
            con = db()
            if user["role"] == "admin":
                rows = con.execute(
                    """SELECT w.*, u.username FROM wishlist w LEFT JOIN users u ON u.id=w.user_id
                       ORDER BY w.id DESC LIMIT 200"""
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM wishlist WHERE user_id=? ORDER BY id DESC LIMIT 100",
                    (user["id"],),
                ).fetchall()
            con.close()
            items = [dict(r) for r in rows]
            self._json(200, {"ok": True, "items": items})
            return
        if path == "/api/comments":
            ok, need, user = self._check(path)
            if not ok:
                self._deny(need)
                return
            qs = parse_qs(urlparse(self.path).query)
            slug = (qs.get("slug") or [""])[0].strip()
            if not slug:
                self._json(400, {"ok": False, "error": "missing slug"})
                return
            try:
                limit = min(200, max(1, int((qs.get("limit") or ["100"])[0] or 100)))
            except Exception:
                limit = 100
            con = db()
            rows = con.execute(
                """SELECT id, slug, user_id, author, body, created_at
                   FROM comments WHERE slug=? ORDER BY id DESC LIMIT ?""",
                (slug, limit),
            ).fetchall()
            con.close()
            items = [dict(r) for r in rows]
            items.reverse()
            self._json(200, {"ok": True, "slug": slug, "items": items, "count": len(items)})
            return
        if path == "/api/admin/overview":
            ok, need, user = self._check(path)
            if not ok:
                self._deny(need)
                return
            con = db()
            users = [dict(r) for r in con.execute(
                "SELECT id,username,role,created_at,last_login FROM users ORDER BY id"
            ).fetchall()]
            sessions = con.execute("SELECT count(*) FROM sessions WHERE expires_at>?", (time.time(),)).fetchone()[0]
            wl = [dict(r) for r in con.execute(
                """SELECT w.*, u.username FROM wishlist w LEFT JOIN users u ON u.id=w.user_id
                   ORDER BY w.id DESC LIMIT 100"""
            ).fetchall()]
            uc = user_count(con)
            con.close()
            self._json(200, {"ok": True, "users": users, "user_count": uc, "max_users": MAX_USERS, "sessions": sessions, "wishlist": wl})
            return

        # root -> board for guests, library for users
        if path == "/":
            user = self._user()
            if user["role"] == "guest":
                self._redirect("/board/")
            else:
                self._redirect("/board/")
            return

        # static/site with ACL
        ok, need, user = self._check(path)
        if not ok:
            self._deny(need)
            return

        # map path to file under SITE (symlinks may resolve into soft-batches media root)
        rel = path.lstrip("/")
        if not rel:
            rel = "index.html"
        # Keep the SITE-relative path for ACL; resolve only for open().
        link_path = (SITE / rel)
        if link_path.is_dir() or (not link_path.exists() and (SITE / rel / "index.html").exists()):
            link_path = SITE / rel / "index.html"
        if not link_path.exists():
            self.send_error(404, "not found")
            return
        candidate = link_path.resolve()
        site_root = SITE.resolve()
        allowed = False
        for root in (site_root, SOFT_MEDIA_ROOT):
            try:
                candidate.relative_to(root)
                allowed = True
                break
            except Exception:
                continue
        if not allowed:
            self.send_error(403, "forbidden")
            return
        # Extra guard: outside SITE only allow media/subtitle/catalog assets via titles/ soft links
        if site_root not in candidate.parents and candidate != site_root:
            if candidate.suffix.lower() not in {
                ".mp4", ".vtt", ".srt", ".json", ".zip", ".txt", ".ass", ".m4a", ".webm"
            }:
                self.send_error(403, "forbidden")
                return
            # must be under .../soft-batches/ or a titles catalog tree
            parts = set(candidate.parts)
            if "soft-batches" not in parts and "titles" not in parts:
                self.send_error(403, "forbidden")
                return
        if not candidate.exists() or not candidate.is_file():
            self.send_error(404, "not found")
            return

        # range support for mp4 (and large media)
        ctype = MIME.get(candidate.suffix.lower(), "application/octet-stream")
        size = candidate.stat().st_size
        range_h = self.headers.get("Range")
        if range_h and candidate.suffix.lower() in {".mp4", ".webm", ".m4a", ".zip"}:
            m = re.match(r"bytes=(\d*)-(\d*)", range_h)
            if m:
                start = int(m.group(1) or 0)
                end = int(m.group(2) or (size - 1))
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                with candidate.open("rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(1024 * 256, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return

        # Avoid loading multi-hundred-MB mp4 fully into memory on non-range GET
        if candidate.suffix.lower() in {".mp4", ".webm", ".zip"} and size > 8 * 1024 * 1024:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            with candidate.open("rb") as f:
                while True:
                    chunk = f.read(1024 * 256)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        data = candidate.read_bytes()
        # inject tiny role badge into html pages (optional skip for now)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        if candidate.suffix.lower() in {".html", ".json"}:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        """Browsers/player use HEAD to probe media; mirror GET ACL + headers without body."""
        u = urlparse(self.path)
        path = unquote(u.path)
        if path in PUBLIC_EXACT or path.startswith(PUBLIC_PREFIX):
            # fall through to static mapping
            pass
        else:
            ok, need, user = self._check(path)
            if not ok:
                self._deny(need)
                return
        rel = path.lstrip("/") or "index.html"
        link_path = SITE / rel
        if link_path.is_dir() or (not link_path.exists() and (SITE / rel / "index.html").exists()):
            link_path = SITE / rel / "index.html"
        if not link_path.exists():
            self.send_error(404, "not found")
            return
        candidate = link_path.resolve()
        site_root = SITE.resolve()
        allowed = False
        for root in (site_root, SOFT_MEDIA_ROOT):
            try:
                candidate.relative_to(root)
                allowed = True
                break
            except Exception:
                continue
        if not allowed or not candidate.is_file():
            self.send_error(403 if allowed is False else 404, "forbidden" if not allowed else "not found")
            return
        ctype = MIME.get(candidate.suffix.lower(), "application/octet-stream")
        size = candidate.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        if candidate.suffix.lower() in {".html", ".json"}:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()


def main():
    init_db()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"drama-auth-gateway on {HOST}:{PORT} site={SITE}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
