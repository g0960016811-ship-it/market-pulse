from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import aiohttp

from app.config import WatchItem, settings
from app.models import Candle, Quote
from app.services.market_hub import hub
from app.services.us_feed import fetch_yahoo_candles, fetch_yahoo_chart_quote

logger = logging.getLogger(__name__)

TWSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
}

try:
    TW_TZ = ZoneInfo("Asia/Taipei")
except Exception:
    TW_TZ = timezone.utc


def _tw_items() -> Dict[str, WatchItem]:
    return {w.symbol.upper(): w for w in settings.get_watchlist() if w.market == "tw"}


def _safe_float(raw: object) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    if not s or s in ("-", "--", "N/A", "null"):
        return None
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def _first_book_price(raw: object) -> Optional[float]:
    if raw is None:
        return None
    parts = [p for p in str(raw).split("_") if p.strip()]
    for p in parts:
        val = _safe_float(p)
        if val is not None:
            return val
    return None


def parse_twse_row(
    row: Dict[str, object],
    fallback_name: str = "",
    is_etf: bool = False,
) -> Optional[Quote]:
    """Safely parse a single TWSE MIS msgArray entry, handling '-' and book fallbacks."""
    code = str(row.get("c") or "").upper().strip()
    if not code:
        return None
    name = str(row.get("n") or fallback_name or code).strip()
    prev = _safe_float(row.get("y"))
    last = _safe_float(row.get("z"))
    if last is None:
        last = _first_book_price(row.get("b"))
    if last is None:
        last = _first_book_price(row.get("a"))
    if last is None:
        last = prev
    if last is None:
        return None
    prev_val = prev if prev is not None else last
    high = _safe_float(row.get("h")) or max(last, prev_val)
    low = _safe_float(row.get("l")) or min(last, prev_val)
    vol = _safe_float(row.get("v")) or 0.0
    change = last - prev_val
    pct = (change / prev_val * 100.0) if prev_val > 0 else 0.0
    ts_raw = row.get("tlong")
    try:
        ts_ms = int(str(ts_raw)) if ts_raw else int(time.time() * 1000)
    except ValueError:
        ts_ms = int(time.time() * 1000)

    return Quote(
        symbol=code,
        market="tw",
        name=fallback_name or name,
        price=last,
        prev_close=prev_val,
        change=change,
        change_pct=pct,
        high=high,
        low=low,
        volume=vol,
        currency="TWD",
        is_etf=is_etf or code.startswith("00"),
        session_status=_detect_tw_session(),
        source="TWSE 即時",
        updated_at_ms=ts_ms,
    )


def _detect_tw_session(now_utc: Optional[datetime] = None) -> str:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(TW_TZ)
    if now.weekday() >= 5:
        return "休市"
    mins = now.hour * 60 + now.minute
    if 8 * 60 + 30 <= mins < 9 * 60:
        return "試撮"
    if 9 * 60 <= mins <= 13 * 60 + 35:
        return "盤中即時"
    if 13 * 60 + 35 < mins <= 14 * 60 + 35:
        return "盤後"
    return "休市"


def _is_tw_intraday() -> bool:
    now = datetime.now(timezone.utc).astimezone(TW_TZ)
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return (8 * 60 + 55) <= mins <= (13 * 60 + 35)


async def fetch_tw_candles(symbol: str, interval: str = "1h") -> List[Candle]:
    code = symbol.upper().strip().replace(".TWO", "").replace(".TW", "")
    candles = await fetch_yahoo_candles(f"{code}.TW", interval=interval)
    if not candles:
        candles = await fetch_yahoo_candles(f"{code}.TWO", interval=interval)
    return candles


async def _fetch_twse_batch(session: aiohttp.ClientSession, items: Dict[str, WatchItem]) -> Dict[str, Quote]:
    out: Dict[str, Quote] = {}
    keys = list(items.keys())
    # Chunk into batches of 15 symbols (30 channels) so URL stays compact
    for i in range(0, len(keys), 15):
        chunk = keys[i : i + 15]
        channels: List[str] = []
        for code in chunk:
            channels.append(f"tse_{code}.tw")
            channels.append(f"otc_{code}.tw")
        ex_ch = "|".join(channels)
        url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={ex_ch}&json=1&delay=0"
        try:
            async with session.get(url, headers=TWSE_HEADERS, ssl=False) as resp:
                if resp.status != 200:
                    continue
                payload = await resp.json(content_type=None)
                for row in payload.get("msgArray") or []:
                    code = str(row.get("c") or "").upper().strip()
                    if code in items:
                        q = parse_twse_row(row, fallback_name=items[code].name, is_etf=items[code].is_etf)
                        if q:
                            out[code] = q
        except Exception as exc:
            logger.debug("TWSE MIS error (chunk %d): %s", i, exc)
    return out


async def _fetch_fugle_quote(
    session: aiohttp.ClientSession,
    code: str,
    name: str,
    api_key: str,
    is_etf: bool = False,
) -> Optional[Quote]:
    url = f"https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/{code}"
    headers = {"X-API-KEY": api_key}
    try:
        async with session.get(url, headers=headers) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            price = _safe_float(data.get("lastPrice")) or _safe_float(data.get("closePrice"))
            prev = _safe_float(data.get("previousClose")) or _safe_float(data.get("referencePrice"))
            if price is None:
                return None
            prev_val = prev if prev is not None else price
            change = _safe_float(data.get("change"))
            if change is None:
                change = price - prev_val
            pct = float(data.get("changePercent") or ((change / prev_val * 100.0) if prev_val > 0 else 0.0))
            return Quote(
                symbol=code,
                market="tw",
                name=name or str(data.get("name") or code),
                price=price,
                prev_close=prev_val,
                change=change,
                change_pct=pct,
                high=_safe_float(data.get("highPrice")) or price,
                low=_safe_float(data.get("lowPrice")) or price,
                volume=float((data.get("total") or {}).get("tradeVolume") or 0),
                currency="TWD",
                is_etf=is_etf or code.startswith("00"),
                session_status=_detect_tw_session(),
                source="Fugle API",
                updated_at_ms=int(time.time() * 1000),
            )
    except Exception as exc:
        logger.debug("Fugle quote error for %s: %s", code, exc)
        return None


async def _fetch_tw_yahoo_fallback(session: aiohttp.ClientSession, item: WatchItem) -> Optional[Quote]:
    res = await fetch_yahoo_chart_quote(session, f"{item.symbol}.TW")
    if not res:
        res = await fetch_yahoo_chart_quote(session, f"{item.symbol}.TWO")
    if not res:
        return None
    price = float(res["price"])
    prev = float(res["prev_close"])
    change = price - prev
    pct = (change / prev * 100.0) if prev > 0 else 0.0
    return Quote(
        symbol=item.symbol,
        market="tw",
        name=item.name,
        price=price,
        prev_close=prev,
        change=change,
        change_pct=pct,
        high=float(res["high"]),
        low=float(res["low"]),
        volume=float(res["volume"]),
        currency="TWD",
        is_etf=item.is_etf or item.symbol.startswith("00"),
        session_status=_detect_tw_session(),
        source="Yahoo (.TW)",
        updated_at_ms=int(res["updated_at_ms"]),
    )


class TwFeedService:
    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._reload_event = asyncio.Event()

    def reload(self) -> None:
        self._reload_event.set()

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                self._reload_event.clear()
                items = _tw_items()
                if not items:
                    hub.set_feed_status("tw", "idle")
                    await asyncio.sleep(5)
                    continue

                updated = 0
                fugle_key = settings.fugle_api_key
                intraday = _is_tw_intraday()

                if fugle_key:
                    results = await asyncio.gather(
                        *[_fetch_fugle_quote(session, sym, w.name, fugle_key, is_etf=w.is_etf) for sym, w in items.items()],
                        return_exceptions=True,
                    )
                    for q in results:
                        if isinstance(q, Quote):
                            hub.update_quote(q)
                            updated += 1
                    if updated > 0:
                        hub.set_feed_status("tw", "live (Fugle)")

                if updated < len(items) and intraday:
                    twse_quotes = await _fetch_twse_batch(session, items)
                    for q in twse_quotes.values():
                        existing = hub.get_quote(q.symbol)
                        if fugle_key and existing and existing.source == "Fugle API":
                            continue
                        hub.update_quote(q)
                        updated += 1
                    if twse_quotes and not fugle_key:
                        hub.set_feed_status("tw", "live (TWSE MIS)")

                # Fill missing symbols (or off-hours closing prices) via Yahoo .TW/.TWO
                missing = [
                    w for sym, w in items.items()
                    if (hub.get_quote(sym) is None) or (not intraday and not fugle_key)
                ]
                if missing:
                    sem = asyncio.Semaphore(6)

                    async def _fetch_y(w: WatchItem) -> Optional[Quote]:
                        async with sem:
                            return await _fetch_tw_yahoo_fallback(session, w)

                    y_results = await asyncio.gather(
                        *[_fetch_y(w) for w in missing],
                        return_exceptions=True,
                    )
                    y_ok = 0
                    for q in y_results:
                        if isinstance(q, Quote):
                            hub.update_quote(q)
                            y_ok += 1
                            updated += 1
                    if y_ok > 0 and not intraday and not fugle_key:
                        hub.set_feed_status("tw", "closed (Yahoo .TW)")

                if updated == 0:
                    hub.set_feed_status("tw", "degraded")

                wait_s = 5.0 if intraday else 30.0
                try:
                    await asyncio.wait_for(self._reload_event.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass


tw_feed = TwFeedService()
