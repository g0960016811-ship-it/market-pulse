from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import sqlite3
import threading
import time
import urllib.parse
from typing import Dict, List

import aiohttp

from app.config import DATA_DIR
from app.models import NewsItem

logger = logging.getLogger(__name__)

DB_PATH = DATA_DIR / "translations.sqlite"
DELIMITER = "\n[[MP_SEP]]\n"
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
_lock = threading.RLock()


def _init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _lock:
        with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS translations (
                    text_hash TEXT PRIMARY KEY,
                    src_text TEXT NOT NULL,
                    zh_text TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.commit()


_init_db()


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.strip().encode("utf-8", errors="ignore")).hexdigest()


def needs_translation(text: str) -> bool:
    """Return True when text contains English/foreign letters and very few CJK characters."""
    s = (text or "").strip()
    if len(s) < 4:
        return False
    letters = len(_ASCII_LETTER_RE.findall(s))
    if letters < 3:
        return False
    cjk = len(_CJK_RE.findall(s))
    non_space = max(1, len(re.sub(r"\s+", "", s)))
    return (cjk / non_space) < 0.20


def is_chinese_text(text: str) -> bool:
    """Return True when text is already mostly Chinese or does not need translation."""
    return not needs_translation(text)


def _cache_get_many(texts: List[str]) -> Dict[str, str]:
    if not texts:
        return {}
    hashes = {_text_hash(t): t for t in texts}
    found: Dict[str, str] = {}
    with _lock:
        with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
            keys = list(hashes.keys())
            for i in range(0, len(keys), 200):
                chunk = keys[i : i + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT text_hash, zh_text FROM translations WHERE text_hash IN ({placeholders})",
                    chunk,
                ).fetchall()
                for h, zh in rows:
                    if zh:
                        found[hashes[h]] = zh
    return found


def _cache_put_many(mapping: Dict[str, str]) -> None:
    if not mapping:
        return
    now = int(time.time())
    rows = [(_text_hash(src), src.strip(), zh.strip(), now) for src, zh in mapping.items() if src.strip() and zh.strip()]
    if not rows:
        return
    with _lock:
        with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
            conn.executemany(
                """
                INSERT INTO translations (text_hash, src_text, zh_text, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(text_hash) DO UPDATE SET zh_text=excluded.zh_text, updated_at=excluded.updated_at
                """,
                rows,
            )
            conn.commit()


async def _google_gtx_translate(session: aiohttp.ClientSession, text: str) -> str:
    params = urllib.parse.urlencode(
        {
            "client": "gtx",
            "sl": "auto",
            "tl": "zh-TW",
            "dt": "t",
            "q": text,
        }
    )
    url = f"https://translate.googleapis.com/translate_a/single?{params}"
    headers = {"User-Agent": "Mozilla/5.0"}
    async with session.get(url, headers=headers) as resp:
        if resp.status != 200:
            raise RuntimeError(f"GTX HTTP {resp.status}")
        data = await resp.json(content_type=None)
        if not isinstance(data, list) or not data or not isinstance(data[0], list):
            raise RuntimeError("Unexpected GTX payload")
        parts = [str(seg[0]) for seg in data[0] if isinstance(seg, list) and seg and seg[0] is not None]
        return "".join(parts).strip()


async def _google_chrome_ex_translate(session: aiohttp.ClientSession, text: str) -> str:
    """Fallback Google Translate endpoint with a separate rate-limit pool from gtx."""
    params = urllib.parse.urlencode(
        {
            "client": "dict-chrome-ex",
            "sl": "auto",
            "tl": "zh-TW",
            "q": text,
        }
    )
    url = f"https://clients5.google.com/translate_a/t?{params}"
    headers = {"User-Agent": "Mozilla/5.0"}
    async with session.get(url, headers=headers) as resp:
        if resp.status != 200:
            raise RuntimeError(f"chrome-ex HTTP {resp.status}")
        data = await resp.json(content_type=None)
        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, str):
                return first.strip()
            if isinstance(first, list) and first and isinstance(first[0], str):
                return first[0].strip()
        raise RuntimeError("Unexpected chrome-ex payload")


async def _mymemory_translate(session: aiohttp.ClientSession, text: str) -> str:
    params = urllib.parse.urlencode({"q": text[:480], "langpair": "en|zh-TW"})
    url = f"https://api.mymemory.translated.net/get?{params}"
    async with session.get(url) as resp:
        if resp.status != 200:
            raise RuntimeError(f"MyMemory HTTP {resp.status}")
        data = await resp.json(content_type=None)
        translated = str(((data or {}).get("responseData") or {}).get("translatedText") or "").strip()
        if not translated:
            raise RuntimeError("Empty MyMemory result")
        return translated


async def _translate_single(session: aiohttp.ClientSession, text: str) -> str:
    for fn, label in (
        (_google_gtx_translate, "GTX"),
        (_google_chrome_ex_translate, "chrome-ex"),
        (_mymemory_translate, "MyMemory"),
    ):
        try:
            out = await fn(session, text)
            if out and not needs_translation(out):
                return out
        except Exception as exc:
            logger.debug("%s single translate failed: %s", label, exc)
    return ""


async def _translate_batch(session: aiohttp.ClientSession, batch: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not batch:
        return out
    if len(batch) == 1:
        res = await _translate_single(session, batch[0])
        if res:
            out[batch[0]] = res
        return out

    joined = DELIMITER.join(batch)
    for fn, label in (
        (_google_gtx_translate, "GTX"),
        (_google_chrome_ex_translate, "chrome-ex"),
    ):
        try:
            translated_joined = await fn(session, joined)
            # Allow minor spacing tweaks around delimiter from translation engine
            parts = re.split(r"\s*\[\[\s*MP_SEP\s*\]\]\s*", translated_joined)
            if len(parts) == len(batch):
                for src, zh in zip(batch, parts):
                    cleaned = zh.strip()
                    if cleaned and not needs_translation(cleaned):
                        out[src] = cleaned
                if out:
                    return out
        except Exception as exc:
            logger.debug("%s batch translate fallback: %s", label, exc)

    # Fallback to concurrent single translations
    results = await asyncio.gather(*[_translate_single(session, t) for t in batch], return_exceptions=True)
    for src, res in zip(batch, results):
        if isinstance(res, str) and res.strip():
            out[src] = res.strip()
    return out


async def translate_texts(texts: List[str]) -> Dict[str, str]:
    unique = list(dict.fromkeys([t.strip() for t in texts if t and needs_translation(t)]))
    if not unique:
        return {}

    result = _cache_get_many(unique)
    missing = [t for t in unique if t not in result]
    if not missing:
        return result

    timeout = aiohttp.ClientTimeout(total=12)
    newly_translated: Dict[str, str] = {}
    batches = [missing[i : i + 8] for i in range(0, len(missing), 8)]

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            sem = asyncio.Semaphore(3)

            async def _run_batch(b: List[str]) -> Dict[str, str]:
                async with sem:
                    return await _translate_batch(session, b)

            batch_results = await asyncio.gather(*[_run_batch(b) for b in batches], return_exceptions=True)
            for br in batch_results:
                if isinstance(br, dict):
                    newly_translated.update(br)
    except Exception as exc:
        logger.warning("Translation session failed: %s", exc)

    if newly_translated:
        _cache_put_many(newly_translated)
        result.update(newly_translated)
    return result


async def translate_news_items(items: List[NewsItem]) -> List[NewsItem]:
    if not items:
        return items

    texts: List[str] = []
    for n in items:
        if needs_translation(n.title):
            texts.append(n.title)
        if n.summary and needs_translation(n.summary):
            texts.append(n.summary)

    if not texts:
        return items

    tr_map = await translate_texts(texts)
    if not tr_map:
        return items

    updated: List[NewsItem] = []
    for n in items:
        new_title = n.title
        new_summary = n.summary
        orig_title = n.original_title
        was_translated = n.translated

        zh_title = tr_map.get(n.title.strip())
        if zh_title and zh_title != n.title.strip():
            if not orig_title:
                orig_title = n.title
            new_title = zh_title
            was_translated = True

        if n.summary:
            zh_sum = tr_map.get(n.summary.strip())
            if zh_sum and zh_sum != n.summary.strip():
                new_summary = zh_sum
                was_translated = True

        updated.append(
            n.model_copy(
                update={
                    "title": new_title,
                    "original_title": orig_title,
                    "summary": new_summary,
                    "translated": was_translated,
                }
            )
        )
    return updated
