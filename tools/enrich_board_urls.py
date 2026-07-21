#!/usr/bin/env python3
"""Enrich board.json items/details with narto/platform URLs + ranking metadata."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

DB = Path("/opt/opshub/state/drama/drama-library.db")
BOARD = Path(
    "/opt/opshub/state/drama/subtitles/the-devil-s-little-prince-is-hiding-again/delivery-soft/board/board.json"
)

PLATFORM_HOME = {
    "narto": "https://narto-drama.com/",
    "netshort": "https://www.netshort.com/",
    "dramabox": "https://www.dramabox.com/",
    "shortmax": "https://www.shortmax.tv/",
    "dramashorts": "https://www.dramashorts.com/",
    "tk": "https://www.tiktok.com/",
    "reelshort": "https://www.reelshort.com/",
}


def extract_meta(raw: dict, slug: str, platform: str) -> dict:
    raw = raw or {}
    store = raw.get("应用商店链接") or raw.get("store_links") or ""
    if isinstance(store, str):
        store_urls = [u.strip() for u in re.split(r"\s*\|\s*", store) if u.strip().startswith("http")]
    elif isinstance(store, list):
        store_urls = [str(u).strip() for u in store if str(u).startswith("http")]
    else:
        store_urls = []
    apps_raw = raw.get("全部APP") or raw.get("投放APP") or raw.get("apps") or ""
    if isinstance(apps_raw, str):
        apps = [a.strip() for a in re.split(r"\s*\|\s*", apps_raw) if a.strip()]
    elif isinstance(apps_raw, list):
        apps = [str(a).strip() for a in apps_raw if str(a).strip()]
    else:
        apps = []
    primary_app = (raw.get("主投APP") or raw.get("投放APP") or (apps[0] if apps else "") or "")
    if isinstance(primary_app, str) and "|" in primary_app:
        primary_app = primary_app.split("|", 1)[0].strip()
    primary_os = str(raw.get("主投平台") or raw.get("主投国家") or "").strip()
    drama_id = str(raw.get("剧ID") or raw.get("drama_id") or "").strip()
    cover = raw.get("封面") or raw.get("cover") or ""
    days_online = raw.get("上线天数") or raw.get("投放天数") or raw.get("days_online") or ""
    tags = raw.get("标签") or raw.get("tags") or ""
    if isinstance(tags, str):
        tags = [x for x in re.split(r"[,，/|]", tags) if x.strip()]
    heat = raw.get("热度") or raw.get("曝光量") or ""
    narto_url = f"https://narto-drama.com/detail/watch/{slug}/1" if slug else ""
    platform_home = PLATFORM_HOME.get((platform or "").lower(), "")
    return {
        "cover": cover,
        "drama_id": drama_id,
        "primary_app": primary_app,
        "primary_os": primary_os,
        "apps": apps[:8],
        "store_urls": store_urls[:8],
        "narto_url": narto_url,
        "platform_home": platform_home,
        "days_online": days_online,
        "heat": heat,
        "tags": tags,
        "urls": {
            "narto": narto_url,
            "platform_home": platform_home,
            "stores": store_urls[:8],
        },
        "detail_url": f"../title/?id={slug}",
        "play_url": f"../play/?id={slug}",
    }


def latest_meta_by_slug(con: sqlite3.Connection) -> dict[str, dict]:
    out = {}
    rows = con.execute(
        """
        SELECT canonical_slug, platform, ranking_date, raw_json, title
        FROM ranking_rows
        WHERE coalesce(canonical_slug,'') != ''
        ORDER BY ranking_date DESC, id DESC
        """
    )
    for r in rows:
        slug = r[0]
        if slug in out:
            continue
        try:
            raw = json.loads(r[2] and r[3] or "{}")
        except Exception:
            raw = {}
        # fix order: platform, ranking_date, raw_json, title
        platform, ranking_date, raw_json, title = r[1], r[2], r[3], r[4]
        try:
            raw = json.loads(raw_json or "{}")
        except Exception:
            raw = {}
        meta = extract_meta(raw, slug, platform or "")
        meta["title"] = title
        meta["platform"] = platform or ""
        meta["ranking_date"] = ranking_date
        out[slug] = meta
    return out


def apply_meta(item: dict, meta: dict | None, soft_ready: bool = False) -> dict:
    item = dict(item)
    slug = item.get("slug") or ""
    m = meta or extract_meta({}, slug, item.get("platform") or "")
    for k in (
        "cover",
        "drama_id",
        "primary_app",
        "primary_os",
        "apps",
        "store_urls",
        "narto_url",
        "platform_home",
        "days_online",
        "heat",
        "urls",
        "detail_url",
        "play_url",
    ):
        if k not in item or not item.get(k):
            item[k] = m.get(k)
    if not item.get("tags") and m.get("tags"):
        item["tags"] = m["tags"]
    item["detail_url"] = f"../title/?id={slug}"
    item["play_url"] = f"../play/?id={slug}" if (soft_ready or item.get("soft_ready")) else item.get("play_url") or ""
    item["narto_url"] = item.get("narto_url") or f"https://narto-drama.com/detail/watch/{slug}/1"
    item["urls"] = item.get("urls") or {
        "narto": item["narto_url"],
        "platform_home": item.get("platform_home") or "",
        "stores": item.get("store_urls") or [],
    }
    return item


def main() -> int:
    if not BOARD.exists():
        raise SystemExit(f"missing {BOARD}")
    board = json.loads(BOARD.read_text(encoding="utf-8"))
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    meta_map = latest_meta_by_slug(con)
    con.close()

    details = board.get("details") or {}
    soft_ready_map = {s: bool((details.get(s) or {}).get("soft_ready")) for s in details}

    def enrich_list(items):
        return [apply_meta(it, meta_map.get(it.get("slug")), soft_ready_map.get(it.get("slug"), False)) for it in (items or [])]

    for sec in board.get("sections") or []:
        sec["items"] = enrich_list(sec.get("items"))
    for d, sections in (board.get("by_date") or {}).items():
        for sec in sections:
            sec["items"] = enrich_list(sec.get("items"))
    board["core"] = enrich_list(board.get("core"))
    board["longevity"] = enrich_list(board.get("longevity"))

    for slug, d in details.items():
        m = meta_map.get(slug) or extract_meta({}, slug, d.get("platform") or "")
        d["cover"] = d.get("cover") or m.get("cover")
        d["drama_id"] = d.get("drama_id") or m.get("drama_id")
        d["primary_app"] = d.get("primary_app") or m.get("primary_app")
        d["primary_os"] = d.get("primary_os") or m.get("primary_os")
        d["apps"] = d.get("apps") or m.get("apps")
        d["store_urls"] = d.get("store_urls") or m.get("store_urls")
        d["narto_url"] = d.get("narto_url") or m.get("narto_url")
        d["platform_home"] = d.get("platform_home") or m.get("platform_home")
        d["days_online"] = d.get("days_online") or m.get("days_online")
        d["heat"] = d.get("heat") or m.get("heat")
        d["urls"] = {
            "narto": d.get("narto_url"),
            "platform_home": d.get("platform_home") or "",
            "stores": d.get("store_urls") or [],
        }
        links = d.get("links") or {}
        links["detail"] = f"../title/?id={slug}"
        links["status"] = f"../title/?id={slug}&tab=status"
        links["title"] = f"../title/?id={slug}"
        links["play"] = f"../play/?id={slug}" if d.get("soft_ready") else ""
        links["narto"] = d.get("narto_url")
        d["links"] = links
        details[slug] = d
    board["details"] = details
    board["ui"] = {
        "list_click": "title_name -> /title/?id=<slug>",
        "detail_tabs": ["play", "status"],
        "url_dropdown": True,
    }

    BOARD.write_text(json.dumps(board, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"ok": True, "enriched_slugs": len(meta_map), "details": len(details), "size_kb": round(BOARD.stat().st_size/1024,1)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
