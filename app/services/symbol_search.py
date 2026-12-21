from __future__ import annotations

import asyncio
import logging
import re
import urllib.parse
from typing import Dict, List

import aiohttp

from app.config import DEFAULT_WATCHLIST, settings

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}


class SymbolSearchService:
    """Loads full official Taiwan TWSE + TPEx directories and searches global US ETFs/stocks."""

    def __init__(self) -> None:
        self._tw_catalog: List[Dict[str, object]] = []
        self._loaded: bool = False
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._load_tw_catalog())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _load_tw_catalog(self) -> None:
        timeout = aiohttp.ClientTimeout(total=15)
        catalog: Dict[str, Dict[str, object]] = {}

        # Seed with built-in TW defaults first
        for d in DEFAULT_WATCHLIST:
            if d.market == "tw":
                catalog[d.symbol.upper()] = {
                    "symbol": d.symbol.upper(),
                    "name": d.name,
                    "market": "tw",
                    "currency": "TWD",
                    "is_etf": d.is_etf or d.symbol.startswith("00"),
                    "exchange": "TWSE/TPEx",
                }

        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1. TWSE Listed stocks & ETFs
            try:
                async with session.get(
                    "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_AVG_ALL",
                    headers=HEADERS,
                    ssl=False,
                ) as resp:
                    if resp.status == 200:
                        rows = await resp.json(content_type=None)
                        for row in rows or []:
                            code = str(row.get("Code") or "").strip().upper()
                            name = str(row.get("Name") or "").strip()
                            if code and name:
                                catalog[code] = {
                                    "symbol": code,
                                    "name": name,
                                    "market": "tw",
                                    "currency": "TWD",
                                    "is_etf": code.startswith("00"),
                                    "exchange": "TWSE",
                                }
            except Exception as exc:
                logger.warning("TWSE OpenData catalog load failed: %s", exc)

            # 2. TPEx OTC stocks & bond ETFs (e.g. 00679B, 00687B, 00937B, 00933B)
            try:
                async with session.get(
                    "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
                    headers=HEADERS,
                    ssl=False,
                ) as resp:
                    if resp.status == 200:
                        rows = await resp.json(content_type=None)
                        for row in rows or []:
                            code = str(row.get("SecuritiesCompanyCode") or "").strip().upper()
                            name = str(row.get("CompanyName") or "").strip()
                            if code and name:
                                catalog[code] = {
                                    "symbol": code,
                                    "name": name,
                                    "market": "tw",
                                    "currency": "TWD",
                                    "is_etf": code.startswith("00"),
                                    "exchange": "TPEx",
                                }
            except Exception as exc:
                logger.warning("TPEx OpenData catalog load failed: %s", exc)

        self._tw_catalog = list(catalog.values())
        self._loaded = True
        etf_count = sum(1 for x in self._tw_catalog if x.get("is_etf"))
        logger.info("Loaded TW catalog: %d instruments (%d ETFs)", len(self._tw_catalog), etf_count)

    async def _search_yahoo(self, query: str) -> List[Dict[str, object]]:
        q_enc = urllib.parse.quote(query)
        url = f"https://query1.finance.yahoo.com/v1/finance/search?q={q_enc}&quotesCount=15&newsCount=0"
        out: List[Dict[str, object]] = []
        timeout = aiohttp.ClientTimeout(total=8)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=HEADERS) as resp:
                    if resp.status != 200:
                        return out
                    payload = await resp.json(content_type=None)
                    for row in (payload.get("quotes") or []):
                        raw_sym = str(row.get("symbol") or "").upper().strip()
                        qtype = str(row.get("quoteType") or "").upper()
                        if not raw_sym or qtype not in ("EQUITY", "ETF", "CRYPTOCURRENCY"):
                            continue
                        name = str(row.get("longname") or row.get("shortname") or raw_sym).strip()
                        exch = str(row.get("exchange") or "")

                        if qtype == "CRYPTOCURRENCY" and raw_sym.endswith("-USD"):
                            base = raw_sym[:-4]
                            out.append(
                                {
                                    "symbol": f"{base}USDT",
                                    "name": name.replace(" USD", ""),
                                    "market": "crypto",
                                    "currency": "USD",
                                    "is_etf": False,
                                    "exchange": "Binance",
                                }
                            )
                        elif raw_sym.endswith((".TW", ".TWO")):
                            code = raw_sym.replace(".TWO", "").replace(".TW", "")
                            out.append(
                                {
                                    "symbol": code,
                                    "name": name,
                                    "market": "tw",
                                    "currency": "TWD",
                                    "is_etf": (qtype == "ETF") or code.startswith("00"),
                                    "exchange": "TPEx" if raw_sym.endswith(".TWO") else "TWSE",
                                }
                            )
                        elif "." not in raw_sym and qtype in ("EQUITY", "ETF"):
                            out.append(
                                {
                                    "symbol": raw_sym,
                                    "name": name,
                                    "market": "us",
                                    "currency": "USD",
                                    "is_etf": qtype == "ETF",
                                    "exchange": exch or "US",
                                }
                            )
        except Exception as exc:
            logger.debug("Yahoo symbol search error for %s: %s", query, exc)
        return out

    async def search_symbols(self, query: str, limit: int = 20) -> List[Dict[str, object]]:
        q = (query or "").strip()
        if not q:
            return []
        q_u = q.upper()
        q_l = q.lower()
        want_etf = any(k in q_l for k in ("etf", "00", "債", "高息", "股息", "正2", "反1"))

        want_fx = any(k in q_l for k in ("外匯", "外幣", "匯率", "forex", "fx"))
        local_hits: List[tuple[int, Dict[str, object]]] = []
        # 1. Search built-in US/TW/Crypto/Forex defaults
        for d in DEFAULT_WATCHLIST:
            s_u = d.symbol.upper()
            kw_hit = any(q_l in k.lower() for k in d.keywords)
            if (
                q_u in s_u
                or q_l in d.name.lower()
                or kw_hit
                or (q_l == "etf" and d.is_etf)
                or (want_fx and d.market == "forex")
            ):
                score = 0 if s_u.startswith(q_u) else (1 if (d.is_etf and want_etf) or (d.market == "forex" and want_fx) else 2)
                local_hits.append(
                    (
                        score,
                        {
                            "symbol": s_u,
                            "name": d.name,
                            "market": d.market,
                            "currency": d.currency,
                            "is_etf": d.is_etf,
                            "exchange": (
                                "FX"
                                if d.market == "forex"
                                else ("US" if d.market == "us" else ("TWSE/TPEx" if d.market == "tw" else "Binance"))
                            ),
                        },
                    )
                )

        # 2. Search full TWSE + TPEx Taiwan catalog
        for row in self._tw_catalog:
            sym = str(row["symbol"])
            name = str(row["name"])
            is_etf = bool(row["is_etf"])
            matched = q_u in sym or q_l in name.lower() or (q_l == "etf" and is_etf)
            if not matched:
                continue
            score = 0 if sym.startswith(q_u) else (1 if is_etf and want_etf else 3)
            local_hits.append((score, dict(row)))

        local_hits.sort(key=lambda x: (x[0], 0 if x[1]["is_etf"] else 1, str(x[1]["symbol"])))

        # 3. Search Yahoo Finance globally in parallel
        yahoo_hits = await self._search_yahoo(q)

        # 4. Also suggest direct Binance crypto pair if user enters a short ticker like BNB, AVAX, ADA, SUI
        extra_crypto: List[Dict[str, object]] = []
        if re.match(r"^[A-Z]{2,6}$", q_u) and not any(d.symbol == q_u for d in DEFAULT_WATCHLIST):
            if q_u in ("BNB", "AVAX", "ADA", "SUI", "TON", "LINK", "DOT", "LTC", "ARB", "OP", "PEPE", "SHIB", "NEAR"):
                extra_crypto.append(
                    {
                        "symbol": f"{q_u}USDT",
                        "name": f"{q_u} 加密貨幣",
                        "market": "crypto",
                        "currency": "USD",
                        "is_etf": False,
                        "exchange": "Binance",
                    }
                )

        watched = {(w.symbol.upper(), w.market) for w in settings.get_watchlist()}
        seen = set()
        merged: List[Dict[str, object]] = []

        for item in [h[1] for h in local_hits] + yahoo_hits + extra_crypto:
            key = (str(item["symbol"]).upper(), str(item["market"]))
            if key in seen:
                continue
            seen.add(key)
            entry = dict(item)
            entry["in_watchlist"] = key in watched
            merged.append(entry)
            if len(merged) >= limit:
                break

        return merged


symbol_search = SymbolSearchService()
