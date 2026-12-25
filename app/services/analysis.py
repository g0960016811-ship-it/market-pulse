from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np

from app.config import WatchItem, settings
from app.models import AnalysisReport, Candle, ForecastPoint, LearningStats, NewsItem, Quote, TechnicalSummary
from app.services.forecast_learner import forecast_learner
from app.services.market_hub import hub
from app.services.translator import is_chinese_text

logger = logging.getLogger(__name__)


def _ema(values: np.ndarray, period: int) -> np.ndarray:
    if len(values) == 0:
        return values
    alpha = 2.0 / (period + 1.0)
    out = np.empty_like(values, dtype=float)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def _rsi(closes: np.ndarray, period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return float(100.0 - (100.0 / (1.0 + rs)))


def _probabilities_from_score(score: int) -> Tuple[int, int, int]:
    """Map composite score [-100, 100] into (bull_prob, neutral_prob, bear_prob) summing to 100."""
    clamped = max(-100, min(100, score))
    # Smooth probability distribution centered on neutral when score is near 0
    bull_raw = 30.0 + clamped * 0.40
    bear_raw = 30.0 - clamped * 0.40
    bull = int(round(max(8.0, min(82.0, bull_raw))))
    bear = int(round(max(8.0, min(82.0, bear_raw))))
    neutral = 100 - bull - bear
    if neutral < 10:
        deficit = 10 - neutral
        if bull >= bear:
            bull -= deficit
        else:
            bear -= deficit
        neutral = 10
    # Final safety guard
    total = bull + neutral + bear
    if total != 100:
        neutral += 100 - total
    return bull, neutral, bear


def compute_technical_summary(candles: List[Candle], interval: str = "1h") -> TechnicalSummary:
    if len(candles) < 15:
        price = candles[-1].close if candles else 0.0
        return TechnicalSummary(
            interval=interval,
            ema5=price,
            ema20=price,
            sma60=price,
            bb_upper=price,
            bb_lower=price,
            support=price,
            resistance=price,
            signals=["近期走勢圖還在補資料中，先顯示目前即時報價"],
        )

    closes = np.array([c.close for c in candles], dtype=float)
    highs = np.array([c.high for c in candles], dtype=float)
    lows = np.array([c.low for c in candles], dtype=float)
    vols = np.array([c.volume for c in candles], dtype=float)
    last_close = float(closes[-1])

    rsi14 = _rsi(closes, 14)

    ema12 = _ema(closes, 12)
    ema26 = _ema(closes, 26)
    macd_line = ema12 - ema26
    signal_line = _ema(macd_line, 9)
    hist_line = macd_line - signal_line
    macd_val = float(macd_line[-1])
    macd_sig = float(signal_line[-1])
    macd_hist = float(hist_line[-1])
    prev_hist = float(hist_line[-2]) if len(hist_line) >= 2 else macd_hist

    ema5 = float(_ema(closes, 5)[-1])
    ema20 = float(_ema(closes, 20)[-1])
    sma60 = float(np.mean(closes[-60:])) if len(closes) >= 60 else float(np.mean(closes))

    bb_window = closes[-20:] if len(closes) >= 20 else closes
    bb_mid = float(np.mean(bb_window))
    bb_std = float(np.std(bb_window))
    bb_upper = bb_mid + 2.0 * bb_std
    bb_lower = bb_mid - 2.0 * bb_std

    recent_vol = float(np.mean(vols[-5:])) if len(vols) >= 5 else float(vols[-1])
    base_vol = float(np.mean(vols[-20:])) if len(vols) >= 20 else float(np.mean(vols))
    vol_ratio = (recent_vol / base_vol) if base_vol > 0 else 1.0

    lookback = min(20, len(candles))
    support = float(np.min(lows[-lookback:]))
    resistance = float(np.max(highs[-lookback:]))

    # Score aggregation [-100, +100]
    score = 0
    signals: List[str] = []

    # 1. Trend (short vs recent average cost)
    if last_close > ema20 and ema5 > ema20:
        score += 22
        signals.append("最近成交價比過去一陣子的平均價高，買氣比較旺")
    elif last_close < ema20 and ema5 < ema20:
        score -= 22
        signals.append("最近成交價比過去一陣子的平均價低，賣的人稍微多一點")
    else:
        signals.append("價格一直在最近平均價附近來回晃，大家還在觀望")

    if last_close > sma60:
        score += 12
    else:
        score -= 12

    # 2. Buy/sell heat (RSI)
    if rsi14 >= 72:
        score -= 10
        signals.append("這陣子漲太快、有點熱過頭了，要小心有人先賣出賺差價")
    elif rsi14 >= 55:
        score += 16
        signals.append("想買的人明顯比想賣的人多，走勢算穩")
    elif rsi14 <= 28:
        score += 10
        signals.append("這陣子跌蠻深了，隨時可能出現小反彈")
    elif rsi14 <= 45:
        score -= 16
        signals.append("想賣的人比較多，價格暫時比較難往上衝")
    else:
        signals.append("想買跟想賣的人差不多，氣氛平平的")

    # 3. Momentum push (MACD)
    if macd_hist > 0 and macd_hist >= prev_hist:
        score += 22
        signals.append("往上推的力量正在變強，氣勢不錯")
    elif macd_hist > 0:
        score += 8
        signals.append("整體還是偏往上，但衝刺速度有稍微慢下來")
    elif macd_hist < 0 and macd_hist <= prev_hist:
        score -= 22
        signals.append("往下掉的力量還在變大，先別急著搶便宜")
    else:
        score -= 8
        signals.append("往下掉的力量正在變小，有機會慢慢止跌")

    # 4. Price range band position (Bollinger)
    if last_close >= bb_upper:
        score -= 5
        signals.append("已經漲到最近波動的偏高位置，容易上下震一下")
    elif last_close <= bb_lower:
        score += 5
        signals.append("已經跌到最近波動的偏低位置，可以看看會不會止跌")

    # 5. Volume anomaly confirmation
    if vol_ratio >= 1.5:
        delta_pct = (closes[-1] - closes[-2]) / closes[-2] if len(closes) >= 2 and closes[-2] > 0 else 0
        if delta_pct > 0:
            score += 10
            signals.append(f"最近成交人數變多（約平常 {vol_ratio:.1f} 倍），大家都在買")
        elif delta_pct < 0:
            score -= 10
            signals.append(f"最近成交人數變多（約平常 {vol_ratio:.1f} 倍），但賣出來的人比較多")
        else:
            signals.append(f"最近成交人數變多（約平常 {vol_ratio:.1f} 倍），討論度變高")

    score = int(max(-100, min(100, score)))
    if score >= 25:
        bias = "偏多"
    elif score <= -25:
        bias = "偏空"
    else:
        bias = "中性震盪"

    confidence = min(85, max(42, 48 + abs(score) // 2))

    return TechnicalSummary(
        interval=interval,
        rsi14=round(rsi14, 1),
        macd=round(macd_val, 4),
        macd_signal=round(macd_sig, 4),
        macd_hist=round(macd_hist, 4),
        ema5=round(ema5, 4),
        ema20=round(ema20, 4),
        sma60=round(sma60, 4),
        bb_upper=round(bb_upper, 4),
        bb_lower=round(bb_lower, 4),
        volume_ratio=round(vol_ratio, 2),
        support=round(support, 4),
        resistance=round(resistance, 4),
        score=score,
        bias=bias,
        confidence=confidence,
        signals=signals[:5],
    )


def _fmt_price(val: float, market: str) -> str:
    if market == "forex":
        return f"{val:,.4f}" if val < 2 else (f"{val:,.3f}" if val < 20 else f"{val:,.2f}")
    if market == "tw":
        return f"{val:,.4f}" if val < 2 else f"{val:,.2f}"
    if val >= 1000:
        return f"{val:,.2f}"
    if val >= 1:
        return f"{val:,.3f}"
    return f"{val:,.5f}"


def build_forecast_series(
    candles: List[Candle],
    tech: TechnicalSummary,
    bull_prob: int,
    bear_prob: int,
    interval: str = "1h",
    market: str = "crypto",
) -> List[ForecastPoint]:
    """Build a short-term projected trend line + volatility cone anchored at the latest candle close."""
    if len(candles) < 5:
        return []

    last = candles[-1]
    last_close = float(last.close)
    if last_close <= 0:
        return []

    horizon_map = {
        "15m": (900, 10),
        "1h": (3600, 12),
        "1d": (86400, 7),
    }
    step_sec, steps = horizon_map.get(interval, (3600, 12))

    # Estimate per-bar volatility from recent log returns (fallback to candle range)
    closes = np.array([c.close for c in candles[-21:] if c.close > 0], dtype=float)
    if len(closes) >= 6:
        log_rets = np.diff(np.log(closes))
        sigma = float(np.std(log_rets))
    else:
        ranges = [(c.high - c.low) / c.close for c in candles[-10:] if c.close > 0]
        sigma = float(np.mean(ranges)) * 0.5 if ranges else 0.008
    sigma = max(0.0015, min(0.045, sigma))

    prob_bias = (bull_prob - bear_prob) / 100.0
    score_bias = tech.score / 100.0
    combined_bias = 0.5 * prob_bias + 0.5 * score_bias
    drift = combined_bias * sigma * 0.45

    # Mild mean-reversion pull toward EMA20 when RSI is extreme
    if (tech.rsi14 > 74 or tech.rsi14 < 26) and tech.ema20 > 0:
        pull = (tech.ema20 - last_close) / last_close
        drift += pull * 0.04

    decimals = 4 if last_close < 10 else 2

    def _r(val: float) -> float:
        return round(float(val), decimals)

    points: List[ForecastPoint] = [
        ForecastPoint(
            time=int(last.time),
            price=_r(last_close),
            upper=_r(last_close),
            lower=_r(last_close),
        )
    ]

    cur_ts = int(last.time)
    skip_weekends = interval == "1d" and market in ("us", "tw")
    for k in range(1, steps + 1):
        cur_ts += step_sec
        if skip_weekends:
            dt = datetime.fromtimestamp(cur_ts, tz=timezone.utc)
            while dt.weekday() >= 5:
                cur_ts += 86400
                dt = datetime.fromtimestamp(cur_ts, tz=timezone.utc)

        proj = max(last_close * 0.02, last_close * (1.0 + drift * (k ** 0.82)))
        band = last_close * sigma * (k ** 0.5) * 0.85
        upper = proj + band
        lower = max(last_close * 0.01, proj - band)

        proj_r = _r(proj)
        upper_r = max(proj_r, _r(upper))
        lower_r = min(proj_r, _r(lower))
        points.append(
            ForecastPoint(
                time=cur_ts,
                price=proj_r,
                upper=upper_r,
                lower=lower_r,
            )
        )

    return points


def _plain_source(src: str) -> str:
    return {
        "Yahoo Finance": "Yahoo 財經",
        "Google News": "Google 新聞",
        "CoinTelegraph": "幣圈外媒",
        "CoinDesk": "CoinDesk 幣媒",
    }.get(src, src)


def _fmt_plain_price(val: float, currency: str, market: str) -> str:
    sym = "NT$" if currency == "TWD" else ("$" if currency == "USD" else f"{currency} ")
    if market == "forex" or val < 2:
        return f"{sym}{val:,.4f}"
    if val >= 1000:
        return f"{sym}{val:,.0f}" if currency == "TWD" else f"{sym}{val:,.2f}"
    return f"{sym}{val:,.2f}"


def build_quant_report(
    item: WatchItem,
    quote: Optional[Quote],
    tech: TechnicalSummary,
    related_news: List[NewsItem],
    candles: Optional[List[Candle]] = None,
) -> AnalysisReport:
    now_iso = datetime.now(timezone.utc).isoformat()
    pct = quote.change_pct if quote else 0.0
    price = quote.price if quote else 0.0
    currency = quote.currency if quote else item.currency

    if pct > 0.15:
        move_word = f"漲了 {pct:.2f}%"
    elif pct < -0.15:
        move_word = f"跌了 {abs(pct):.2f}%"
    else:
        move_word = "幾乎持平"

    bull_prob, neutral_prob, bear_prob = _probabilities_from_score(tech.score)
    zh_news = [n for n in related_news if is_chinese_text(n.title)]
    display_news = zh_news if zh_news else related_news
    bull_news = [n for n in display_news if n.sentiment == "bullish"]
    bear_news = [n for n in display_news if n.sentiment == "bearish"]

    if tech.bias == "偏多":
        plain_headline_tail = "目前買的人比賣的人多，走勢偏向上"
        plain_bias_short = "偏往上"
    elif tech.bias == "偏空":
        plain_headline_tail = "目前想賣的人較多，走勢偏往下"
        plain_bias_short = "偏往下"
    else:
        plain_headline_tail = "暫時在原地整理，先看氣氛怎麼變"
        plain_bias_short = "原地整理"

    if abs(pct) >= 3.0:
        headline = f"{item.name}今天{move_word}（波動比平常大），{plain_headline_tail}"
    else:
        headline = f"{item.name}今天{move_word}，{plain_headline_tail}"

    reasons: List[str] = []
    if display_news:
        top = display_news[0]
        sent_label = "算好消息" if top.sentiment == "bullish" else ("算壞消息" if top.sentiment == "bearish" else "中性消息")
        reasons.append(f"大家最近最關注（{_plain_source(top.source)}・{sent_label}）：{top.title}")
        if bull_news or bear_news:
            if len(bull_news) > len(bear_news):
                mood = "整體偏向好消息居多"
            elif len(bear_news) > len(bull_news):
                mood = "整體偏向壞消息居多"
            else:
                mood = "好消息跟壞消息差不多"
            reasons.append(f"看最近 {len(display_news)} 則消息：{mood}（好消息 {len(bull_news)} 則、壞消息 {len(bear_news)} 則）。")
        elif len(display_news) > 1:
            second = display_news[1]
            reasons.append(f"另一個焦點（{_plain_source(second.source)}）：{second.title}")
    else:
        reasons.append("今天沒有什麼突然的大新聞，主要是大家正常買賣、跟著整體氣氛在動。")

    if tech.signals:
        reasons.append(f"看價格感覺：{tech.signals[0]}")
    if len(tech.signals) > 1:
        reasons.append(f"補充觀察：{tech.signals[1]}")

    if tech.rsi14 >= 72:
        heat_sentence = "目前買氣有點熱過頭"
    elif tech.rsi14 >= 55:
        heat_sentence = "目前買氣算不錯"
    elif tech.rsi14 <= 28:
        heat_sentence = "最近已經跌得蠻深"
    elif tech.rsi14 <= 45:
        heat_sentence = "目前想賣的人比較多"
    else:
        heat_sentence = "目前買賣力道剛剛好"

    if tech.volume_ratio >= 1.5:
        vol_sentence = "而且交易很熱絡，很多人都在進出。"
    elif tech.volume_ratio <= 0.7:
        vol_sentence = "但成交人數偏少，先不用急著追。"
    else:
        vol_sentence = "成交熱度跟平常差不多。"

    interval_label = {"15m": "15 分鐘", "1h": "1 小時", "1d": "每天"}.get(tech.interval, tech.interval.upper())
    if bull_prob >= bear_prob + 10:
        dir_lead = f"比較有機會慢慢往上（約 {bull_prob}%）"
    elif bear_prob >= bull_prob + 10:
        dir_lead = f"比較容易稍微往下走（約 {bear_prob}%）"
    else:
        dir_lead = f"比較像在原地晃（往上 {bull_prob}%、持平 {neutral_prob}%、往下 {bear_prob}%）"

    short_term_trend = (
        f"看最近 {interval_label} 的走勢，接下來{dir_lead}，整體偏向「{plain_bias_short}」。"
        f"{heat_sentence}，{vol_sentence}"
    )

    if tech.resistance > 0 and tech.support > 0:
        watch_levels = [
            f"漲到這附近容易有人想賣（天花板參考）：{_fmt_plain_price(tech.resistance, currency, item.market)}",
            f"最近大家的平均買進價（高於偏強、低於偏弱）：{_fmt_plain_price(tech.ema20, currency, item.market)}",
            f"跌到這附近容易有人撿便宜（地板參考）：{_fmt_plain_price(tech.support, currency, item.market)}",
        ]
    elif quote and quote.high > 0 and quote.low > 0:
        watch_levels = [
            f"今天最高價參考：{_fmt_plain_price(quote.high, currency, item.market)}",
            f"今天最低價參考：{_fmt_plain_price(quote.low, currency, item.market)}",
            "歷史走勢還在載入，等幾秒按「重新分析」會更完整。",
        ]
    else:
        watch_levels = [
            "歷史走勢剛載入中，按上方「重新分析」就會顯示參考價位。",
        ]

    risks = [
        "這份整理是用白話幫你抓重點，僅供看盤參考，不代表未來一定照這樣走。",
    ]
    if tech.rsi14 >= 72:
        risks.append("這陣子已經漲了不少，現在才跟著買比較容易遇到小拉回。")
    elif tech.rsi14 <= 28:
        risks.append("最近跌得比較重，隨時可能突然彈一下，但也不建議一次押太多。")
    if item.market == "crypto":
        risks.append("虛擬貨幣一天 24 小時都在動，漲跌比股票兇很多，記得留好預備金。")
    elif item.market == "forex":
        risks.append("外幣匯率很看央行有沒有升降息或國際新聞，換匯可以分批比較安心。")
    elif item.market == "us":
        risks.append("美股開盤前後、公布通膨或財報時常會突然跳漲跳跌，要多留意。")
    else:
        risks.append("台股常跟著前一晚美股跟台幣匯率一起動，盤中波動要稍微注意。")

    forecast_series, learning = forecast_learner.generate_calibrated_forecast(
        candles or [],
        tech,
        bull_prob,
        bear_prob,
        interval=tech.interval,
        market=item.market,
        symbol=item.symbol,
    )

    return AnalysisReport(
        symbol=item.symbol,
        name=item.name,
        market=item.market,
        mode="quant",
        model_used="local-quant (NumPy + RSS)",
        generated_at=now_iso,
        headline=headline,
        reasons=reasons[:4],
        short_term_trend=short_term_trend,
        bull_prob=bull_prob,
        neutral_prob=neutral_prob,
        bear_prob=bear_prob,
        watch_levels=watch_levels,
        risks=risks[:3],
        technical=tech,
        forecast_series=forecast_series,
        learning=learning,
        related_news=related_news[:6],
    )


def _call_gemini_sync(
    api_key: str,
    model: str,
    prompt: str,
) -> Tuple[Dict[str, object], str]:
    from google import genai

    client = genai.Client(api_key=api_key)
    schema = {
        "type": "object",
        "properties": {
            "headline": {"type": "string"},
            "reasons": {"type": "array", "items": {"type": "string"}},
            "short_term_trend": {"type": "string"},
            "bull_prob": {"type": "integer"},
            "neutral_prob": {"type": "integer"},
            "bear_prob": {"type": "integer"},
            "watch_levels": {"type": "array", "items": {"type": "string"}},
            "risks": {"type": "array", "items": {"type": "string"}},
        },
        "required": [
            "headline",
            "reasons",
            "short_term_trend",
            "bull_prob",
            "neutral_prob",
            "bear_prob",
            "watch_levels",
            "risks",
        ],
    }

    system_instruction = (
        "你是親切好懂的投資小幫手，像朋友聊天一樣，請用台灣日常繁體中文寫給「完全沒學過股票的人」看。"
        "嚴禁出現 RSI、MACD、EMA、SMA、布林通道、量能比、支撐壓力、回測等術語；"
        "如果要表達這些意思，請直接說「熱過頭」、「最近大家的平均買進價」、「漲到這附近容易有人賣／跌到這附近容易有人撿便宜」、「成交人數變多」。"
        "語氣自然簡短、不要官腔，只能依據提供的即時報價、近期走勢與新聞說明，絕不捏造消息，也絕不直接喊買進或賣出。"
        "bull_prob + neutral_prob + bear_prob 必須加總等於 100。"
    )

    models_to_try = [model]
    if model != "gemini-3.5-flash-lite":
        models_to_try.append("gemini-3.5-flash-lite")

    last_err: Exception | None = None
    for m in models_to_try:
        try:
            interaction = client.interactions.create(
                model=m,
                system_instruction=system_instruction,
                input=prompt,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            text = (interaction.output_text or "").strip()
            if not text:
                raise ValueError("Gemini 回傳空白內容")
            return json.loads(text), m
        except Exception as exc:
            last_err = exc
            logger.warning("Gemini model %s failed: %s", m, exc)
    raise RuntimeError(f"Gemini API failed: {last_err}")


async def generate_analysis_report(
    item: WatchItem,
    quote: Optional[Quote],
    candles: List[Candle],
    related_news: List[NewsItem],
    force: bool = False,
    interval: str = "1h",
) -> AnalysisReport:
    if not force:
        cached = hub.get_cached_analysis(item.symbol, interval=interval)
        if cached:
            # Keep related news & mode aligned if key changed
            if bool(settings.gemini_api_key) == (cached.mode == "gemini"):
                return cached

    tech = compute_technical_summary(candles, interval=interval)
    interval_label = {"15m": "15m", "1h": "1H", "1d": "1D"}.get(interval, interval.upper())
    api_key = settings.gemini_api_key

    if api_key:
        news_lines = [
            f"- [{n.source}] ({n.sentiment}) {n.title}" + (f" | {n.summary}" if n.summary else "")
            for n in related_news[:8]
        ]
        news_block = "\n".join(news_lines) if news_lines else "（暫無直接關聯新聞）"
        quote_block = (
            f"最新價: {quote.price} {quote.currency}, 漲跌: {quote.change:+.4f} ({quote.change_pct:+.2f}%), "
            f"最高/最低: {quote.high}/{quote.low}, 狀態: {quote.session_status}, 來源: {quote.source}"
            if quote
            else "（即時報價暫缺）"
        )
        prompt = (
            f"標的: {item.name} ({item.symbol})，市場: {item.market}\n"
            f"行情快照: {quote_block}\n"
            f"技術指標 ({interval_label}): RSI14={tech.rsi14}, MACD={tech.macd}/Sig={tech.macd_signal}/Hist={tech.macd_hist}, "
            f"EMA5={tech.ema5}, EMA20={tech.ema20}, SMA60={tech.sma60}, "
            f"布林上軌={tech.bb_upper}/下軌={tech.bb_lower}, 量能比={tech.volume_ratio}x, "
            f"支撐={tech.support}, 壓力={tech.resistance}, 量化評分={tech.score}\n"
            f"訊號摘要: {'; '.join(tech.signals)}\n"
            f"近期新聞:\n{news_block}\n\n"
            "請產生讓沒學過金融的人也一眼看懂的 JSON 白話報告："
            "headline 用一句生活化的話點出今天漲跌與整體氣氛；reasons 列 2-4 條白話原因；"
            "short_term_trend 用白話說明未來 1-3 天可能往上、盤整或往下；"
            "watch_levels 用「天花板價／平均成本線／地板價」列 2-3 個關鍵價位觀察；"
            "risks 列 2-3 個新手提醒事項。"
        )
        try:
            data, used_model = await asyncio.to_thread(
                _call_gemini_sync,
                api_key,
                settings.gemini_model,
                prompt,
            )
            bull = int(data.get("bull_prob", 33))  # type: ignore[arg-type]
            neu = int(data.get("neutral_prob", 34))  # type: ignore[arg-type]
            bear = int(data.get("bear_prob", 33))  # type: ignore[arg-type]
            total = bull + neu + bear
            if total != 100 and total > 0:
                bull = int(round(bull * 100 / total))
                bear = int(round(bear * 100 / total))
                neu = 100 - bull - bear

            b_clamped = max(0, min(100, bull))
            n_clamped = max(0, min(100, neu))
            r_clamped = max(0, min(100, bear))
            forecast_series, learning = forecast_learner.generate_calibrated_forecast(
                candles,
                tech,
                b_clamped,
                r_clamped,
                interval=interval,
                market=item.market,
                symbol=item.symbol,
            )

            report = AnalysisReport(
                symbol=item.symbol,
                name=item.name,
                market=item.market,
                mode="gemini",
                model_used=used_model,
                generated_at=datetime.now(timezone.utc).isoformat(),
                headline=str(data.get("headline") or ""),
                reasons=[str(x) for x in (data.get("reasons") or [])][:4],  # type: ignore[union-attr]
                short_term_trend=str(data.get("short_term_trend") or ""),
                bull_prob=b_clamped,
                neutral_prob=n_clamped,
                bear_prob=r_clamped,
                watch_levels=[str(x) for x in (data.get("watch_levels") or [])][:4],  # type: ignore[union-attr]
                risks=[str(x) for x in (data.get("risks") or [])][:3],  # type: ignore[union-attr]
                technical=tech,
                forecast_series=forecast_series,
                learning=learning,
                related_news=related_news[:6],
            )
            hub.set_cached_analysis(item.symbol, report, interval=interval)
            return report
        except Exception as exc:
            logger.warning("Falling back to quant analysis for %s: %s", item.symbol, exc)

    report = build_quant_report(item, quote, tech, related_news, candles=candles)
    hub.set_cached_analysis(item.symbol, report, interval=interval)
    return report
