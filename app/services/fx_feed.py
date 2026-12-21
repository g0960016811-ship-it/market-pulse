from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

import aiohttp

from app.config import WatchItem, settings
from app.models import Candle, FxSnapshot, Quote
from app.services.market_hub import hub
from app.services.us_feed import fetch_yahoo_candles, fetch_yahoo_chart_quote

logger = logging.getLogger(__name__)

FIAT_CODES = ["TWD", "JPY", "EUR", "GBP", "AUD", "CNY", "HKD", "KRW", "SGD", "CHF", "CAD"]

# Yahoo tickers for USD-base FX rates (used for hub.fx.rates)
USD_FX_TICKERS = {
    "TWD": "TWD=X",
    "JPY": "JPY=X",
    "EUR": "EUR=X",
    "GBP": "GBP=X",
    "AUD": "AUD=X",
    "CNY": "CNY=X",
    "HKD": "HKD=X",
    "KRW": "KRW=X",
    "SGD": "SGD=X",
    "CHF": "CHF=X",
    "CAD": "CAD=X",
}

PAIR_TICKER_MAP = {
    "USDTWD": "TWD=X",
    "JPYTWD": "JPYTWD=X",
    "EURTWD": "EURTWD=X",
    "GBPTWD": "GBPTWD=X",
    "AUDTWD": "AUDTWD=X",
    "CNYTWD": "CNYTWD=X",
    "HKDTWD": "HKDTWD=X",
    "KRWTWD": "KRWTWD=X",
    "SGDTWD": "SGDTWD=X",
    "CHFTWD": "CHFTWD=X",
    "CADTWD": "CADTWD=X",
    "EURUSD": "EURUSD=X",
}


def _detect_fx_session() -> str:
    now = datetime.now(timezone.utc)
    wd = now.weekday()
    # Forex trades Sun 22:00 UTC through Fri 22:00 UTC
    if wd == 5:
        return "週末休市"
    if wd == 6 and now.hour < 22:
        return "週末休市"
    if wd == 4 and now.hour >= 22:
        return "週末休市"
    return "外匯即時"


def _fx_items() -> List[WatchItem]:
    return [w for w in settings.get_watchlist() if w.market == "forex"]


def _yahoo_ticker_for_pair(symbol: str) -> str:
    sym = symbol.upper().strip().replace("/", "").replace("=X", "")
    if sym in PAIR_TICKER_MAP:
        return PAIR_TICKER_MAP[sym]
    return f"{sym}=X"


async def _fetch_fiat_rates(session: aiohttp.ClientSession) -> tuple[Dict[str, float], Dict[str, str]]:
    rates: Dict[str, float] = {"USD": 1.0}
    sources: Dict[str, str] = {}

    # 1. open.er-api.com covers all world currencies reliably
    try:
        async with session.get("https://open.er-api.com/v6/latest/USD") as resp:
            if resp.status == 200:
                data = await resp.json()
                raw_rates = data.get("rates") or {}
                for code in FIAT_CODES:
                    val = raw_rates.get(code)
                    if val and float(val) > 0:
                        rates[code] = float(val)
                        sources[code] = "open.er-api"
    except Exception as exc:
        logger.debug("open.er-api error: %s", exc)

    # 2. Override with fresher Yahoo FX quotes (throttled)
    sem = asyncio.Semaphore(6)

    async def _get_fx(ticker: str) -> object:
        async with sem:
            return await fetch_yahoo_chart_quote(session, ticker)

    results = await asyncio.gather(*[_get_fx(t) for t in USD_FX_TICKERS.values()], return_exceptions=True)
    for code, res in zip(USD_FX_TICKERS.keys(), results):
        if isinstance(res, dict) and float(res.get("price") or 0) > 0:
            rates[code] = float(res["price"])
            sources[code] = "Yahoo FX"

    return rates, sources


async def _fetch_max_usdt_twd(session: aiohttp.ClientSession) -> Optional[float]:
    url = "https://max-api.maicoin.com/api/v2/tickers/usdttwd"
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            last = float(data.get("last") or 0)
            return last if last > 0 else None
    except Exception as exc:
        logger.debug("MAX USDT/TWD error: %s", exc)
        return None


def _cross_rate(base: str, quote_cur: str, usd_rates: Dict[str, float]) -> Optional[float]:
    b = base.upper()
    q = quote_cur.upper()
    b_rate = 1.0 if b == "USD" else usd_rates.get(b)
    q_rate = 1.0 if q == "USD" else usd_rates.get(q)
    if not b_rate or not q_rate or b_rate <= 0:
        return None
    return q_rate / b_rate


async def _update_fx_quotes(session: aiohttp.ClientSession, usd_rates: Dict[str, float]) -> None:
    items = _fx_items()
    if not items:
        return
    session_label = _detect_fx_session()
    sem = asyncio.Semaphore(6)

    async def _fetch_pair(w: WatchItem) -> Optional[Quote]:
        sym = w.symbol.upper().strip()
        ticker = _yahoo_ticker_for_pair(sym)
        base = sym[:3]
        quote_cur = sym[3:6] if len(sym) >= 6 else w.currency
        async with sem:
            res = await fetch_yahoo_chart_quote(session, ticker)
        if isinstance(res, dict) and float(res.get("price") or 0) > 0:
            price = float(res["price"])
            prev = float(res["prev_close"])
            change = price - prev
            pct = (change / prev * 100.0) if prev > 0 else 0.0
            return Quote(
                symbol=sym,
                market="forex",
                name=w.name,
                price=price,
                prev_close=prev,
                change=change,
                change_pct=pct,
                high=float(res["high"]),
                low=float(res["low"]),
                volume=0.0,
                currency=quote_cur,
                session_status=session_label,
                source="Yahoo FX",
                updated_at_ms=int(res["updated_at_ms"]),
            )
        # Fallback to cross rate derived from open.er-api
        cr = _cross_rate(base, quote_cur, usd_rates)
        if cr and cr > 0:
            prev_q = hub.get_quote(sym)
            prev_close = prev_q.prev_close if prev_q and prev_q.prev_close > 0 else cr
            change = cr - prev_close
            pct = (change / prev_close * 100.0) if prev_close > 0 else 0.0
            return Quote(
                symbol=sym,
                market="forex",
                name=w.name,
                price=cr,
                prev_close=prev_close,
                change=change,
                change_pct=pct,
                high=max(cr, prev_close),
                low=min(cr, prev_close),
                volume=0.0,
                currency=quote_cur,
                session_status=session_label,
                source="FX Cross",
                updated_at_ms=int(time.time() * 1000),
            )
        return None

    results = await asyncio.gather(*[_fetch_pair(w) for w in items], return_exceptions=True)
    for q in results:
        if isinstance(q, Quote):
            hub.update_quote(q)


async def fetch_fx_candles(symbol: str, interval: str = "1h") -> List[Candle]:
    """Fetch K-lines for a forex pair, deriving cross-rate candles if direct Yahoo pair is empty."""
    sym = symbol.upper().strip().replace("/", "").replace("=X", "")
    direct_ticker = _yahoo_ticker_for_pair(sym)
    candles = await fetch_yahoo_candles(direct_ticker, interval=interval)
    if candles and len(candles) >= 5:
        return candles

    if len(sym) == 6:
        base = sym[:3]
        quote_cur = sym[3:6]
        if base == "USD":
            return await fetch_yahoo_candles(f"{quote_cur}=X", interval=interval)
        if quote_cur == "USD":
            base_c = await fetch_yahoo_candles(f"{base}=X", interval=interval)
            return [
                Candle(
                    time=c.time,
                    open=1.0 / c.open,
                    high=1.0 / c.low if c.low > 0 else 1.0 / c.open,
                    low=1.0 / c.high if c.high > 0 else 1.0 / c.open,
                    close=1.0 / c.close,
                    volume=0.0,
                )
                for c in base_c
                if c.open > 0 and c.close > 0
            ]
        # Cross candles: quote_cur/USD-based ÷ base/USD-based
        q_c, b_c = await asyncio.gather(
            fetch_yahoo_candles(f"{quote_cur}=X", interval=interval),
            fetch_yahoo_candles(f"{base}=X", interval=interval),
        )
        b_map = {c.time: c for c in b_c if c.close > 0}
        derived: List[Candle] = []
        for qc in q_c:
            bc = b_map.get(qc.time)
            if not bc or bc.open <= 0 or bc.close <= 0:
                continue
            o = qc.open / bc.open
            cl = qc.close / bc.close
            hi = max(o, cl, qc.high / max(bc.low, 1e-9))
            lo = min(o, cl, qc.low / max(bc.high, 1e-9))
            derived.append(Candle(time=qc.time, open=o, high=hi, low=lo, close=cl, volume=0.0))
        if derived:
            return derived[-160:]
    return candles


class FxFeedService:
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
        timeout = aiohttp.ClientTimeout(total=12)
        last_fiat_fetch = 0.0
        cached_rates: Dict[str, float] = dict(hub.fx.rates)
        cached_sources: Dict[str, str] = dict(hub.fx.sources)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                force_fiat = self._reload_event.is_set()
                self._reload_event.clear()
                now = time.monotonic()
                if force_fiat or now - last_fiat_fetch >= 60.0 or last_fiat_fetch == 0.0:
                    fiat_rates, fiat_sources = await _fetch_fiat_rates(session)
                    if len(fiat_rates) > 1:
                        cached_sources.pop("fallback", None)
                        cached_rates.update(fiat_rates)
                        cached_sources.update(fiat_sources)
                        last_fiat_fetch = now
                    await _update_fx_quotes(session, cached_rates)

                usdt_twd = await _fetch_max_usdt_twd(session)
                if usdt_twd:
                    cached_rates["USDT_TWD"] = usdt_twd
                    cached_sources["USDT_TWD"] = "MAX"
                elif "TWD" in cached_rates and "USDT_TWD" not in cached_rates:
                    cached_rates["USDT_TWD"] = cached_rates["TWD"]

                hub.update_fx(
                    FxSnapshot(
                        base="USD",
                        rates=dict(cached_rates),
                        updated_at_ms=int(time.time() * 1000),
                        sources=dict(cached_sources),
                    )
                )
                status = "live (FX + MAX)" if usdt_twd else "live (FX)"
                hub.set_feed_status("fx", status)
                try:
                    await asyncio.wait_for(self._reload_event.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    pass


fx_feed = FxFeedService()
