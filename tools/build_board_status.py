#!/usr/bin/env python3
"""Build ranking board + pipeline status + trend JSON (DB-backed).

Source of truth:
  SQLite /opt/opshub/state/drama/drama-library.db
    - ranking_snapshots (imported CSV metadata)
    - ranking_rows (daily board rows)
  CSV under /opt/opshub/state/drama/rankings is import input only.

Writes:
  delivery-soft/board/board.json
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path("/opt/opshub/state/drama")
DB = ROOT / "drama-library.db"
NARTO = ROOT / "downloads" / "narto"
SUB = ROOT / "subtitles"
QUEUE = ROOT / "soft-queue" / "queue.json"
SITE = SUB / "the-devil-s-little-prince-is-hiding-again" / "delivery-soft"
BOARD_DIR = SITE / "board"
STATUS_DIR = SITE / "status"
REGISTRY = SITE / "titles" / "registry.json"

# keep board.json bounded
MAX_DATES = 30
MAX_ROWS_PER_SOURCE = 40
TREND_POINTS = 40

STAGE_ORDER = [
    "ranked",
    "queued",
    "downloading",
    "download_done",
    "soft_queued",
    "translating",
    "soft_ready",
    "cooldown",
    "retry_pool",
    "report_needed",
    "policy_skip",
    "not_found",
    "unknown",
]

STAGE_LABEL = {
    "ranked": "已入榜",
    "queued": "下载队列",
    "downloading": "下载中",
    "download_done": "下载完成",
    "soft_queued": "字幕队列",
    "translating": "翻译/字幕中",
    "soft_ready": "可播放",
    "cooldown": "冷却等待",
    "retry_pool": "重试池",
    "report_needed": "需人工",
    "policy_skip": "策略跳过",
    "not_found": "未找到",
    "unknown": "未知",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def today_sh() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def slugify_fallback(title: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (title or "").lower()).strip("-")
    return s or "unknown"


def count_local_eps(slug: str) -> int:
    d = NARTO / slug
    if not d.is_dir():
        for plat in ("netshort", "dramabox", "shortmax", "dramashorts", "tk", "reelshort"):
            p = ROOT / "downloads" / plat / slug
            if p.is_dir():
                d = p
                break
        else:
            return 0
    nums = set()
    for p in list(d.glob("ep*.mp4")) + list(d.glob("EP*.mp4")):
        m = re.match(r"ep0*(\d+)", p.stem.lower())
        if m:
            nums.add(int(m.group(1)))
    return len(nums)


def count_zh(slug: str) -> tuple[int, int, int]:
    zh_dir = SUB / slug / "zh-CN"
    if not zh_dir.is_dir():
        zh_dir = SUB / slug / "localize-work" / "zh-CN"
    if not zh_dir.is_dir():
        return 0, 0, 0
    total = real = placeholder = 0
    for p in zh_dir.glob("ep*.zh-CN.srt"):
        total += 1
        try:
            t = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if "字幕生成中" in t or "subtitle pending" in t:
            placeholder += 1
        else:
            real += 1
    return total, real, placeholder


def load_queue() -> dict[str, dict]:
    if not QUEUE.exists():
        return {}
    try:
        q = json.loads(QUEUE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, dict] = {}

    def rank(s: str | None) -> int:
        return {"done": 5, "running": 4, "queued": 3, "failed": 2, "blocked": 1}.get(s or "", 0)

    for it in q.get("items") or []:
        slug = it.get("slug")
        if not slug:
            continue
        prev = out.get(slug)
        if not prev or rank(it.get("status")) >= rank(prev.get("status")):
            out[slug] = it
    return out


def load_soft_registry() -> set[str]:
    if not REGISTRY.exists():
        return set()
    try:
        reg = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except Exception:
        return set()
    return set((reg.get("titles") or {}).keys())


def map_task_stage(state: str, downloaded: int, found: int) -> str:
    s = (state or "").lower()
    if s in ("non_english_skipped", "out_of_scope"):
        return "policy_skip"
    if s in ("not_found", "source_unsupported"):
        return "not_found"
    if s == "report_needed":
        return "report_needed"
    if s == "retry_pool":
        return "retry_pool"
    if s == "cooldown":
        return "cooldown"
    if s == "running":
        return "downloading"
    if s in ("downloaded_complete", "full_compilation", "single_full_episode"):
        return "download_done"
    if s == "downloaded_partial":
        return "downloading"
    if s == "queued":
        return "downloading" if downloaded > 0 else "queued"
    if downloaded > 0 and found and downloaded >= found:
        return "download_done"
    if downloaded > 0:
        return "downloading"
    return "queued" if s else "ranked"


def pipeline_stage(
    task_state: str | None,
    downloaded: int,
    found: int,
    local_eps: int,
    zh_real: int,
    soft_ready: bool,
    soft_q_status: str | None,
) -> str:
    if soft_ready and zh_real > 0:
        return "soft_ready"
    if soft_q_status == "running":
        return "translating"
    if soft_q_status == "queued":
        return "soft_queued"
    if soft_q_status == "done":
        return "soft_ready" if soft_ready or zh_real > 0 else "translating"
    if soft_ready and zh_real == 0 and local_eps > 0:
        return "translating"
    if task_state:
        st = map_task_stage(task_state, downloaded, found)
        if local_eps >= 10 and st in ("queued", "downloading"):
            return "download_done"
        if local_eps > 0 and st == "queued":
            return "downloading"
        return st
    if local_eps >= 10:
        return "download_done"
    if local_eps > 0:
        return "downloading"
    return "ranked"


def progress_pct(stage: str, downloaded: int, found: int, zh_real: int, local_eps: int) -> int:
    base = {
        "ranked": 5,
        "queued": 12,
        "downloading": 20,
        "download_done": 45,
        "soft_queued": 55,
        "translating": 70,
        "soft_ready": 100,
        "cooldown": 25,
        "retry_pool": 20,
        "report_needed": 15,
        "policy_skip": 100,
        "not_found": 10,
        "unknown": 0,
    }.get(stage, 0)
    if stage == "downloading" and found:
        dl = min(1.0, (downloaded or local_eps) / max(found, 1))
        return int(20 + 25 * dl)
    if stage == "translating":
        target = min(local_eps or 10, 10) or 10
        return int(55 + 40 * min(1.0, zh_real / target))
    return base


def pick_latest_tasks(con: sqlite3.Connection) -> dict[str, dict]:
    rows = con.execute(
        """
        SELECT id, task_date, name, canonical_slug, platform, state, classifier,
               found, downloaded, skipped, failed, last_error, reason, updated_at, input_source
        FROM task_items
        WHERE coalesce(canonical_slug,'') != ''
        ORDER BY task_date DESC, id DESC
        """
    ).fetchall()
    best: dict[str, dict] = {}
    score: dict[str, tuple] = {}

    def sc(r):
        st = r["state"] or ""
        prog = (r["downloaded"] or 0) * 1000 + (r["found"] or 0)
        date = r["task_date"] or ""
        boost = 0
        if st in ("running", "downloaded_partial", "downloaded_complete"):
            boost = 50
        if st == "queued" and date >= today_sh():
            boost = 40
        return (date, boost, prog, r["id"])

    for r in rows:
        slug = r["canonical_slug"]
        if slug not in best or sc(r) > score[slug]:
            best[slug] = dict(r)
            score[slug] = sc(r)
    return best


def build_slug_stats(con: sqlite3.Connection) -> dict[str, dict]:
    """Aggregate ranking history per slug from DB."""
    stats: dict[str, dict] = {}
    # overall
    for r in con.execute(
        """
        SELECT canonical_slug,
               min(title) AS any_title,
               min(ranking_date) AS first_seen,
               max(ranking_date) AS last_seen,
               count(DISTINCT ranking_date) AS days_on_chart,
               count(*) AS appearances,
               min(row_no) AS best_row,
               count(DISTINCT source) AS sources_count
        FROM ranking_rows
        WHERE coalesce(canonical_slug,'') != ''
        GROUP BY canonical_slug
        """
    ):
        stats[r["canonical_slug"]] = {
            "slug": r["canonical_slug"],
            "title": r["any_title"],
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
            "days_on_chart": int(r["days_on_chart"] or 0),
            "appearances": int(r["appearances"] or 0),
            "best_row": int(r["best_row"] or 0),
            "sources_count": int(r["sources_count"] or 0),
            "by_source": {},
            "top10_days": 0,
            "top10_appearances": 0,
        }
    # by source
    for r in con.execute(
        """
        SELECT canonical_slug, source,
               min(ranking_date) AS first_seen,
               max(ranking_date) AS last_seen,
               count(DISTINCT ranking_date) AS days_on_chart,
               count(*) AS appearances,
               min(row_no) AS best_row
        FROM ranking_rows
        WHERE coalesce(canonical_slug,'') != ''
        GROUP BY canonical_slug, source
        """
    ):
        st = stats.get(r["canonical_slug"])
        if not st:
            continue
        st["by_source"][r["source"]] = {
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
            "days_on_chart": int(r["days_on_chart"] or 0),
            "appearances": int(r["appearances"] or 0),
            "best_row": int(r["best_row"] or 0),
        }
    # top10 stats
    for r in con.execute(
        """
        SELECT canonical_slug,
               count(DISTINCT ranking_date) AS top10_days,
               count(*) AS top10_appearances
        FROM ranking_rows
        WHERE coalesce(canonical_slug,'') != '' AND row_no <= 10
        GROUP BY canonical_slug
        """
    ):
        st = stats.get(r["canonical_slug"])
        if st:
            st["top10_days"] = int(r["top10_days"] or 0)
            st["top10_appearances"] = int(r["top10_appearances"] or 0)
    return stats


def build_trends(con: sqlite3.Connection, slugs: set[str]) -> dict[str, list[dict]]:
    """Per-slug daily best rank trend (min row_no across sources that day)."""
    if not slugs:
        return {}
    # fetch all rows for these slugs in one query could be large; still ok for ~hundreds
    # Use parameterized chunks
    trends: dict[str, list[dict]] = defaultdict(list)
    slug_list = sorted(slugs)
    chunk = 200
    for i in range(0, len(slug_list), chunk):
        part = slug_list[i : i + chunk]
        placeholders = ",".join("?" * len(part))
        rows = con.execute(
            f"""
            SELECT canonical_slug, ranking_date, source, row_no, rank, title
            FROM ranking_rows
            WHERE canonical_slug IN ({placeholders})
            ORDER BY ranking_date ASC, source ASC, row_no ASC
            """,
            part,
        ).fetchall()
        # group by slug+date
        by: dict[tuple[str, str], list] = defaultdict(list)
        titles: dict[str, str] = {}
        for r in rows:
            by[(r["canonical_slug"], r["ranking_date"])].append(r)
            titles[r["canonical_slug"]] = r["title"]
        # rebuild ordered points
        tmp: dict[str, list] = defaultdict(list)
        for (slug, day), items in by.items():
            best = min(items, key=lambda x: x["row_no"] or 9999)
            sources = [
                {
                    "source": it["source"],
                    "row_no": it["row_no"],
                    "rank": it["rank"],
                }
                for it in items
            ]
            tmp[slug].append(
                {
                    "date": day,
                    "best_row": best["row_no"],
                    "best_source": best["source"],
                    "sources": sources,
                    "in_top10": any((it["row_no"] or 999) <= 10 for it in items),
                }
            )
        for slug, pts in tmp.items():
            pts.sort(key=lambda x: x["date"])
            if len(pts) > TREND_POINTS:
                pts = pts[-TREND_POINTS:]
            trends[slug] = pts
    return trends


def main() -> int:
    BOARD_DIR.mkdir(parents=True, exist_ok=True)
    STATUS_DIR.mkdir(parents=True, exist_ok=True)
    day = today_sh()
    soft_ready = load_soft_registry()
    soft_q = load_queue()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    # available dates (DB)
    available_dates = [
        r[0]
        for r in con.execute(
            "SELECT DISTINCT ranking_date FROM ranking_rows ORDER BY ranking_date DESC"
        )
    ]
    dates = available_dates[:MAX_DATES]

    # snapshots meta
    snaps = list(
        con.execute(
            """
            SELECT source, ranking_date, path, imported_at
            FROM ranking_snapshots
            ORDER BY ranking_date DESC, source
            """
        )
    )
    snapshot_index = [
        {
            "source": r["source"],
            "ranking_date": r["ranking_date"],
            "path": r["path"],
            "imported_at": r["imported_at"],
        }
        for r in snaps[:200]
    ]

    # latest source->date map
    latest_by_source = {}
    for r in con.execute(
        "SELECT source, max(ranking_date) AS d FROM ranking_rows GROUP BY source"
    ):
        latest_by_source[r["source"]] = r["d"]

    # date -> sections
    by_date: dict[str, list] = {}
    all_board_slugs: set[str] = set()
    for d in dates:
        sections = []
        sources_for_day = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT source FROM ranking_rows WHERE ranking_date=? ORDER BY source",
                (d,),
            )
        ]
        for source in sources_for_day:
            rows = con.execute(
                """
                SELECT source, ranking_date, row_no, rank, title, canonical_slug, platform, language, raw_json
                FROM ranking_rows
                WHERE source=? AND ranking_date=?
                ORDER BY row_no ASC
                LIMIT ?
                """,
                (source, d, MAX_ROWS_PER_SOURCE),
            ).fetchall()
            items = []
            for r in rows:
                slug = r["canonical_slug"] or slugify_fallback(r["title"])
                all_board_slugs.add(slug)
                raw = {}
                try:
                    raw = json.loads(r["raw_json"] or "{}")
                except Exception:
                    raw = {}
                tags = raw.get("标签") or raw.get("tags") or ""
                if isinstance(tags, str):
                    tags = [t for t in re.split(r"[,，/|]", tags) if t.strip()]
                cover = raw.get("封面") or raw.get("cover") or ""
                items.append(
                    {
                        "source": source,
                        "ranking_date": d,
                        "row_no": r["row_no"],
                        "rank": r["rank"],
                        "title": r["title"],
                        "slug": slug,
                        "platform": r["platform"] or "",
                        "language": r["language"] or "",
                        "tags": tags,
                        "cover": cover,
                        "core": (r["row_no"] or 99) <= 10,
                    }
                )
            sections.append(
                {
                    "source": source,
                    "ranking_date": d,
                    "count": len(items),
                    "items": items,
                }
            )
        by_date[d] = sections

    # default sections = latest available overall date with most sources, prefer today
    default_date = day if day in by_date else (dates[0] if dates else day)
    # if today only has 1 source, still ok; also expose latest_full_date
    latest_full_date = next((d for d in dates if len(by_date.get(d) or []) >= 3), default_date)

    tasks = pick_latest_tasks(con)
    slug_stats = build_slug_stats(con)

    # priority slugs for pipeline details
    priority_slugs: set[str] = set(all_board_slugs)
    priority_slugs |= set(soft_q.keys()) | soft_ready
    for r in con.execute(
        "SELECT canonical_slug FROM task_items WHERE task_date=? AND coalesce(canonical_slug,'')!=''",
        (day,),
    ):
        priority_slugs.add(r["canonical_slug"])
    # top long-running chart titles
    for r in con.execute(
        """
        SELECT canonical_slug FROM ranking_rows
        WHERE coalesce(canonical_slug,'')!=''
        GROUP BY canonical_slug
        ORDER BY count(DISTINCT ranking_date) DESC
        LIMIT 40
        """
    ):
        priority_slugs.add(r["canonical_slug"])

    trends = build_trends(con, priority_slugs)

    details = {}
    stage_counts = defaultdict(int)

    for slug in sorted(priority_slugs):
        t = tasks.get(slug) or {}
        local_eps = count_local_eps(slug)
        zh_total, zh_real, zh_ph = count_zh(slug)
        sq = soft_q.get(slug) or {}
        soft = slug in soft_ready
        found = int(t.get("found") or 0)
        downloaded = int(t.get("downloaded") or 0)
        stage = pipeline_stage(
            t.get("state"), downloaded, found, local_eps, zh_real, soft, sq.get("status")
        )
        if soft and zh_real > 0:
            stage = "soft_ready"
        pct = progress_pct(stage, downloaded, found, zh_real, local_eps)
        stage_counts[stage] += 1
        st = slug_stats.get(slug) or {}
        trend = trends.get(slug) or []
        # recent 7 points sparkline values (best_row inverted later in UI)
        spark = [{"date": p["date"], "best_row": p["best_row"]} for p in trend[-14:]]

        steps = [
            {"id": "ranked", "label": "入榜/收录", "done": True},
            {"id": "queued", "label": "入下载队列", "done": bool(t) or stage not in ("ranked",)},
            {
                "id": "downloading",
                "label": f"下载 {max(downloaded, local_eps)}/{found or '?'}",
                "done": stage in ("download_done", "soft_queued", "translating", "soft_ready")
                or max(downloaded, local_eps) > 0,
                "active": stage == "downloading",
            },
            {
                "id": "download_done",
                "label": "下载完成",
                "done": stage in ("download_done", "soft_queued", "translating", "soft_ready")
                or (found and max(downloaded, local_eps) >= found)
                or local_eps >= 10,
            },
            {
                "id": "soft_queued",
                "label": "字幕队列",
                "done": bool(sq) or stage in ("translating", "soft_ready"),
                "active": stage == "soft_queued",
            },
            {
                "id": "translating",
                "label": f"翻译字幕 {zh_real}/{min(local_eps or 10, 10) if local_eps else 10}",
                "done": zh_real > 0 and stage == "soft_ready",
                "active": stage == "translating",
            },
            {
                "id": "soft_ready",
                "label": "可播放上线",
                "done": stage == "soft_ready" and soft,
                "active": stage == "soft_ready",
            },
        ]

        details[slug] = {
            "slug": slug,
            "title": t.get("name") or st.get("title") or slug.replace("-", " ").title(),
            "platform": t.get("platform") or "",
            "task_date": t.get("task_date") or "",
            "task_state": t.get("state") or "",
            "classifier": t.get("classifier") or "",
            "found": found,
            "downloaded": downloaded,
            "skipped": int(t.get("skipped") or 0),
            "failed": int(t.get("failed") or 0),
            "local_eps": local_eps,
            "zh_total": zh_total,
            "zh_real": zh_real,
            "zh_placeholder": zh_ph,
            "soft_ready": soft,
            "soft_queue": {
                "status": sq.get("status"),
                "priority": sq.get("priority"),
                "progress": sq.get("progress"),
                "error": sq.get("error"),
                "source": sq.get("source"),
                "updated_at": sq.get("updated_at"),
            }
            if sq
            else None,
            "last_error": (t.get("last_error") or "")[:240],
            "reason": t.get("reason") or "",
            "stage": stage,
            "stage_label": STAGE_LABEL.get(stage, stage),
            "progress_pct": pct,
            "steps": steps,
            "chart": {
                "first_seen": st.get("first_seen"),
                "last_seen": st.get("last_seen"),
                "days_on_chart": st.get("days_on_chart") or 0,
                "appearances": st.get("appearances") or 0,
                "best_row": st.get("best_row") or 0,
                "top10_days": st.get("top10_days") or 0,
                "top10_appearances": st.get("top10_appearances") or 0,
                "sources_count": st.get("sources_count") or 0,
                "by_source": st.get("by_source") or {},
            },
            "trend": trend,
            "spark": spark,
            "links": {
                "detail": f"../status/?id={slug}",
                "title": f"../title/?id={slug}",
                "play": f"../play/?id={slug}" if soft else "",
                "queue": "../queue/",
            },
            "updated_at": t.get("updated_at") or sq.get("updated_at") or "",
        }

    def enrich_items(items: list[dict]) -> list[dict]:
        out = []
        for it in items:
            d = details.get(it["slug"]) or {}
            ch = d.get("chart") or slug_stats.get(it["slug"]) or {}
            it = dict(it)
            it["stage"] = d.get("stage") or "ranked"
            it["stage_label"] = d.get("stage_label") or STAGE_LABEL["ranked"]
            it["progress_pct"] = d.get("progress_pct") or 5
            it["found"] = d.get("found") or 0
            it["downloaded"] = d.get("downloaded") or 0
            it["local_eps"] = d.get("local_eps") or 0
            it["zh_real"] = d.get("zh_real") or 0
            it["soft_ready"] = bool(d.get("soft_ready"))
            it["task_state"] = d.get("task_state") or ""
            it["soft_queue_status"] = (d.get("soft_queue") or {}).get("status")
            it["first_seen"] = ch.get("first_seen")
            it["last_seen"] = ch.get("last_seen")
            it["days_on_chart"] = ch.get("days_on_chart") or 0
            it["appearances"] = ch.get("appearances") or 0
            it["best_row_hist"] = ch.get("best_row") or 0
            it["top10_days"] = ch.get("top10_days") or 0
            it["spark"] = d.get("spark") or []
            out.append(it)
        return out

    # enrich by_date
    for d, sections in by_date.items():
        for sec in sections:
            sec["items"] = enrich_items(sec["items"])

    # default sections for backward compatible consumers
    sections = by_date.get(default_date) or by_date.get(latest_full_date) or []

    # core for default date
    core = []
    seen = set()
    for sec in sections:
        for it in sec["items"]:
            if not it.get("core"):
                continue
            if it["slug"] in seen:
                continue
            seen.add(it["slug"])
            core.append(it)

    # longevity leaders (for UI tab)
    longevity = sorted(
        (
            {
                "slug": slug,
                "title": (details.get(slug) or {}).get("title") or (slug_stats.get(slug) or {}).get("title") or slug,
                **{
                    k: (slug_stats.get(slug) or {}).get(k)
                    for k in (
                        "first_seen",
                        "last_seen",
                        "days_on_chart",
                        "appearances",
                        "best_row",
                        "top10_days",
                        "top10_appearances",
                        "sources_count",
                    )
                },
                "stage": (details.get(slug) or {}).get("stage"),
                "stage_label": (details.get(slug) or {}).get("stage_label"),
                "soft_ready": (details.get(slug) or {}).get("soft_ready"),
                "local_eps": (details.get(slug) or {}).get("local_eps"),
                "zh_real": (details.get(slug) or {}).get("zh_real"),
                "progress_pct": (details.get(slug) or {}).get("progress_pct"),
                "spark": (details.get(slug) or {}).get("spark") or [],
            }
            for slug in slug_stats
        ),
        key=lambda x: (
            -(x.get("days_on_chart") or 0),
            -(x.get("appearances") or 0),
            x.get("best_row") or 999,
        ),
    )[:80]

    board = {
        "generated_at": utcnow(),
        "business_date": day,
        "data_source": {
            "type": "sqlite",
            "db": str(DB),
            "tables": ["ranking_snapshots", "ranking_rows"],
            "csv_import_dir": str(ROOT / "rankings"),
            "note": "CSV files are import inputs only; queries/UI should use SQLite ranking_* tables.",
        },
        "available_dates": available_dates,
        "default_date": default_date,
        "latest_full_date": latest_full_date,
        "sources_latest": latest_by_source,
        "snapshots": snapshot_index,
        "stage_labels": STAGE_LABEL,
        "stage_order": STAGE_ORDER,
        "stage_counts": dict(stage_counts),
        "counts": {
            "board_titles": len(priority_slugs),
            "soft_ready": len(soft_ready),
            "soft_queue": len(soft_q),
            "core_top10_unique": len(core),
            "ranking_rows_total": con.execute("select count(*) from ranking_rows").fetchone()[0],
            "ranking_slugs_total": con.execute(
                "select count(distinct canonical_slug) from ranking_rows"
            ).fetchone()[0],
            "dates_total": len(available_dates),
        },
        "sections": sections,  # default date, backward compatible
        "by_date": by_date,
        "core": core,
        "longevity": longevity,
        "details": details,
    }

    out = BOARD_DIR / "board.json"
    out.write_text(json.dumps(board, ensure_ascii=False), encoding="utf-8")
    (STATUS_DIR / "board-pointer.json").write_text(
        json.dumps(
            {
                "board": "../board/board.json",
                "generated_at": board["generated_at"],
                "data_source": board["data_source"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "ok": True,
                "path": str(out),
                "business_date": day,
                "default_date": default_date,
                "dates": len(available_dates),
                "by_date": len(by_date),
                "details": len(details),
                "longevity_top": (longevity[0]["slug"] if longevity else None),
                "stage_counts": dict(stage_counts),
                "size_kb": round(out.stat().st_size / 1024, 1),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
