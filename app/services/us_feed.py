from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import aiohttp
import websockets

from app.config import WatchItem, settings
from app.models import Candle, Quote
from app.services.market_hub import hub

logger = logging.getLogger(__name__)

YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}

try:
    NY_TZ = ZoneInfo("America/New_York")
except Exception:
    NY_TZ = timezone.utc


def _us_items() -> Dict[str, WatchItem]:
    return {w.symbol.upper(): w for w in settings.get_watchlist() if w.market == "us"}


def _detect_us_session(now_utc: Optional[datetime] = None) -> str:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(NY_TZ)
    if now.weekday() >= 5:
        return "休市"
    mins = now.hour * 60 + now.minute
    if 4 * 60 <= mins < 9 * 60 + 30:
        return "盤前"
    if 9 * 60 + 30 <= mins < 16 * 60:
        return "盤中即時"
    if 16 * 60 <= mins < 20 * 60:
        return "盤後"
    return "休市"


async def fetch_yahoo_chart_quote(
    session: aiohttp.ClientSession,
    yahoo_symbol: str,
) -> Optional[Dict[str, float | str | int]]:
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
        "?interval=1m&range=1d&includePrePost=true"
    )
    try:
        async with session.get(url, headers=YAHOO_HEADERS) as resp:
            if resp.status != 200:
                return None
            payload = await resp.json()
            results = (payload.get("chart") or {}).get("result") or []
            if not results:
                return None
            res = results[0]
            meta = res.get("meta") or {}
            reg_price = float(meta.get("regularMarketPrice") or 0)
            prev_close = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0)
            high = float(meta.get("regularMarketDayHigh") or reg_price)
            low = float(meta.get("regularMarketDayLow") or reg_price)
            volume = float(meta.get("regularMarketVolume") or 0)
            ts = int(meta.get("regularMarketTime") or time.time()) * 1000

            # Check for newer pre/post market bar
            price = reg_price
            timestamps = res.get("timestamp") or []
            quote_arr = ((res.get("indicators") or {}).get("quote") or [{}])[0]
            closes = quote_arr.get("close") or []
            if timestamps and closes:
                for i in range(len(closes) - 1, -1, -1):
                    c = closes[i]
                    if c is not None and float(c) > 0:
                        bar_ts = int(timestamps[i]) * 1000
                        if bar_ts >= ts:
                            price = float(c)
                            ts = bar_ts
                        break

            if price <= 0:
                return None
            if prev_close <= 0:
                prev_close = price
            return {
                "price": price,
                "prev_close": prev_close,
                "high": max(high, price),
                "low": min(low, price) if low > 0 else price,
                "volume": volume,
                "updated_at_ms": ts,
            }
    except Exception as exc:
        logger.debug("Yahoo quote error for %s: %s", yahoo_symbol, exc)
        return None


async def fetch_yahoo_candles(yahoo_symbol: str, interval: str = "1h") -> List[Candle]:
    interval_map = {
        "15m": ("15m", "5d"),
        "1h": ("60m", "1mo"),
        "1d": ("1d", "6mo"),
    }
    y_interval, y_range = interval_map.get(interval, ("60m", "1mo"))
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
        f"?interval={y_interval}&range={y_range}&includePrePost=false"
    )
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=YAHOO_HEADERS) as resp:
                if resp.status != 200:
                    return []
                payload = await resp.json()
                results = (payload.get("chart") or {}).get("result") or []
                if not results:
                    return []
                res = results[0]
                timestamps = res.get("timestamp") or []
                q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
                opens = q.get("open") or []
                highs = q.get("high") or []
                lows = q.get("low") or []
                closes = q.get("close") or []
                vols = q.get("volume") or []
                candles: List[Candle] = []
                for i, ts in enumerate(timestamps):
                    try:
                        o = opens[i]
                        h = highs[i]
                        l_ = lows[i]
                        c = closes[i]
                        if o is None or h is None or l_ is None or c is None:
                            continue
                        candles.append(
                            Candle(
                                time=int(ts),
                                open=float(o),
                                high=float(h),
                                low=float(l_),
                                close=float(c),
                                volume=float(vols[i] or 0) if i < len(vols) else 0.0,
                            )
                        )
                    except (IndexError, TypeError, ValueError):
                        continue
                return candles[-160:]
    except Exception as exc:
        logger.warning("Yahoo candles error for %s: %s", yahoo_symbol, exc)
        return []


async def fetch_us_candles(symbol: str, interval: str = "1h") -> List[Candle]:
    return await fetch_yahoo_candles(symbol.upper().strip(), interval=interval)


class UsFeedService:
    def __init__(self) -> None:
        self._poll_task: asyncio.Task[None] | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._ws_reload_event = asyncio.Event()
        self._poll_event = asyncio.Event()
        self._ws_active: bool = False

    def reload(self) -> None:
        self._ws_reload_event.set()
        self._poll_event.set()

    async def start(self) -> None:
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_loop())
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = asyncio.create_task(self._finnhub_ws_loop())

    async def stop(self) -> None:
        for task in (self._poll_task, self._ws_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _poll_loop(self) -> None:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                items = _us_items()
                if not items:
                    hub.set_feed_status("us", "idle")
                    await asyncio.sleep(5)
                    continue
                session_label = _detect_us_session()
                ok_count = 0
                sem = asyncio.Semaphore(6)

                async def _fetch_one(s: str) -> object:
                    async with sem:
                        return await fetch_yahoo_chart_quote(session, s)

                tasks = [_fetch_one(sym) for sym in items.keys()]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for sym, res in zip(items.keys(), results):
                    if isinstance(res, dict):
                        ok_count += 1
                        w = items[sym]
                        existing = hub.get_quote(sym)
                        # Avoid overwriting fresher Finnhub WS tick with older Yahoo snapshot
                        if (
                            self._ws_active
                            and existing
                            and existing.source == "Finnhub WS"
                            and (int(time.time() * 1000) - existing.updated_at_ms) < 20_000
                        ):
                            continue
                        price = float(res["price"])
                        prev = float(res["prev_close"])
                        change = price - prev
                        pct = (change / prev * 100.0) if prev > 0 else 0.0
                        hub.update_quote(
                            Quote(
                                symbol=sym,
                                market="us",
                                name=w.name,
                                price=price,
                                prev_close=prev,
                                change=change,
                                change_pct=pct,
                                high=float(res["high"]),
                                low=float(res["low"]),
                                volume=float(res["volume"]),
                                currency="USD",
                                is_etf=w.is_etf,
                                session_status=session_label,
                                source="Yahoo Finance",
                                updated_at_ms=int(res["updated_at_ms"]),
                            )
                        )
                if not self._ws_active:
                    if ok_count > 0:
                        hub.set_feed_status("us", "live (Yahoo)")
                    else:
                        hub.set_feed_status("us", "degraded")

                self._poll_event.clear()
                sleep_sec = 6.0 if session_label in ("盤中即時", "盤前", "盤後") else 25.0
                try:
                    await asyncio.wait_for(self._poll_event.wait(), timeout=sleep_sec)
                except asyncio.TimeoutError:
                    pass

    async def _finnhub_ws_loop(self) -> None:
        while True:
            self._ws_reload_event.clear()
            api_key = settings.finnhub_api_key
            if not api_key:
                self._ws_active = False
                try:
                    await asyncio.wait_for(self._ws_reload_event.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    pass
                continue

            items = _us_items()
            if not items:
                await asyncio.sleep(5)
                continue

            url = f"wss://ws.finnhub.io?token={api_key}"
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=20) as ws:
                    self._ws_active = True
                    hub.set_feed_status("us", "live (Finnhub WS)")
                    subscribed = set()
                    for sym in list(items.keys())[:48]:
                        await ws.send(json.dumps({"type": "subscribe", "symbol": sym}))
                        subscribed.add(sym)

                    while not self._ws_reload_event.is_set():
                        # Dynamically subscribe newly added US symbols
                        cur_items = _us_items()
                        for sym in list(cur_items.keys())[:48]:
                            if sym not in subscribed:
                                await ws.send(json.dumps({"type": "subscribe", "symbol": sym}))
                                subscribed.add(sym)
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue
                        msg = json.loads(raw)
                        if msg.get("type") != "trade":
                            continue
                        session_label = _detect_us_session()
                        for trade in msg.get("data") or []:
                            sym = str(trade.get("s", "")).upper()
                            price = float(trade.get("p") or 0)
                            if price <= 0 or sym not in cur_items:
                                continue
                            w = cur_items[sym]
                            prev_q = hub.get_quote(sym)
                            prev_close = prev_q.prev_close if prev_q and prev_q.prev_close > 0 else price
                            change = price - prev_close
                            pct = (change / prev_close * 100.0) if prev_close > 0 else 0.0
                            hub.update_quote(
                                Quote(
                                    symbol=sym,
                                    market="us",
                                    name=w.name,
                                    price=price,
                                    prev_close=prev_close,
                                    change=change,
                                    change_pct=pct,
                                    high=max(prev_q.high, price) if prev_q else price,
                                    low=min(prev_q.low, price) if prev_q and prev_q.low > 0 else price,
                                    volume=(prev_q.volume if prev_q else 0.0) + float(trade.get("v") or 0),
                                    currency="USD",
                                    is_etf=w.is_etf,
                                    session_status=session_label,
                                    source="Finnhub WS",
                                    updated_at_ms=int(trade.get("t") or time.time() * 1000),
                                )
                            )
            except asyncio.CancelledError:
                self._ws_active = False
                raise
            except Exception as exc:
                self._ws_active = False
                hub.set_feed_status("us", "fallback (Yahoo)")
                logger.warning("Finnhub WS error: %s", exc)
                await asyncio.sleep(5)


us_feed = UsFeedService()
