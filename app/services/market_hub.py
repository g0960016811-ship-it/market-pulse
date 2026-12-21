from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import WebSocket

from app.config import settings
from app.models import AnalysisReport, FxSnapshot, NewsItem, Quote

ANALYSIS_TTL_SECONDS = 300.0


class MarketHub:
    """In-memory state store + coalesced WebSocket broadcaster."""

    def __init__(self) -> None:
        self.quotes: Dict[str, Quote] = {}
        self.fx: FxSnapshot = FxSnapshot(
            base="USD",
            rates={
                "USD": 1.0,
                "TWD": 32.0,
                "JPY": 152.0,
                "EUR": 0.92,
                "HKD": 7.78,
                "USDT_TWD": 32.0,
            },
            updated_at_ms=int(time.time() * 1000),
            sources={"fallback": "initial"},
        )
        self.news: List[NewsItem] = []
        self.feed_status: Dict[str, str] = {
            "crypto": "initializing",
            "us": "initializing",
            "tw": "initializing",
            "fx": "initializing",
            "news": "initializing",
        }
        self._analysis_cache: Dict[str, Tuple[float, AnalysisReport]] = {}
        self._clients: Set[WebSocket] = set()
        self._dirty_quotes: Dict[str, Quote] = {}
        self._fx_dirty: bool = False
        self._flush_task: Optional[asyncio.Task[None]] = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._broadcast_loop())

    async def stop(self) -> None:
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass

    def set_feed_status(self, feed: str, status: str) -> None:
        self.feed_status[feed] = status

    def update_quote(self, quote: Quote) -> None:
        key = quote.symbol.upper()
        self.quotes[key] = quote
        self._dirty_quotes[key] = quote

    def remove_quote(self, symbol: str) -> None:
        key = symbol.upper()
        self.quotes.pop(key, None)
        self._dirty_quotes.pop(key, None)
        for k in [ck for ck in self._analysis_cache.keys() if ck == key or ck.startswith(f"{key}:")]:
            self._analysis_cache.pop(k, None)

    def get_quote(self, symbol: str) -> Optional[Quote]:
        return self.quotes.get(symbol.upper())

    def update_fx(self, fx: FxSnapshot) -> None:
        self.fx = fx
        self._fx_dirty = True

    def set_news(self, items: List[NewsItem]) -> None:
        self.news = items

    def get_cached_analysis(self, symbol: str, interval: str = "1h") -> Optional[AnalysisReport]:
        key = f"{symbol.upper()}:{interval}"
        entry = self._analysis_cache.get(key)
        if not entry:
            return None
        ts, report = entry
        if time.time() - ts < ANALYSIS_TTL_SECONDS:
            return report
        return None

    def set_cached_analysis(self, symbol: str, report: AnalysisReport, interval: str = "1h") -> None:
        self._analysis_cache[f"{symbol.upper()}:{interval}"] = (time.time(), report)

    def clear_analysis_cache(self) -> None:
        self._analysis_cache.clear()

    def build_snapshot_payload(self) -> Dict[str, Any]:
        watchlist = [w.model_dump() for w in settings.get_watchlist()]
        quotes_list = [q.model_dump() for q in self.quotes.values()]
        return {
            "type": "snapshot",
            "watchlist": watchlist,
            "quotes": quotes_list,
            "fx": self.fx.model_dump(),
            "feed_status": dict(self.feed_status),
            "server_time_ms": int(time.time() * 1000),
        }

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._clients.add(ws)
        try:
            await ws.send_text(json.dumps(self.build_snapshot_payload(), ensure_ascii=False))
        except Exception:
            await self.disconnect(ws)

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(ws)

    async def broadcast_json(self, payload: Dict[str, Any]) -> None:
        async with self._lock:
            clients = list(self._clients)
        if not clients:
            return
        text = json.dumps(payload, ensure_ascii=False)
        stale: List[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_text(text)
            except Exception:
                stale.append(ws)
        if stale:
            async with self._lock:
                for ws in stale:
                    self._clients.discard(ws)

    async def _broadcast_loop(self) -> None:
        last_heartbeat = time.monotonic()
        while True:
            try:
                await asyncio.sleep(0.35)
                if not self._clients:
                    # Keep dirty dict bounded when no one is listening
                    if len(self._dirty_quotes) > 100:
                        self._dirty_quotes.clear()
                    self._fx_dirty = False
                    continue

                if self._dirty_quotes:
                    batch = [q.model_dump() for q in self._dirty_quotes.values()]
                    self._dirty_quotes.clear()
                    await self.broadcast_json(
                        {
                            "type": "quote_update",
                            "quotes": batch,
                            "server_time_ms": int(time.time() * 1000),
                        }
                    )

                if self._fx_dirty:
                    self._fx_dirty = False
                    await self.broadcast_json(
                        {
                            "type": "fx_update",
                            "fx": self.fx.model_dump(),
                            "server_time_ms": int(time.time() * 1000),
                        }
                    )

                now_mono = time.monotonic()
                if now_mono - last_heartbeat >= 15.0:
                    last_heartbeat = now_mono
                    await self.broadcast_json(
                        {
                            "type": "heartbeat",
                            "feed_status": dict(self.feed_status),
                            "server_time_ms": int(time.time() * 1000),
                        }
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(1.0)

    def convert_amount(self, amount: float, from_code: str, to_code: str) -> Dict[str, Any]:
        src = from_code.upper().strip()
        dst = to_code.upper().strip()
        usd_rates = dict(self.fx.rates)

        def to_usd_rate(code: str) -> float:
            if code == "USD":
                return 1.0
            if code == "USDT":
                usdt_twd = usd_rates.get("USDT_TWD")
                twd = usd_rates.get("TWD")
                if usdt_twd and twd and twd > 0:
                    return usdt_twd / twd
                return 1.0
            # Check crypto, US, or TW tracked asset prices
            q = self.quotes.get(code) or self.quotes.get(f"{code}USDT")
            if q and q.price > 0:
                if q.currency == "USD":
                    return q.price
                cur_rate = usd_rates.get(q.currency)
                if cur_rate and cur_rate > 0:
                    return q.price / cur_rate
                return q.price
            r = usd_rates.get(code)
            if r and r > 0:
                return 1.0 / r
            raise ValueError(f"不支援的幣別代碼：{code}")

        from_usd = to_usd_rate(src)
        to_usd = to_usd_rate(dst)
        usd_value = amount * from_usd
        result = usd_value / to_usd
        unit_rate = from_usd / to_usd
        return {
            "amount": amount,
            "from": src,
            "to": dst,
            "result": result,
            "unit_rate": unit_rate,
            "usd_value": usd_value,
            "updated_at_ms": self.fx.updated_at_ms,
        }

    def client_count(self) -> int:
        return len(self._clients)


hub = MarketHub()
