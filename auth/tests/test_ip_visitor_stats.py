"""Focused tests for issue #3: IP-based (salted HMAC) visitor dedup.

Covers: trusted-proxy CF-Connecting-IP handling, spoof prevention on direct
peers, IPv4/IPv6 normalization + safe fallback, same-IP dedup across
cookies/browsers, 5-minute online expiry, admin capacity exemption, atomic
50-slot cap, no-plaintext-storage, and legacy-vs-versioned table isolation.

Every test redirects the stats DB/salt to a tmp dir (autouse fixture) so
nothing here ever touches the real production paths under
/opt/opshub/state/drama/soft-site-auth.
"""
from __future__ import annotations

import email.message
import importlib
import io
import re
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app  # noqa: E402


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def isolated_stats(tmp_path, monkeypatch):
    """Point every stats path at a throwaway tmp dir and reset the salt cache
    so no test ever reads/writes the real production data directory."""
    monkeypatch.setattr(app, "DATA", tmp_path)
    monkeypatch.setattr(app, "STATS_DB", tmp_path / "stats.db")
    monkeypatch.setattr(app, "STATS_SALT_FILE", tmp_path / "stats-salt")
    monkeypatch.setattr(app, "_STATS_SALT", None)
    monkeypatch.setattr(app, "VISITOR_CAP", 50)
    monkeypatch.setattr(app.Handler, "log_message", lambda *a, **k: None)
    yield


def _make_handler(peer: str, path: str, cf_ip: str | None = None, cookie: str | None = None):
    h = app.Handler.__new__(app.Handler)
    h.client_address = (peer, 55555)
    h.path = path
    h.command = "GET"
    h.request_version = "HTTP/1.1"
    h.protocol_version = "HTTP/1.0"
    h.requestline = f"GET {path} HTTP/1.1"
    h.headers = email.message.Message()
    if cf_ip is not None:
        h.headers["CF-Connecting-IP"] = cf_ip
    if cookie is not None:
        h.headers["Cookie"] = cookie
    h.rfile = io.BytesIO(b"")
    h.wfile = io.BytesIO()
    h.close_connection = True
    return h


def _get(peer: str, path: str, cf_ip: str | None = None, cookie: str | None = None):
    h = _make_handler(peer, path, cf_ip=cf_ip, cookie=cookie)
    h.do_GET()
    raw = h.wfile.getvalue()
    status_line, _, rest = raw.partition(b"\r\n")
    status = int(status_line.split()[1])
    header_blob, _, body = rest.partition(b"\r\n\r\n")
    headers = {}
    for line in header_blob.split(b"\r\n"):
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.decode().strip().lower()] = v.decode().strip()
    return status, headers, body


def _visit(peer: str, cf_ip: str | None = None, cookie: str | None = None):
    return _get(peer, "/api/visit", cf_ip=cf_ip, cookie=cookie)


def _stats():
    status, _, body = _get("127.0.0.1", "/api/stats")
    assert status == 200
    import json
    return json.loads(body)


# --------------------------------------------------------------------------
# normalize_ip / effective_client_ip (pure-function unit tests)
# --------------------------------------------------------------------------

def test_normalize_ip_ipv4():
    assert app.normalize_ip("203.0.113.5") == "203.0.113.5"


def test_normalize_ip_ipv6_compresses():
    assert app.normalize_ip("2001:0db8:0000:0000:0000:0000:0000:0001") == "2001:db8::1"


def test_normalize_ip_strips_zone_id():
    assert app.normalize_ip("fe80::1%eth0") == "fe80::1"


def test_normalize_ip_invalid_returns_none():
    assert app.normalize_ip("not-an-ip") is None
    assert app.normalize_ip("") is None
    assert app.normalize_ip(None) is None


def test_trusted_proxy_cf_header_used_from_loopback_ipv4():
    assert app.effective_client_ip("127.0.0.1", "203.0.113.9") == "203.0.113.9"


def test_trusted_proxy_cf_header_used_from_loopback_ipv6():
    assert app.effective_client_ip("::1", "203.0.113.9") == "203.0.113.9"


def test_spoofed_header_ignored_on_direct_peer():
    # A direct (non-loopback) peer is never the trusted cloudflared process;
    # any CF-Connecting-IP it presents must be ignored to prevent spoofing.
    assert app.effective_client_ip("203.0.113.9", "9.9.9.9") == "203.0.113.9"


def test_invalid_forwarded_value_falls_back_to_peer():
    assert app.effective_client_ip("127.0.0.1", "not-an-ip") == "127.0.0.1"
    assert app.effective_client_ip("127.0.0.1", "") == "127.0.0.1"
    assert app.effective_client_ip("127.0.0.1", None) == "127.0.0.1"


def test_ipv4_mapped_ipv6_normalizes_deterministically():
    a = app.effective_client_ip("127.0.0.1", "::ffff:192.0.2.1")
    b = app.effective_client_ip("127.0.0.1", "::ffff:192.0.2.1")
    assert a == b
    assert app.normalize_ip("::ffff:192.0.2.1") is not None


# --------------------------------------------------------------------------
# end-to-end /api/visit + /api/stats: dedup semantics
# --------------------------------------------------------------------------

def test_same_trusted_ip_different_cookies_counts_once():
    status1, hdrs1, _ = _visit("127.0.0.1", cf_ip="203.0.113.5", cookie="drama_vid=browser-a")
    status2, hdrs2, _ = _visit("127.0.0.1", cf_ip="203.0.113.5", cookie="drama_vid=browser-b")
    status3, hdrs3, _ = _visit("127.0.0.1", cf_ip="203.0.113.5", cookie=None)
    assert status1 == status2 == status3 == 200
    # identity is IP-only now: no visitor cookie is ever set.
    for hdrs in (hdrs1, hdrs2, hdrs3):
        assert "set-cookie" not in hdrs

    stats = _stats()
    assert stats["ok"] is True
    assert stats["total"] == 1
    assert stats["today"] == 1


def test_different_trusted_ips_count_separately():
    _visit("127.0.0.1", cf_ip="203.0.113.5")
    _visit("127.0.0.1", cf_ip="203.0.113.6")
    _visit("127.0.0.1", cf_ip="203.0.113.7")
    stats = _stats()
    assert stats["total"] == 3
    assert stats["today"] == 3


def test_spoofed_header_on_direct_peer_does_not_create_new_visitor():
    _visit("203.0.113.9", cf_ip="1.1.1.1")   # spoof attempt #1, ignored -> identity = peer
    _visit("203.0.113.9", cf_ip="2.2.2.2")   # spoof attempt #2, ignored -> same peer identity
    stats = _stats()
    assert stats["total"] == 1


def test_stats_reports_ip_version_and_online_floor():
    _visit("127.0.0.1", cf_ip="203.0.113.5")
    stats = _stats()
    assert stats["version"] == "ip-v1"
    assert stats["online"] >= 1
    assert stats["limit"] == app.VISITOR_CAP


# --------------------------------------------------------------------------
# 5-minute online expiry (table-level, deterministic clock)
# --------------------------------------------------------------------------

def test_online_slot_expires_after_five_minutes(monkeypatch):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(app.time, "time", lambda: clock["t"])

    ih_a = app.shash("ip:203.0.113.5")
    assert app.try_admit_slot(ih_a, False) is True

    con = app.stats_db()
    active = con.execute(
        "SELECT COUNT(*) FROM online_ip_v1 WHERE last>?", (clock["t"] - app.ONLINE_WINDOW,)
    ).fetchone()[0]
    con.close()
    assert active == 1

    clock["t"] += app.ONLINE_WINDOW + 1  # advance past the 5-minute window

    con = app.stats_db()
    active = con.execute(
        "SELECT COUNT(*) FROM online_ip_v1 WHERE last>?", (clock["t"] - app.ONLINE_WINDOW,)
    ).fetchone()[0]
    con.close()
    assert active == 0  # expired: no longer counted as "online"

    # and a fresh identity can now take the (now-vacated) slot
    ih_b = app.shash("ip:203.0.113.6")
    assert app.try_admit_slot(ih_b, False) is True


# --------------------------------------------------------------------------
# admin capacity exemption + atomic 50-slot cap
# --------------------------------------------------------------------------

def test_admin_exempt_from_capacity(monkeypatch):
    monkeypatch.setattr(app, "VISITOR_CAP", 1)
    assert app.try_admit_slot(app.shash("ip:203.0.113.1"), False) is True  # fills the only slot
    assert app.try_admit_slot(app.shash("ip:203.0.113.2"), False) is False  # at capacity
    assert app.try_admit_slot(app.shash("ip:203.0.113.3"), True) is True  # admin: exempt


def test_admit_gate_admin_bypasses_capacity_at_request_layer(monkeypatch):
    monkeypatch.setattr(app, "VISITOR_CAP", 1)
    app.try_admit_slot(app.shash("ip:203.0.113.1"), False)  # fill the slot

    h = _make_handler("203.0.113.2", "/library/")
    monkeypatch.setattr(app.Handler, "_user", lambda self: {"id": 1, "username": "admin", "role": "admin"})
    assert h._admit_gate("/library/") is True


def test_admit_gate_blocks_new_user_at_capacity(monkeypatch):
    monkeypatch.setattr(app, "VISITOR_CAP", 1)
    app.try_admit_slot(app.shash("ip:203.0.113.1"), False)  # fill the slot

    h = _make_handler("203.0.113.2", "/library/")
    monkeypatch.setattr(app.Handler, "_user", lambda self: {"id": 2, "username": "member", "role": "user"})
    assert h._admit_gate("/library/") is False


def test_fifty_slot_cap_is_atomic_under_concurrency(monkeypatch):
    monkeypatch.setattr(app, "VISITOR_CAP", 5)
    n = 25
    results = [None] * n
    barrier = threading.Barrier(n)

    def worker(i):
        barrier.wait()
        results[i] = app.try_admit_slot(app.shash(f"ip:198.51.100.{i}"), False)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    admitted = sum(1 for r in results if r)
    assert admitted == 5  # exactly the cap, never more (and never fewer given n > cap)


# --------------------------------------------------------------------------
# no plaintext IP/UA storage
# --------------------------------------------------------------------------

def test_no_plaintext_ip_or_user_agent_in_sqlite():
    plaintext_ip = "198.51.100.77"
    _get("127.0.0.1", "/api/visit", cf_ip=plaintext_ip)
    _get("127.0.0.1", "/api/heartbeat", cf_ip=plaintext_ip)

    db_path = app.STATS_DB
    raw = db_path.read_bytes()
    assert plaintext_ip.encode() not in raw
    assert b"Mozilla" not in raw  # sentinel: no UA string ever lands in the file

    con = app.stats_db()
    for table in ("visitors_ip_v1", "daily_ip_v1", "online_ip_v1"):
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
        assert not any("ip" == c or "ua" in c.lower() or "agent" in c.lower() for c in cols)
        rows = con.execute(f"SELECT * FROM {table}").fetchall()
        assert rows, f"expected at least one row in {table}"
        for row in rows:
            for val in row:
                assert plaintext_ip not in str(val)

    ih = con.execute("SELECT ih FROM visitors_ip_v1 LIMIT 1").fetchone()[0]
    con.close()
    assert re.fullmatch(r"[0-9a-f]{64}", ih)  # sha256 hex digest, not the raw IP
    assert ih != plaintext_ip


# --------------------------------------------------------------------------
# migration: legacy cookie tables untouched, new API reports only IP tables
# --------------------------------------------------------------------------

def test_legacy_cookie_tables_untouched_and_not_mixed_into_new_stats():
    # Simulate pre-existing (pre-issue#3) cookie-dedup history.
    con = app.stats_db()
    legacy_vh = app.shash("legacy-cookie-token")
    con.execute("INSERT INTO visitors(vh,first_day,last) VALUES(?,?,?)", (legacy_vh, "2025-01-01", 1.0))
    con.execute("INSERT INTO daily(day,vh) VALUES(?,?)", ("2025-01-01", legacy_vh))
    con.execute("INSERT INTO online(sh,last) VALUES(?,?)", (app.shash("s:legacy"), 1.0))
    con.commit()
    con.close()

    def legacy_snapshot():
        con = app.stats_db()
        snap = {
            "visitors": sorted(con.execute("SELECT * FROM visitors").fetchall()),
            "daily": sorted(con.execute("SELECT * FROM daily").fetchall()),
            "online": sorted(con.execute("SELECT * FROM online").fetchall()),
        }
        con.close()
        return snap

    before = legacy_snapshot()

    # New traffic only ever touches the versioned IP tables.
    _visit("127.0.0.1", cf_ip="203.0.113.5")
    _visit("127.0.0.1", cf_ip="203.0.113.6")
    _get("127.0.0.1", "/api/heartbeat", cf_ip="203.0.113.5")

    after = legacy_snapshot()
    assert before == after  # legacy rows byte-for-byte untouched

    stats = _stats()
    # New API surface reports only the IP-versioned counts (2), never the
    # pre-existing legacy row that would otherwise inflate/mix the totals.
    assert stats["total"] == 2
    assert stats["today"] == 2
    assert stats["version"] == "ip-v1"


# --------------------------------------------------------------------------
# fail-safe: stats errors never raise / never block the endpoint
# --------------------------------------------------------------------------

def test_stats_endpoint_fails_safe_on_db_error(monkeypatch):
    def boom():
        raise RuntimeError("simulated stats-db outage")
    monkeypatch.setattr(app, "stats_db", boom)
    status, _, body = _get("127.0.0.1", "/api/stats")
    assert status == 200
    import json
    assert json.loads(body) == {"ok": False}


def test_visit_endpoint_fails_safe_on_db_error(monkeypatch):
    def boom():
        raise RuntimeError("simulated stats-db outage")
    monkeypatch.setattr(app, "stats_db", boom)
    status, _, body = _get("127.0.0.1", "/api/visit", cf_ip="203.0.113.5")
    assert status == 200  # never a 5xx that could look like a site outage


# --------------------------------------------------------------------------
# preserved default: 50-slot cap out of the box
# --------------------------------------------------------------------------

def test_default_visitor_cap_is_fifty(monkeypatch):
    monkeypatch.delenv("DRAMA_VISITOR_CAP", raising=False)
    reloaded = importlib.reload(app)
    try:
        assert reloaded.VISITOR_CAP == 50
    finally:
        importlib.reload(app)  # restore a clean module for any later tests
