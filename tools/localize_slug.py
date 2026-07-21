#!/usr/bin/env python3
"""Localize a local narto slug: Groq Whisper ASR + Gemini translate + soft package.

Route (user-corrected 2026-07-20):
  ASR = Groq whisper-large-v3
  Translate = Gemini via CLIProxy (:8099), DeepSeek last-resort
  Delivery = soft batches only (no hardsub by default)

Usage:
  python3 localize_slug.py --slug SLUG [--max-eps 10] [--start-ep 1] [--soft-package]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/opt/opshub/state/drama")
NARTO = ROOT / "downloads" / "narto"
SUB_ROOT = ROOT / "subtitles"
SOFT_QUEUE = ROOT / "soft-queue"
SOFT_SITE = SUB_ROOT / "the-devil-s-little-prince-is-hiding-again" / "delivery-soft"

GROQ_BASE = "https://api.groq.com/openai/v1"
CLIPROXY = "http://127.0.0.1:8099/v1"
WHISPER_MODEL = "whisper-large-v3"
MODEL_PRIMARY = "gemini-3.5-flash-low"
MODEL_FALLBACK_GEMINI = "gemini-3.5-flash-extra-low"
MODEL_FALLBACK_DEEPSEEK = "deepseek-ai/deepseek-v4-pro"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(msg: str, log_path: Path) -> None:
    line = f"{utcnow()} {msg}"
    print(line, flush=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_groq_key() -> str:
    cfg_path = Path("/home/sfanix/CLIProxyAPI/config.yaml")
    if cfg_path.exists():
        keys = list(dict.fromkeys(re.findall(r"gsk_[A-Za-z0-9_-]+", cfg_path.read_text(errors="ignore"))))
        last_err: Exception | None = None
        for key in keys:
            req = urllib.request.Request(
                GROQ_BASE + "/models",
                headers={
                    "Authorization": "Bearer " + key,
                    "User-Agent": "curl/8.5.0",
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    if r.status == 200:
                        return key
            except Exception as e:  # noqa: BLE001
                last_err = e
                continue
        if last_err:
            pass
    for path in [
        Path("/opt/opshub/runtime/openviking/env/runtime.env"),
        Path("/opt/hermes/.hermes/.env"),
    ]:
        if not path.exists():
            continue
        for line in path.read_text(errors="ignore").splitlines():
            if line.startswith("GROQ_API_KEY="):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                if v:
                    return v
    raise RuntimeError("no working Groq key")


def load_cliproxy_key() -> str:
    for path in [
        Path("/opt/opshub/runtime/openviking/env/runtime.env"),
        Path("/opt/hermes/.hermes/.env"),
    ]:
        if not path.exists():
            continue
        for line in path.read_text(errors="ignore").splitlines():
            if line.startswith("CLIPROXY_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("CLIPROXY_API_KEY missing")


def load_nvidia_key() -> str | None:
    for path in [
        Path("/opt/opshub/runtime/openviking/env/runtime.env"),
        Path("/opt/hermes/.hermes/.env"),
    ]:
        if not path.exists():
            continue
        for line in path.read_text(errors="ignore").splitlines():
            if line.startswith("NVIDIA_API_KEY="):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                if v:
                    return v
    return None


def list_eps(slug: str) -> list[tuple[int, Path]]:
    d = NARTO / slug
    if not d.is_dir():
        raise FileNotFoundError(d)
    out = []
    for p in sorted(d.glob("ep*.mp4")) + sorted(d.glob("EP*.mp4")):
        m = re.match(r"ep0*(\d+)", p.stem.lower())
        if not m:
            continue
        out.append((int(m.group(1)), p))
    # unique by ep num, prefer lowercase ep
    m = {}
    for n, p in out:
        m[n] = p
    return sorted(m.items())


def probe_duration(path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        text=True,
        timeout=30,
    ).strip()
    return float(out)


def asr_episode(ep: int, mp4: Path, work: Path, log_path: Path) -> dict:
    asr_dir = work / "asr"
    audio_dir = work / "audio"
    asr_dir.mkdir(parents=True, exist_ok=True)
    audio_dir.mkdir(parents=True, exist_ok=True)
    out = asr_dir / f"ep{ep:02d}.source.json"
    if out.exists():
        try:
            d = json.loads(out.read_text())
            if (
                d.get("provider") == "groq"
                and d.get("model") == WHISPER_MODEL
                and d.get("word_count", 0) >= 20
            ):
                log(f"ASR_SKIP ep{ep:02d}", log_path)
                return d
        except Exception:
            pass
    key = load_groq_key()
    audio = audio_dir / f"ep{ep:02d}.mp3"
    log(f"ASR_START ep{ep:02d}", log_path)
    t0 = time.time()
    bitrate = "64k"
    subprocess.check_call(
        ["ffmpeg", "-y", "-v", "error", "-i", str(mp4), "-vn", "-ac", "1", "-b:a", bitrate, str(audio)]
    )
    if audio.stat().st_size > 24 * 1024 * 1024:
        bitrate = "32k"
        subprocess.check_call(
            ["ffmpeg", "-y", "-v", "error", "-i", str(mp4), "-vn", "-ac", "1", "-b:a", bitrate, str(audio)]
        )
    boundary = f"----WebKitFormBoundary{hashlib.md5(str(time.time()).encode()).hexdigest()[:16]}"
    body = b""
    def part(name: str, filename: str | None, content: bytes, ctype: str | None = None):
        nonlocal body
        body += f"--{boundary}\r\n".encode()
        if filename:
            body += f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
            body += f"Content-Type: {ctype or 'application/octet-stream'}\r\n\r\n".encode()
            body += content + b"\r\n"
        else:
            body += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            body += content + b"\r\n"
    part("file", audio.name, audio.read_bytes(), "audio/mpeg")
    part("model", None, WHISPER_MODEL.encode())
    part("response_format", None, b"verbose_json")
    part("timestamp_granularities[]", None, b"word")
    part("timestamp_granularities[]", None, b"segment")
    part("language", None, b"en")
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        GROQ_BASE + "/audio/transcriptions",
        data=body,
        method="POST",
        headers={
            "Authorization": "Bearer " + key,
            "User-Agent": "curl/8.5.0",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            raw = r.read()
            data = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"groq whisper HTTP {e.code}: {err}") from e
    segs = data.get("segments") or []
    words = data.get("words") or []
    # normalize words
    norm_words = []
    for w in words:
        if isinstance(w, dict):
            norm_words.append(
                {
                    "word": w.get("word") or w.get("text") or "",
                    "start": float(w.get("start") or 0),
                    "end": float(w.get("end") or 0),
                }
            )
    duration = float(data.get("duration") or probe_duration(mp4))
    payload = {
        "provider": "groq",
        "model": WHISPER_MODEL,
        "episode": ep,
        "duration": duration,
        "segment_count": len(segs),
        "word_count": len(norm_words),
        "segments": segs,
        "words": norm_words,
        "text": data.get("text") or "",
        "elapsed_sec": round(time.time() - t0, 2),
        "source_mp4": str(mp4),
        "source_sha256": hashlib.sha256(mp4.read_bytes() if mp4.stat().st_size < 5_000_000 else b"").hexdigest()
        if mp4.stat().st_size < 5_000_000
        else None,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log(
        f"ASR_DONE ep{ep:02d} segs={len(segs)} words={len(norm_words)} elapsed={payload['elapsed_sec']}s",
        log_path,
    )
    try:
        audio.unlink(missing_ok=True)
    except Exception:
        pass
    return payload


def pack_cues_from_asr(payload: dict) -> list[tuple[int, int, str]]:
    """Pack word timestamps into display cues (~1-3.5s)."""
    words = payload.get("words") or []
    duration_ms = int(float(payload.get("duration") or 0) * 1000)
    if not words:
        # fall back to segments
        cues = []
        for s in payload.get("segments") or []:
            st = int(float(s.get("start") or 0) * 1000)
            en = int(float(s.get("end") or 0) * 1000)
            text = (s.get("text") or "").strip()
            if text:
                cues.append((st, max(st + 200, en), text))
        return cues
    cues: list[tuple[int, int, str]] = []
    buf: list[str] = []
    start = None
    last_end = 0
    max_ms = 3500
    min_ms = 800
    for w in words:
        t0 = int(float(w.get("start") or 0) * 1000)
        t1 = int(float(w.get("end") or 0) * 1000)
        tok = str(w.get("word") or "").strip()
        if not tok:
            continue
        if start is None:
            start = t0
        buf.append(tok)
        last_end = max(last_end, t1)
        dur = last_end - start
        # break on punctuation-ish or length
        if dur >= max_ms or (dur >= min_ms and re.search(r"[.!?]$", tok)):
            text = " ".join(buf).strip()
            if text:
                cues.append((start, max(start + 200, last_end), text))
            buf = []
            start = None
    if buf and start is not None:
        text = " ".join(buf).strip()
        if text:
            end = max(start + 200, last_end)
            if duration_ms:
                end = min(end, duration_ms)
            cues.append((start, end, text))
    return cues


def fmt_ts(ms: int) -> str:
    if ms < 0:
        ms = 0
    h = ms // 3600000
    ms %= 3600000
    m = ms // 60000
    ms %= 60000
    s = ms // 1000
    f = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{f:03d}"


def write_srt(cues: list[tuple[int, int, str]], path: Path) -> None:
    parts = []
    for i, (st, en, body) in enumerate(cues, 1):
        parts.append(f"{i}\n{fmt_ts(st)} --> {fmt_ts(en)}\n{body}\n")
    path.write_text("\n".join(parts), encoding="utf-8")


def write_vtt(cues: list[tuple[int, int, str]], path: Path) -> None:
    parts = ["WEBVTT\n"]
    for st, en, body in cues:
        parts.append(
            f"{fmt_ts(st).replace(',', '.')} --> {fmt_ts(en).replace(',', '.')}\n{body}\n"
        )
    path.write_text("\n".join(parts), encoding="utf-8")


def chat_json(base: str, key: str, model: str, system: str, user: str, timeout: int = 180) -> str:
    payload = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": "curl/8.5.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode())
    return data["choices"][0]["message"]["content"]


def translate_cues(
    ep: int, cues: list[tuple[int, int, str]], work: Path, log_path: Path
) -> list[tuple[int, int, str]]:
    zh_dir = work / "zh-CN"
    zh_dir.mkdir(parents=True, exist_ok=True)
    prov_path = zh_dir / f"ep{ep:02d}.provider.json"
    out_srt = zh_dir / f"ep{ep:02d}.zh-CN.srt"
    if out_srt.exists() and prov_path.exists():
        try:
            prov = json.loads(prov_path.read_text())
            if prov.get("provider") == "gemini" and prov.get("cue_count", 0) == len(cues) and len(cues) > 0:
                log(f"ZH_SKIP ep{ep:02d}", log_path)
                # parse existing
                return parse_srt(out_srt.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            pass
    if not cues:
        write_srt([], out_srt)
        return []
    # batch translate keeping ids
    units = []
    for i, (st, en, text) in enumerate(cues, 1):
        units.append({"id": i, "start_ms": st, "end_ms": en, "source_text": text})
    system = (
        "You are a professional EN->zh-CN short-drama subtitle translator. "
        "Return ONLY a JSON array of objects {id, text}. "
        "Preserve id order exactly. Do not merge/split cues. "
        "Keep each Chinese line <=20 CJK characters when possible; use natural breaks. "
        "No explanations."
    )
    user = json.dumps(units, ensure_ascii=False)
    clip_key = load_cliproxy_key()
    used_model = None
    content = None
    last_err = None
    for model in [MODEL_PRIMARY, MODEL_FALLBACK_GEMINI, "gemini-3-flash-preview", "gemini-2.5-flash-lite"]:
        try:
            log(f"ZH_TRY ep{ep:02d} model={model}", log_path)
            content = chat_json(CLIPROXY, clip_key, model, system, user)
            used_model = model
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            log(f"ZH_TRY_FAIL ep{ep:02d} model={model} err={e}", log_path)
    if content is None:
        nv = load_nvidia_key()
        if not nv:
            raise RuntimeError(f"translate failed: {last_err}")
        log(f"ZH_TRY ep{ep:02d} model={MODEL_FALLBACK_DEEPSEEK}", log_path)
        content = chat_json(
            "https://integrate.api.nvidia.com/v1",
            nv,
            MODEL_FALLBACK_DEEPSEEK,
            system,
            user,
            timeout=300,
        )
        used_model = MODEL_FALLBACK_DEEPSEEK
        provider = "nvidia"
    else:
        provider = "gemini"
    # extract json array
    m = re.search(r"\[.*\]", content, re.S)
    if not m:
        raise RuntimeError(f"no json array in translation: {content[:200]}")
    arr = json.loads(m.group(0))
    by_id = {int(x["id"]): str(x.get("text") or "").strip() for x in arr}
    zh_cues = []
    for i, (st, en, src) in enumerate(cues, 1):
        zh = by_id.get(i) or src
        # soft wrap <=20 CJK by punctuation if long
        zh = wrap_cjk(zh, 20)
        zh_cues.append((st, en, zh))
    write_srt(zh_cues, out_srt)
    write_vtt(zh_cues, zh_dir / f"ep{ep:02d}.zh-CN.vtt")
    prov_path.write_text(
        json.dumps(
            {
                "provider": provider,
                "model": used_model,
                "episode": ep,
                "cue_count": len(zh_cues),
                "asr_provider": "groq",
                "whisper_model": WHISPER_MODEL,
                "updated_at": utcnow(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    log(f"ZH_DONE ep{ep:02d} provider={provider} model={used_model} cues={len(zh_cues)}", log_path)
    return zh_cues


def wrap_cjk(text: str, max_chars: int = 20) -> str:
    text = text.replace("\n", "").strip()
    if len(text) <= max_chars:
        return text
    # prefer punctuation break
    for i in range(max_chars, max(0, max_chars - 8), -1):
        if i < len(text) and text[i - 1] in "，。！？；：、…,.!?;:":
            return text[:i] + "\n" + wrap_cjk(text[i:], max_chars)
    return text[:max_chars] + "\n" + wrap_cjk(text[max_chars:], max_chars)


def parse_srt(text: str) -> list[tuple[int, int, str]]:
    blocks = re.split(r"\n\s*\n", text.strip())
    cues = []
    for b in blocks:
        lines = [ln.rstrip() for ln in b.splitlines() if ln.strip() != ""]
        if len(lines) < 2:
            continue
        if re.match(r"^\d+$", lines[0]) and "-->" in lines[1]:
            tline, body = lines[1], "\n".join(lines[2:])
        elif "-->" in lines[0]:
            tline, body = lines[0], "\n".join(lines[1:])
        else:
            continue
        m = re.match(
            r"(\d{2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{1,3})",
            tline.strip(),
        )
        if not m or not body.strip():
            continue

        def ms(h, mi, s, f):
            f = (f + "000")[:3]
            return ((int(h) * 60 + int(mi)) * 60 + int(s)) * 1000 + int(f)

        cues.append((ms(*m.group(1, 2, 3, 4)), ms(*m.group(5, 6, 7, 8)), body.strip()))
    return cues


def promote_zh_to_title(slug: str, work: Path, eps: list[int]) -> None:
    dest = SUB_ROOT / slug / "zh-CN"
    dest.mkdir(parents=True, exist_ok=True)
    src = work / "zh-CN"
    for ep in eps:
        for ext in (".zh-CN.srt", ".zh-CN.vtt", ".provider.json"):
            p = src / f"ep{ep:02d}{ext if not ext.startswith('.provider') else '.provider.json'}"
            # fix names
        srt = src / f"ep{ep:02d}.zh-CN.srt"
        vtt = src / f"ep{ep:02d}.zh-CN.vtt"
        prov = src / f"ep{ep:02d}.provider.json"
        if srt.exists():
            shutil.copy2(srt, dest / srt.name)
        if vtt.exists():
            shutil.copy2(vtt, dest / vtt.name)
        if prov.exists():
            shutil.copy2(prov, dest / prov.name)


def soft_package(slug: str, max_eps: int) -> None:
    # force re-process via soft_queue by clearing done status or direct call
    sys.path.insert(0, str(SOFT_QUEUE))
    import soft_queue as sq  # type: ignore

    # remove previous soft-batches so rebuild happens
    soft_dir = SUB_ROOT / slug / "soft-batches"
    if soft_dir.exists():
        for d in soft_dir.iterdir():
            if d.is_dir() and d.name.startswith("EP"):
                shutil.rmtree(d, ignore_errors=True)
    result = sq.process_slug(slug, max_eps=max_eps)
    print(json.dumps(result, ensure_ascii=False))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", required=True)
    ap.add_argument("--max-eps", type=int, default=10)
    ap.add_argument("--start-ep", type=int, default=1)
    ap.add_argument("--soft-package", action="store_true")
    ap.add_argument("--skip-localize", action="store_true")
    args = ap.parse_args()
    slug = args.slug
    free = shutil.disk_usage("/opt").free
    if free < 1_500_000_000:
        print(f"disk too low: {free}", file=sys.stderr)
        return 2
    eps = list_eps(slug)
    if not eps:
        print("no local episodes", file=sys.stderr)
        return 3
    selected = [(n, p) for n, p in eps if n >= args.start_ep][: args.max_eps]
    work = SUB_ROOT / slug / "localize-work"
    work.mkdir(parents=True, exist_ok=True)
    log_path = work / "localize.log"
    log(f"LOCALIZE_START slug={slug} eps={[n for n,_ in selected]} free={free}", log_path)
    if not args.skip_localize:
        # smoke keys
        load_groq_key()
        load_cliproxy_key()
        done = []
        for n, mp4 in selected:
            try:
                payload = asr_episode(n, mp4, work, log_path)
                en_cues = pack_cues_from_asr(payload)
                en_dir = work / "aligned-en"
                en_dir.mkdir(exist_ok=True)
                write_srt(en_cues, en_dir / f"ep{n:02d}.en.srt")
                translate_cues(n, en_cues, work, log_path)
                done.append(n)
            except Exception as e:  # noqa: BLE001
                log(f"EP_FAIL ep{n:02d} {type(e).__name__}: {e}", log_path)
                raise
        promote_zh_to_title(slug, work, done)
        log(f"LOCALIZE_DONE count={len(done)}", log_path)
    if args.soft_package:
        soft_package(slug, max_eps=max(n for n, _ in selected) if selected else args.max_eps)
        log("SOFT_PACKAGE_DONE", log_path)
    print(json.dumps({"slug": slug, "eps": [n for n, _ in selected], "ok": True}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
