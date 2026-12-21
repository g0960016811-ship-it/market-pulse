from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Dict, List

import aiohttp
import websockets

from app.config import WatchItem, settings
from app.models import Candle, Quote
from app.services.market_hub import hub

logger = logging.getLogger(__name__)

BINANCE_WS_BASES = [
    "wss://data-stream.binance.vision/stream?streams=",
    "wss://stream.binance.com:9443/stream?streams=",
]
BINANCE_REST_BASES = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
]
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


def _split_crypto_base(symbol: str) -> str:
    sym = symbol.upper().strip()
    for suffix in ("-USD", "USDT", "USDC", "BUSD"):
        if sym.endswith(suffix) and len(sym) > len(suffix):
            return sym[: -len(suffix)]
    return sym


def _crypto_items() -> Dict[str, WatchItem]:
    return {w.symbol.upper(): w for w in settings.get_watchlist() if w.market == "crypto"}


async def _seed_initial_tickers() -> None:
    items = _crypto_items()
    if not items:
        return
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for base in BINANCE_REST_BASES:
            try:
                async with session.get(f"{base}/api/v3/ticker/24hr") as resp:
                    if resp.status != 200:
                        continue
                    rows = await resp.json()
                    now_ms = int(time.time() * 1000)
                    count = 0
                    for row in rows:
                        sym = str(row.get("symbol", "")).upper()
                        if sym not in items:
                            continue
                        w = items[sym]
                        price = float(row.get("lastPrice") or 0)
                        prev = float(row.get("prevClosePrice") or 0)
                        change = float(row.get("priceChange") or 0)
                        pct = float(row.get("priceChangePercent") or 0)
                        if price <= 0:
                            continue
                        hub.update_quote(
                            Quote(
                                symbol=sym,
                                market="crypto",
                                name=w.name,
                                price=price,
                                prev_close=prev,
                                change=change,
                                change_pct=pct,
                                high=float(row.get("highPrice") or 0),
                                low=float(row.get("lowPrice") or 0),
                                volume=float(row.get("volume") or 0),
                                currency="USD",
                                session_status="24H 即時",
                                source="Binance",
                                updated_at_ms=int(row.get("closeTime") or now_ms),
                            )
                        )
                        count += 1
                    if count > 0:
                        hub.set_feed_status("crypto", "seeded")
                        return
            except Exception as exc:
                logger.warning("Binance REST seed failed (%s): %s", base, exc)


async def fetch_crypto_candles(symbol: str, interval: str = "1h", limit: int = 120) -> List[Candle]:
    sym = symbol.upper().strip()
    base_coin = _split_crypto_base(sym)
    mapped = interval if interval in ("15m", "1h", "1d") else "1h"
    timeout = aiohttp.ClientTimeout(total=10)

    async with aiohttp.ClientSession(timeout=timeout, headers=HTTP_HEADERS) as session:
        # 1-2. Binance REST (Vision then Main)
        for base in BINANCE_REST_BASES:
            url = f"{base}/api/v3/klines?symbol={sym}&interval={mapped}&limit={limit}"
            try:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        logger.info("Binance klines HTTP %s (%s %s)", resp.status, base, sym)
                        continue
                    data = await resp.json()
                    candles: List[Candle] = []
                    for row in data:
                        candles.append(
                            Candle(
                                time=int(row[0]) // 1000,
                                open=float(row[1]),
                                high=float(row[2]),
                                low=float(row[3]),
                                close=float(row[4]),
                                volume=float(row[5]),
                            )
                        )
                    if candles:
                        return candles
            except Exception as exc:
                logger.warning("Binance klines error (%s %s): %s", base, sym, exc)

        # 3. OKX public candles (newest-first -> reverse to oldest-first)
        okx_bar = {"15m": "15m", "1h": "1H", "1d": "1D"}.get(mapped, "1H")
        okx_url = f"https://www.okx.com/api/v5/market/candles?instId={base_coin}-USDT&bar={okx_bar}&limit={limit}"
        try:
            async with session.get(okx_url) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    rows = payload.get("data") or []
                    candles = []
                    for row in reversed(rows):
                        candles.append(
                            Candle(
                                time=int(row[0]) // 1000,
                                open=float(row[1]),
                                high=float(row[2]),
                                low=float(row[3]),
                                close=float(row[4]),
                                volume=float(row[5]),
                            )
                        )
                    if candles:
                        return candles
                else:
                    logger.info("OKX candles HTTP %s (%s)", resp.status, sym)
        except Exception as exc:
            logger.warning("OKX candles error (%s): %s", sym, exc)

        # 4. KuCoin public candles (newest-first: [ts_sec, open, close, high, low, vol, turnover])
        kc_type = {"15m": "15min", "1h": "1hour", "1d": "1day"}.get(mapped, "1hour")
        kc_url = f"https://api.kucoin.com/api/v1/market/candles?type={kc_type}&symbol={base_coin}-USDT"
        try:
            async with session.get(kc_url) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    rows = payload.get("data") or []
                    candles = []
                    for row in reversed(rows):
                        candles.append(
                            Candle(
                                time=int(float(row[0])),
                                open=float(row[1]),
                                high=float(row[3]),
                                low=float(row[4]),
                                close=float(row[2]),
                                volume=float(row[5]),
                            )
                        )
                    if candles:
                        return candles[-limit:]
                else:
                    logger.info("KuCoin candles HTTP %s (%s)", resp.status, sym)
        except Exception as exc:
            logger.warning("KuCoin candles error (%s): %s", sym, exc)

    # 5. Yahoo Finance fallback (e.g., BTC-USD)
    try:
        from app.services.us_feed import fetch_us_candles

        yf_candles = await fetch_us_candles(f"{base_coin}-USD", interval=mapped)
        if yf_candles:
            return yf_candles[-limit:]
    except Exception as exc:
        logger.warning("Yahoo crypto candles fallback error (%s): %s", sym, exc)

    return []


class CryptoFeedService:
    def __init__(self) -> None:
        self._resub_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def trigger_resubscribe(self) -> None:
        self._resub_event.set()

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
        await _seed_initial_tickers()
        endpoint_idx = 0
        while True:
            self._resub_event.clear()
            items = _crypto_items()
            if not items:
                hub.set_feed_status("crypto", "idle")
                await asyncio.sleep(5)
                continue

            streams = "/".join(f"{sym.lower()}@ticker" for sym in sorted(items.keys()))
            ws_url = BINANCE_WS_BASES[endpoint_idx % len(BINANCE_WS_BASES)] + streams
            try:
                async with websockets.connect(
                    ws_url,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    hub.set_feed_status("crypto", "live (Binance WS)")
                    logger.info("Crypto WS connected: %s", ws_url)
                    while not self._resub_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue
                        msg = json.loads(raw)
                        data = msg.get("data", msg)
                        sym = str(data.get("s", "")).upper()
                        if sym not in items:
                            items = _crypto_items()
                            if sym not in items:
                                continue
                        w = items[sym]
                        price = float(data.get("c") or 0)
                        if price <= 0:
                            continue
                        prev = float(data.get("o") or price)
                        change = float(data.get("p") or (price - prev))
                        pct = float(data.get("P") or 0)
                        hub.update_quote(
                            Quote(
                                symbol=sym,
                                market="crypto",
                                name=w.name,
                                price=price,
                                prev_close=prev,
                                change=change,
                                change_pct=pct,
                                high=float(data.get("h") or price),
                                low=float(data.get("l") or price),
                                volume=float(data.get("v") or 0),
                                currency="USD",
                                session_status="24H 即時",
                                source="Binance WS",
                                updated_at_ms=int(data.get("E") or time.time() * 1000),
                            )
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                hub.set_feed_status("crypto", "reconnecting")
                logger.warning("Crypto WS disconnected: %s", exc)
                endpoint_idx += 1
                await asyncio.sleep(3)


crypto_feed = CryptoFeedService()
