from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from typing import AsyncIterator, List, Optional

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import STATIC_DIR, get_lan_ips, settings
from app.models import AddWatchlistRequest, Candle, UpdateSettingsRequest
from app.services.analysis import generate_analysis_report
from app.services.crypto_feed import crypto_feed, fetch_crypto_candles
from app.services.forecast_learner import forecast_learner
from app.services.fx_feed import fetch_fx_candles, fx_feed
from app.services.market_hub import hub
from app.services.news_feed import _dedupe_and_sort, fetch_symbol_news, news_feed, rank_news_for_user
from app.services.symbol_search import symbol_search
from app.services.tw_feed import fetch_tw_candles, tw_feed
from app.services.us_feed import fetch_us_candles, us_feed

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("marketpulse")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    logger.info("Starting MarketPulse feeds...")
    await hub.start()
    await crypto_feed.start()
    await us_feed.start()
    await tw_feed.start()
    await fx_feed.start()
    await news_feed.start()
    await forecast_learner.start()
    await symbol_search.start()
    try:
        yield
    finally:
        logger.info("Stopping MarketPulse feeds...")
        await symbol_search.stop()
        await forecast_learner.stop()
        await news_feed.stop()
        await fx_feed.stop()
        await tw_feed.stop()
        await us_feed.stop()
        await crypto_feed.stop()
        await hub.stop()


APP_VERSION = "1.2.0"
RELEASE_NOTES = "極速秒開快取優化、修復 AI 預測 K 線與全中文白話介面！"

app = FastAPI(title="MarketPulse 脈動行情", version=APP_VERSION, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=500)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={"Cache-Control": "public, max-age=30, stale-while-revalidate=86400"},
    )


@app.get("/api/version")
async def app_version() -> dict:
    return {
        "version": APP_VERSION,
        "notes": RELEASE_NOTES,
    }


@app.get("/manifest.json")
async def manifest() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "manifest.json"), media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "sw.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/icon.svg")
async def icon() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "icon.svg"), media_type="image/svg+xml")


@app.get("/icon-180.png")
async def icon_180() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "icon-180.png"), media_type="image/png")


@app.get("/icon-192.png")
async def icon_192() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "icon-192.png"), media_type="image/png")


@app.get("/icon-512.png")
async def icon_512() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "icon-512.png"), media_type="image/png")


@app.get("/icon-512-maskable.png")
async def icon_512_maskable() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "icon-512-maskable.png"), media_type="image/png")


@app.websocket("/ws/stream")
async def ws_stream(ws: WebSocket) -> None:
    await hub.connect(ws)
    try:
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        await hub.disconnect(ws)
    except Exception:
        await hub.disconnect(ws)


@app.get("/api/health")
async def health() -> dict:
    return {
        "status": "ok",
        "app_version": APP_VERSION,
        "release_notes": RELEASE_NOTES,
        "feed_status": dict(hub.feed_status),
        "quote_count": len(hub.quotes),
        "news_count": len(hub.news),
        "ws_clients": hub.client_count(),
        "lan_urls": [f"http://{ip}:{settings.port}" for ip in get_lan_ips()],
        "gemini_enabled": bool(settings.gemini_api_key),
    }


@app.get("/api/snapshot")
async def snapshot() -> dict:
    payload = hub.build_snapshot_payload()
    payload["app_version"] = APP_VERSION
    payload["release_notes"] = RELEASE_NOTES
    return payload


@app.get("/api/search")
async def search_market_symbols(
    q: str = Query("", min_length=1),
    limit: int = Query(20, ge=1, le=40),
) -> dict:
    items = await symbol_search.search_symbols(q, limit=limit)
    return {"query": q, "items": items}


@app.post("/api/watchlist")
async def add_watchlist(body: AddWatchlistRequest) -> dict:
    try:
        item = settings.add_watch_item(body.symbol, body.market, body.name, is_etf=body.is_etf)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if item.market == "crypto":
        crypto_feed.trigger_resubscribe()
    elif item.market == "us":
        us_feed.reload()
    elif item.market == "tw":
        tw_feed.reload()
    elif item.market == "forex":
        fx_feed.reload()

    await hub.broadcast_json(
        {
            "type": "watchlist_update",
            "watchlist": [w.model_dump() for w in settings.get_watchlist()],
        }
    )
    return {"item": item.model_dump(), "watchlist": [w.model_dump() for w in settings.get_watchlist()]}


@app.delete("/api/watchlist/{symbol}")
async def delete_watchlist(symbol: str) -> dict:
    removed = settings.remove_watch_item(symbol)
    if not removed:
        raise HTTPException(status_code=404, detail=f"找不到標的：{symbol}")
    hub.remove_quote(symbol)
    crypto_feed.trigger_resubscribe()
    us_feed.reload()
    tw_feed.reload()
    fx_feed.reload()
    watchlist = [w.model_dump() for w in settings.get_watchlist()]
    await hub.broadcast_json({"type": "watchlist_update", "watchlist": watchlist})
    return {"removed": symbol.upper(), "watchlist": watchlist}


async def _fetch_candles_for(symbol: str, interval: str = "1h") -> List[Candle]:
    sym = symbol.upper().strip()
    item = settings.get_watch_item(sym)
    if item:
        market = item.market
    elif sym.endswith(("USDT", "USDC", "BUSD")):
        market = "crypto"
    elif re.match(r"^[A-Z]{6}$", sym) and sym.endswith(("TWD", "USD")):
        market = "forex"
    elif re.match(r"^\d{4,6}[A-Z]?$", sym):
        market = "tw"
    else:
        market = "us"

    if market == "crypto":
        return await fetch_crypto_candles(sym, interval=interval)
    if market == "forex":
        return await fetch_fx_candles(sym, interval=interval)
    if market == "tw":
        return await fetch_tw_candles(sym, interval=interval)
    return await fetch_us_candles(sym, interval=interval)


@app.get("/api/candles/{symbol}")
async def get_candles(
    symbol: str,
    interval: str = Query("1h", pattern="^(15m|1h|1d)$"),
) -> dict:
    candles = await _fetch_candles_for(symbol, interval=interval)
    return {
        "symbol": symbol.upper(),
        "interval": interval,
        "candles": [c.model_dump() for c in candles],
    }


@app.get("/api/news")
async def get_news(
    market: str = Query("all", pattern="^(all|us|tw|crypto|forex)$"),
    symbol: Optional[str] = Query(None),
    preferred: Optional[str] = Query(None),
    refresh: bool = Query(False),
) -> dict:
    if refresh or not hub.news:
        await news_feed.refresh_once()

    if symbol:
        item = settings.get_watch_item(symbol)
        if item:
            items = await fetch_symbol_news(item, limit=12)
            return {"market": item.market, "symbol": item.symbol, "items": [n.model_dump() for n in items]}
        sym_u = symbol.upper().strip()
        items = [n for n in hub.news if sym_u in [s.upper() for s in n.symbols]]
        return {"market": market, "symbol": sym_u, "items": [n.model_dump() for n in items]}

    pref_map: dict[str, float] = {}
    if preferred:
        for token in preferred.split(","):
            token = token.strip()
            if not token:
                continue
            if ":" in token:
                k, v = token.split(":", 1)
                try:
                    val = float(v)
                    if val > 0:
                        pref_map[k.upper().strip()] = val
                except ValueError:
                    pass
            else:
                pref_map[token.upper().strip()] = 1.0

    pool = list(hub.news) if market == "all" else [n for n in hub.news if n.market == market]

    # On-demand fetch for user's top 2 preferred symbols if hub.news lacks enough articles
    if pref_map:
        top_syms = [k for k, _ in sorted(pref_map.items(), key=lambda x: x[1], reverse=True)][:2]
        fetch_tasks = []
        for ps in top_syms:
            w = settings.get_watch_item(ps)
            if not w:
                continue
            if market != "all" and w.market != market:
                continue
            existing_cnt = sum(1 for n in pool if ps in [s.upper() for s in n.symbols])
            if existing_cnt < 2:
                fetch_tasks.append(fetch_symbol_news(w, limit=5))
        if fetch_tasks:
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*fetch_tasks, return_exceptions=True),
                    timeout=4.0,
                )
                extra = []
                for r in results:
                    if isinstance(r, list):
                        extra.extend(r)
                if extra:
                    pool = _dedupe_and_sort(pool + extra, max_items=110)
            except asyncio.TimeoutError:
                pass

    ranked = rank_news_for_user(pool, pref_map)
    return {"market": market, "items": [n.model_dump() for n in ranked]}


@app.post("/api/refresh")
async def force_refresh() -> dict:
    us_feed.reload()
    tw_feed.reload()
    fx_feed.reload()
    asyncio.create_task(news_feed.refresh_once())
    return {"status": "refreshed"}


@app.get("/api/analysis/{symbol}")
async def get_analysis(
    symbol: str,
    interval: str = Query("1h", pattern="^(15m|1h|1d)$"),
    force: bool = Query(False),
) -> dict:
    sym = symbol.upper().strip()
    item = settings.get_watch_item(sym)
    if not item:
        raise HTTPException(status_code=404, detail=f"自選清單中找不到標的：{sym}")

    quote = hub.get_quote(sym)
    candles, related_news = await asyncio.gather(
        _fetch_candles_for(sym, interval=interval),
        fetch_symbol_news(item, limit=8),
    )
    report = await generate_analysis_report(
        item,
        quote,
        candles,
        related_news,
        force=force,
        interval=interval,
    )
    return report.model_dump()


@app.get("/api/learning/{symbol}")
async def get_learning(
    symbol: str,
    interval: str = Query("1h", pattern="^(15m|1h|1d)$"),
) -> dict:
    return forecast_learner.get_learning_details(symbol, interval=interval)


@app.get("/api/fx")
async def get_fx() -> dict:
    return hub.fx.model_dump()


@app.get("/api/convert")
async def convert_currency(
    amount: float = Query(1.0, gt=0),
    from_code: str = Query("BTC", alias="from"),
    to_code: str = Query("TWD", alias="to"),
) -> dict:
    try:
        return hub.convert_amount(amount, from_code, to_code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/settings")
async def get_settings() -> dict:
    data = settings.get_public_settings()
    data["feed_status"] = dict(hub.feed_status)
    return data


@app.post("/api/settings")
async def update_settings(body: UpdateSettingsRequest) -> dict:
    updated = settings.update_keys(
        finnhub_api_key=body.finnhub_api_key,
        gemini_api_key=body.gemini_api_key,
        fugle_api_key=body.fugle_api_key,
        gemini_model=body.gemini_model,
    )
    hub.clear_analysis_cache()
    us_feed.reload()
    tw_feed.reload()
    updated["feed_status"] = dict(hub.feed_status)
    return updated
