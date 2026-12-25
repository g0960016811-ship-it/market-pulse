from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Literal, Optional

import aiohttp

from app.config import WatchItem, settings
from app.models import NewsItem, SentimentType
from app.services.market_hub import hub
from app.services.translator import is_chinese_text, needs_translation, translate_news_items

logger = logging.getLogger(__name__)

RSS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml,application/xml,text/xml,*/*;q=0.8",
}

BULLISH_WORDS = [
    "surge", "soar", "rally", "jump", "gain", "rise", "beat", "record", "high",
    "bull", "bullish", "upgrade", "breakout", "inflow", "etf inflow", "buy", "boost",
    "大漲", "飆漲", "強漲", "創高", "新高", "利多", "看好", "買超", "超預期", "上修",
    "回溫", "突破", "領漲", "反彈", "獲利成長", "營收創高", "激勵", "看多", "湧入",
]

BEARISH_WORDS = [
    "plunge", "drop", "fall", "slide", "crash", "sink", "miss", "downgrade", "cut",
    "bear", "bearish", "outflow", "selloff", "sell-off", "slump", "fear", "risk",
    "tariff", "lawsuit", "probe", "hack", "liquidation", "warning",
    "大跌", "重挫", "急殺", "創低", "新低", "利空", "看壞", "賣超", "不如預期", "下修",
    "跌破", "崩跌", "回檔", "衰退", "風險", "警訊", "看空", "關稅", "流出", "爆倉",
]

TAG_RE = re.compile(r"<[^>]+>")

RELATED_ETF_MAP: Dict[str, List[str]] = {
    "2330": ["0050", "006208", "00830"],
    "2317": ["0050", "00878", "00881"],
    "2454": ["0050", "00881", "00891"],
    "2308": ["0050", "00878"],
    "NVDA": ["SOXX", "SMH", "00757", "00830"],
    "AAPL": ["QQQ", "SPY", "00757"],
    "MSFT": ["QQQ", "SPY", "00757"],
    "TSLA": ["QQQ", "SPY", "00757"],
    "BTCUSDT": ["IBIT"],
    "ETHUSDT": ["IBIT"],
}

BROAD_MARKET_KEYWORDS = [
    "fed", "fomc", "cpi", "pce", "inflation", "rate cut", "rate hike", "interest rate",
    "tariff", "s&p 500", "s&p500", "nasdaq", "dow jones", "wall street", "stock market",
    "broad market", "macro", "recession", "nonfarm", "payroll", "treasury yield",
    "crypto market", "altcoin", "market rally", "market selloff",
    "聯準會", "降息", "升息", "通膨", "利率", "關稅", "大盤", "台股", "加權指數", "外資",
    "美股", "那斯達克", "納斯達克", "標普", "道瓊", "美債殖利率", "經濟數據", "非農",
    "衰退", "幣圈", "加密市場", "匯市", "央行", "全市場",
]

SECTOR_ETF_KEYWORDS: List[tuple[List[str], List[str]]] = [
    (["semiconductor", "chip", "chips", "半導體", "晶片", "費半"], ["SOXX", "00830"]),
    (["treasury", "bond", "yield", "美債", "公債", "殖利率", "債券"], ["TLT", "00679B"]),
    (["gold", "黃金", "金價"], ["GLD"]),
    (["silver", "白銀", "銀價"], ["SLV"]),
    (["high dividend", "高股息", "高息"], ["0056", "00878", "00919"]),
    (["s&p 500", "標普500", "標普"], ["SPY", "VOO"]),
    (["nasdaq", "那斯達克", "納斯達克"], ["QQQ"]),
]

MARKET_BROAD_LABEL = {
    "us": "美股大盤",
    "tw": "台股大盤",
    "crypto": "幣圈大盤",
    "forex": "匯市",
    "macro": "大盤",
}

SENT_LABEL = {
    "bullish": "偏多",
    "bearish": "偏空",
    "neutral": "中性",
}


def enrich_news_item(item: NewsItem, watchlist: List[WatchItem]) -> NewsItem:
    """Detect impacted stocks, ETFs, forex pairs, or broad market and build explicit badge label."""
    combined = f"{item.original_title} {item.title} {item.summary}"
    lower = combined.lower()
    by_sym = {w.symbol.upper(): w for w in watchlist}

    matched = _match_symbols(combined, watchlist)
    # Preserve existing explicit forced symbols
    for s in item.symbols:
        su = s.upper()
        if su not in matched and su in by_sym:
            matched.append(su)

    # Infer sector ETFs
    inferred_etfs: List[str] = []
    for kws, etfs in SECTOR_ETF_KEYWORDS:
        if any(k in lower for k in kws):
            for e in etfs:
                if e not in matched and e not in inferred_etfs:
                    inferred_etfs.append(e)

    # Infer related ETFs from matched stocks/crypto
    for sym in list(matched):
        for rel in RELATED_ETF_MAP.get(sym, []):
            if rel not in matched and rel not in inferred_etfs:
                inferred_etfs.append(rel)

    all_symbols = list(dict.fromkeys(matched + inferred_etfs[:2]))
    is_broad = any(k in lower for k in BROAD_MARKET_KEYWORDS)
    sentiment = _detect_sentiment(combined)
    sent_txt = SENT_LABEL[sentiment]

    def _short_name(sym: str) -> str:
        w = by_sym.get(sym)
        if not w:
            return sym
        if w.is_etf:
            # Show code for TW ETFs (e.g. 0050) and ticker for US ETFs (e.g. SOXX)
            return w.symbol
        return w.name if len(w.name) <= 5 else w.symbol

    broad_txt = MARKET_BROAD_LABEL.get(item.market, "大盤")
    primary_names = [_short_name(s) for s in all_symbols[:2]]

    if all_symbols and is_broad:
        scope: Literal["broad_market", "specific", "mixed"] = "mixed"
        targets = [broad_txt] + primary_names
        label = f"大盤/{primary_names[0]} · {sent_txt}"
    elif all_symbols:
        scope = "specific"
        targets = [_short_name(s) for s in all_symbols[:4]]
        target_str = "/".join(primary_names)
        label = f"{target_str} · {sent_txt}"
    else:
        scope = "broad_market"
        targets = [broad_txt]
        label = f"{broad_txt} · {sent_txt}"

    return item.model_copy(
        update={
            "symbols": all_symbols,
            "sentiment": sentiment,
            "impact_scope": scope,
            "impact_targets": targets,
            "impact_label": label,
        }
    )


def rank_news_for_user(items: List[NewsItem], preferred: Dict[str, float]) -> List[NewsItem]:
    """Rank news so user's frequently clicked symbols (and their related ETFs) float to the top."""
    if not preferred:
        return [
            n.model_copy(update={"personalized": False})
            for n in sorted(items, key=lambda x: (0 if is_chinese_text(x.title) else 1, -x.published_ts))
        ]

    pref_u = {k.upper().strip(): float(v) for k, v in preferred.items() if v and float(v) > 0}
    now_ts = int(time.time())
    scored: List[tuple[int, int, float, int, NewsItem]] = []

    for n in items:
        sym_set = {s.upper() for s in n.symbols}
        direct = sum(w for s, w in pref_u.items() if s in sym_set)
        indirect = 0.0
        if direct == 0:
            for ps, w in pref_u.items():
                rels = RELATED_ETF_MAP.get(ps, [])
                if any(r in sym_set for r in rels):
                    indirect += 0.5 * w

        if direct > 0:
            tier = 2
            affinity = direct
            is_pers = True
        elif indirect > 0:
            tier = 1
            affinity = indirect
            is_pers = True
        else:
            tier = 0
            affinity = 0.0
            is_pers = False

        # Freshness guard: very old articles (>72h) drop one priority tier
        if tier > 0 and n.published_ts > 0 and (now_ts - n.published_ts) > 72 * 3600:
            tier -= 1

        zh_flag = 1 if is_chinese_text(n.title) else 0
        scored.append((tier, zh_flag, affinity, n.published_ts, n.model_copy(update={"personalized": is_pers})))

    scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    return [x[4] for x in scored]


def _clean_text(raw: str) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    cleaned = TAG_RE.sub(" ", unescaped)
    return re.sub(r"\s+", " ", cleaned).strip()


def _detect_sentiment(text: str) -> SentimentType:
    lower = text.lower()
    bull = sum(1 for w in BULLISH_WORDS if w in lower)
    bear = sum(1 for w in BEARISH_WORDS if w in lower)
    if bull > bear:
        return "bullish"
    if bear > bull:
        return "bearish"
    return "neutral"


def _parse_pub_time(raw: str) -> tuple[int, str]:
    if not raw:
        now = datetime.now(timezone.utc)
        return int(now.timestamp()), now.isoformat()
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp()), dt.astimezone(timezone.utc).isoformat()
    except Exception:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp()), dt.astimezone(timezone.utc).isoformat()
        except Exception:
            now = datetime.now(timezone.utc)
            return int(now.timestamp()), now.isoformat()


def _match_symbols(text: str, watchlist: List[WatchItem]) -> List[str]:
    upper = text.upper()
    matched: List[str] = []
    for item in watchlist:
        for kw in item.keywords:
            if not kw:
                continue
            kw_u = kw.upper()
            if kw_u.isascii() and len(kw_u) <= 5:
                # Word boundary match for short ASCII tickers (avoid NVDA/BTC matching random words)
                if re.search(rf"(?<![A-Z0-9]){re.escape(kw_u)}(?![A-Z0-9])", upper):
                    matched.append(item.symbol)
                    break
            else:
                if kw_u in upper:
                    matched.append(item.symbol)
                    break
    return list(dict.fromkeys(matched))


def _make_id(title: str, url: str) -> str:
    return hashlib.sha1(f"{title}|{url}".encode("utf-8", errors="ignore")).hexdigest()[:12]


def _parse_rss_xml(
    xml_text: str,
    default_source: str,
    default_market: Literal["crypto", "us", "tw", "forex", "macro"],
    watchlist: List[WatchItem],
    force_symbol: Optional[str] = None,
    limit: int = 15,
) -> List[NewsItem]:
    items: List[NewsItem] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items

    for node in root.findall(".//item")[:limit]:
        title = _clean_text(node.findtext("title") or "")
        link = (node.findtext("link") or "").strip()
        desc = _clean_text(node.findtext("description") or "")
        pub_raw = (node.findtext("pubDate") or "").strip()
        source_el = node.find("source")
        src = _clean_text(source_el.text) if source_el is not None and source_el.text else default_source
        if not title or not link:
            continue
        ts, iso = _parse_pub_time(pub_raw)
        combined = f"{title} {desc}"
        symbols = _match_symbols(combined, watchlist)
        if force_symbol and force_symbol not in symbols:
            symbols.insert(0, force_symbol)
        # Keep summary concise
        summary = desc[:160] + ("…" if len(desc) > 160 else "")
        items.append(
            NewsItem(
                id=_make_id(title, link),
                title=title,
                summary=summary if summary != title else "",
                url=link,
                source=src,
                market=default_market,
                symbols=symbols,
                published_at=iso,
                published_ts=ts,
                sentiment=_detect_sentiment(combined),
            )
        )
    return items


async def _fetch_rss(
    session: aiohttp.ClientSession,
    url: str,
    source: str,
    market: Literal["crypto", "us", "tw", "forex", "macro"],
    watchlist: List[WatchItem],
    force_symbol: Optional[str] = None,
    limit: int = 12,
) -> List[NewsItem]:
    try:
        async with session.get(url, headers=RSS_HEADERS, ssl=False) as resp:
            if resp.status != 200:
                return []
            text = await resp.text(errors="replace")
            return _parse_rss_xml(text, source, market, watchlist, force_symbol=force_symbol, limit=limit)
    except Exception as exc:
        logger.debug("RSS fetch error (%s): %s", url, exc)
        return []


async def _fetch_finnhub_company_news(
    session: aiohttp.ClientSession,
    symbol: str,
    api_key: str,
    watchlist: List[WatchItem],
    limit: int = 10,
) -> List[NewsItem]:
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=5)
    url = (
        f"https://finnhub.io/api/v1/company-news"
        f"?symbol={urllib.parse.quote(symbol)}&from={start.isoformat()}&to={today.isoformat()}&token={api_key}"
    )
    out: List[NewsItem] = []
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                return out
            rows = await resp.json()
            for row in rows[:limit]:
                title = _clean_text(str(row.get("headline") or ""))
                link = str(row.get("url") or "").strip()
                summary = _clean_text(str(row.get("summary") or ""))[:160]
                src = str(row.get("source") or "Finnhub")
                ts = int(row.get("datetime") or time.time())
                iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                if not title or not link:
                    continue
                syms = _match_symbols(f"{title} {summary}", watchlist)
                if symbol not in syms:
                    syms.insert(0, symbol)
                out.append(
                    NewsItem(
                        id=_make_id(title, link),
                        title=title,
                        summary=summary,
                        url=link,
                        source=src,
                        market="us",
                        symbols=syms,
                        published_at=iso,
                        published_ts=ts,
                        sentiment=_detect_sentiment(f"{title} {summary}"),
                    )
                )
    except Exception as exc:
        logger.debug("Finnhub news error for %s: %s", symbol, exc)
    return out


def _dedupe_and_sort(items: List[NewsItem], max_items: int = 80) -> List[NewsItem]:
    seen_titles = set()
    seen_urls = set()
    unique: List[NewsItem] = []
    for item in sorted(items, key=lambda x: x.published_ts, reverse=True):
        norm_title = re.sub(r"\s+", "", item.title.lower())[:38]
        if norm_title in seen_titles or item.url in seen_urls:
            continue
        seen_titles.add(norm_title)
        seen_urls.add(item.url)
        unique.append(item)
        if len(unique) >= max_items:
            break
    return unique


async def fetch_symbol_news(item: WatchItem, limit: int = 8) -> List[NewsItem]:
    watchlist = settings.get_watchlist()
    cached = [n for n in hub.news if item.symbol.upper() in [s.upper() for s in n.symbols]]
    timeout = aiohttp.ClientTimeout(total=10)
    fetched: List[NewsItem] = []
    async with aiohttp.ClientSession(timeout=timeout) as session:
        tasks = []
        if item.market == "us":
            # Primary: native Traditional Chinese Google News
            q1 = urllib.parse.quote(f"{item.name} {item.symbol}")
            tasks.append(
                _fetch_rss(
                    session,
                    f"https://news.google.com/rss/search?q={q1}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
                    "Google 新聞",
                    "us",
                    watchlist,
                    force_symbol=item.symbol,
                    limit=limit,
                )
            )
            q2 = urllib.parse.quote(f"{item.name} 美股")
            tasks.append(
                _fetch_rss(
                    session,
                    f"https://news.google.com/rss/search?q={q2}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
                    "Google 新聞",
                    "us",
                    watchlist,
                    force_symbol=item.symbol,
                    limit=6,
                )
            )
            # Secondary supplement (auto-translated)
            if settings.finnhub_api_key:
                tasks.append(
                    _fetch_finnhub_company_news(session, item.symbol, settings.finnhub_api_key, watchlist, limit=4)
                )
            y_url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(item.symbol)}&region=US&lang=en-US"
            tasks.append(_fetch_rss(session, y_url, "Yahoo Finance", "us", watchlist, force_symbol=item.symbol, limit=4))
        elif item.market == "tw":
            q = urllib.parse.quote(f"{item.name} {item.symbol} 股價")
            g_url = f"https://news.google.com/rss/search?q={q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
            tasks.append(_fetch_rss(session, g_url, "Google 新聞", "tw", watchlist, force_symbol=item.symbol, limit=limit))
        elif item.market == "forex":
            base_kw = item.name.replace("/台幣", "").replace("/美元", "")
            q = urllib.parse.quote(f"{base_kw} 匯率 OR 外匯 OR 央行")
            g_url = f"https://news.google.com/rss/search?q={q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
            tasks.append(_fetch_rss(session, g_url, "Google 新聞", "forex", watchlist, force_symbol=item.symbol, limit=limit))
        else:
            base = item.symbol.replace("USDT", "").replace("USDC", "").replace("BUSD", "")
            # Primary: native Traditional Chinese crypto news
            q_zh = urllib.parse.quote(f"{item.name} OR {base} 加密貨幣")
            tasks.append(
                _fetch_rss(
                    session,
                    f"https://news.google.com/rss/search?q={q_zh}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
                    "Google 新聞",
                    "crypto",
                    watchlist,
                    force_symbol=item.symbol,
                    limit=limit,
                )
            )
            # Secondary English supplement (auto-translated)
            q_en = urllib.parse.quote(f"{base} crypto price")
            tasks.append(
                _fetch_rss(
                    session,
                    f"https://news.google.com/rss/search?q={q_en}&hl=en-US&gl=US&ceid=US:en",
                    "Google News",
                    "crypto",
                    watchlist,
                    force_symbol=item.symbol,
                    limit=3,
                )
            )

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, list):
                fetched.extend(r)

        # Only fetch English Yahoo .TW fallback if Chinese TW results are sparse
        if item.market == "tw" and len([x for x in fetched if is_chinese_text(x.title)]) < 3:
            y_url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={item.symbol}.TW&region=US&lang=en-US"
            extra = await _fetch_rss(session, y_url, "Yahoo Finance", "tw", watchlist, force_symbol=item.symbol, limit=4)
            fetched.extend(extra)

    combined = _dedupe_and_sort(fetched + cached, max_items=limit + 6)
    translated = await translate_news_items(combined)
    enriched = [enrich_news_item(n, watchlist) for n in translated]
    # Keep Chinese & successfully translated headlines strictly ahead of any untranslated English fallback
    enriched.sort(key=lambda n: (1 if needs_translation(n.title) else 0, -n.published_ts))
    return enriched[:limit]


class NewsFeedService:
    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None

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

    async def refresh_once(self) -> int:
        watchlist = settings.get_watchlist()
        feeds = [
            # TW Market News (native zh-TW)
            (
                "https://tw.stock.yahoo.com/rss?category=tw-market",
                "Yahoo 奇摩股市",
                "tw",
                None,
                14,
            ),
            (
                "https://news.google.com/rss/search?q=" + urllib.parse.quote("台股 台積電 鴻海 ETF 高股息") + "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
                "Google 新聞",
                "tw",
                None,
                14,
            ),
            # US Market News (native zh-TW primary)
            (
                "https://tw.stock.yahoo.com/rss?category=intl-markets",
                "Yahoo 奇摩美股",
                "us",
                None,
                14,
            ),
            (
                "https://news.google.com/rss/search?q=" + urllib.parse.quote("美股 輝達 蘋果 特斯拉 聯準會 那斯達克") + "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
                "Google 新聞",
                "us",
                None,
                14,
            ),
            # Crypto News (native zh-TW primary)
            (
                "https://news.google.com/rss/search?q=" + urllib.parse.quote("比特幣 以太幣 加密貨幣 虛擬貨幣") + "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
                "Google 新聞",
                "crypto",
                None,
                12,
            ),
            (
                "https://news.google.com/rss/search?q=" + urllib.parse.quote("動區 OR 鏈新聞 OR 區塊客 比特幣") + "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
                "Google 新聞",
                "crypto",
                None,
                10,
            ),
            # Forex / FX News (native zh-TW)
            (
                "https://news.google.com/rss/search?q=" + urllib.parse.quote("外匯 美元 日圓 歐元 新台幣 匯率 央行") + "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
                "Google 新聞",
                "forex",
                None,
                12,
            ),
            # Foreign supplements (smaller limit, auto-translated)
            (
                "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA,AAPL,TSLA,MSFT,QQQ,SPY&region=US&lang=en-US",
                "Yahoo Finance",
                "us",
                None,
                8,
            ),
            ("https://www.coindesk.com/arc/outboundfeeds/rss/", "CoinDesk", "crypto", None, 6),
            ("https://cointelegraph.com/rss", "CoinTelegraph", "crypto", None, 6),
        ]
        timeout = aiohttp.ClientTimeout(total=12)
        all_items: List[NewsItem] = []
        async with aiohttp.ClientSession(timeout=timeout) as session:
            tasks = [
                _fetch_rss(session, url, src, mkt, watchlist, force_symbol=sym, limit=lim)  # type: ignore[arg-type]
                for url, src, mkt, sym, lim in feeds
            ]
            if settings.finnhub_api_key:
                tasks.append(
                    _fetch_finnhub_company_news(session, "NVDA", settings.finnhub_api_key, watchlist, limit=4)
                )
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for r in results:
                if isinstance(r, list):
                    all_items.extend(r)

        deduped = _dedupe_and_sort(all_items, max_items=110)
        if deduped:
            translated = await translate_news_items(deduped)
            enriched = [enrich_news_item(n, watchlist) for n in translated]
            # Prioritize Traditional Chinese / translated items over any untranslated fallback
            enriched.sort(key=lambda n: (1 if needs_translation(n.title) else 0, -n.published_ts))
            hub.set_news(enriched)
            hub.set_feed_status("news", f"live ({len(enriched)} 則)")
            return len(enriched)
        hub.set_feed_status("news", "degraded")
        return 0

    async def _run(self) -> None:
        while True:
            try:
                await self.refresh_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("News refresh error: %s", exc)
                hub.set_feed_status("news", "degraded")
            await asyncio.sleep(120.0)


news_feed = NewsFeedService()
