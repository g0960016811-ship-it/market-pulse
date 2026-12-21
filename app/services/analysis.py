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
        signals.append("最近價格站上平均成本線，買氣比較強、走勢偏多")
    elif last_close < ema20 and ema5 < ema20:
        score -= 22
        signals.append("最近價格跌破平均成本線，短線賣壓較重、走勢偏弱")
    else:
        signals.append("價格在近期平均價附近拉鋸，還沒分出明顯方向")

    if last_close > sma60:
        score += 12
    else:
        score -= 12

    # 2. Buy/sell heat (RSI)
    if rsi14 >= 72:
        score -= 10
        signals.append("最近漲勢較急、買氣有點過熱，小心有人先獲利賣出造成拉回")
    elif rsi14 >= 55:
        score += 16
        signals.append("想買的人力道佔上風，走勢相對穩健")
    elif rsi14 <= 28:
        score += 10
        signals.append("最近跌得比較深、屬於超跌，短線有機會出現反彈")
    elif rsi14 <= 45:
        score -= 16
        signals.append("想賣的人力道偏強，短線還在消化賣壓")
    else:
        signals.append("買賣力道差不多，沒有過熱也沒有跌過頭")

    # 3. Momentum push (MACD)
    if macd_hist > 0 and macd_hist >= prev_hist:
        score += 22
        signals.append("上漲的推力正在放大，氣勢偏強")
    elif macd_hist > 0:
        score += 8
        signals.append("整體還算偏多，但上漲力道稍微放緩")
    elif macd_hist < 0 and macd_hist <= prev_hist:
        score -= 22
        signals.append("下跌的力道還在擴大，先別急著低接")
    else:
        score -= 8
        signals.append("下跌力道縮小中，賣壓有機會慢慢減輕")

    # 4. Price range band position (Bollinger)
    if last_close >= bb_upper:
        score -= 5
        signals.append("價格已經漲到近期波動區間的最上緣，短線上下震盪可能加大")
    elif last_close <= bb_lower:
        score += 5
        signals.append("價格已經跌到近期波動區間的最下緣，可觀察是否開始止跌")

    # 5. Volume anomaly confirmation
    if vol_ratio >= 1.5:
        delta_pct = (closes[-1] - closes[-2]) / closes[-2] if len(closes) >= 2 and closes[-2] > 0 else 0
        if delta_pct > 0:
            score += 10
            signals.append(f"最近成交量是平常的 {vol_ratio:.1f} 倍，買盤明顯湧入")
        elif delta_pct < 0:
            score -= 10
            signals.append(f"最近成交量放大到平常的 {vol_ratio:.1f} 倍，賣壓湧現要多留意")
        else:
            signals.append(f"最近成交量放大到平常的 {vol_ratio:.1f} 倍，市場關注度變高")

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
    direction = "上漲" if pct > 0.15 else ("下跌" if pct < -0.15 else "小幅震盪")

    bull_prob, neutral_prob, bear_prob = _probabilities_from_score(tech.score)
    bull_news = [n for n in related_news if n.sentiment == "bullish"]
    bear_news = [n for n in related_news if n.sentiment == "bearish"]

    plain_bias = {
        "偏多": "買氣較旺（偏漲）",
        "偏空": "賣壓較重（偏跌）",
    }.get(tech.bias, "上下整理（觀望）")

    if abs(pct) >= 3.0:
        headline = f"{item.name} 今天{direction} {pct:+.2f}%，波動比平常大，目前走勢屬於「{plain_bias}」"
    else:
        headline = f"{item.name} 今天{direction} {pct:+.2f}%，目前走勢屬於「{plain_bias}」"

    reasons: List[str] = []
    if related_news:
        top = related_news[0]
        sent_label = "偏正面消息" if top.sentiment == "bullish" else ("偏負面消息" if top.sentiment == "bearish" else "一般消息")
        reasons.append(f"主要新聞（{sent_label}｜{top.source}）：{top.title}")
        if len(related_news) > 1:
            second = related_news[1]
            s2 = "偏正面消息" if second.sentiment == "bullish" else ("偏負面消息" if second.sentiment == "bearish" else "一般消息")
            reasons.append(f"相關消息（{s2}｜{second.source}）：{second.title}")
        if bull_news or bear_news:
            reasons.append(f"最近 {len(related_news)} 則新聞裡，偏正面 {len(bull_news)} 則、偏負面 {len(bear_news)} 則。")
    else:
        reasons.append("目前沒有單一重大突發新聞，主要是跟著整體市場氣氛與買賣單自然波動。")

    if tech.signals:
        reasons.append(f"走勢白話看：{tech.signals[0]}")

    if tech.rsi14 >= 72:
        heat_text = "偏熱（小心拉回）"
    elif tech.rsi14 >= 55:
        heat_text = "買氣偏強"
    elif tech.rsi14 <= 28:
        heat_text = "跌深（可能反彈）"
    elif tech.rsi14 <= 45:
        heat_text = "賣壓偏重"
    else:
        heat_text = "平穩中性"

    if tech.volume_ratio >= 1.5:
        vol_text = "交易明顯變熱鬧"
    elif tech.volume_ratio <= 0.7:
        vol_text = "交易偏冷清"
    else:
        vol_text = "和平常差不多"

    interval_label = {"15m": "15 分鐘", "1h": "1 小時", "1d": "日線"}.get(tech.interval, tech.interval.upper())
    short_term_trend = (
        f"以近 {interval_label} 的走勢來看，目前屬於「{plain_bias}」："
        f"短線往上漲的機會約 {bull_prob}%、原地晃約 {neutral_prob}%、往下跌約 {bear_prob}%。"
        f"現在價格約 {currency} {_fmt_price(price, item.market)}，"
        f"買氣溫度「{heat_text}」、成交熱度「{vol_text}」。"
    )

    if tech.resistance > 0 and tech.support > 0:
        watch_levels = [
            f"天花板價（漲到這附近容易有人想賣）：{currency} {_fmt_price(tech.resistance, item.market)}",
            f"平均成本線（站上偏強、跌破偏弱）：{currency} {_fmt_price(tech.ema20, item.market)}",
            f"地板價（跌到這附近容易有人接手止跌）：{currency} {_fmt_price(tech.support, item.market)}",
        ]
    elif quote and quote.high > 0 and quote.low > 0:
        watch_levels = [
            f"今天高點（短線壓力參考）：{currency} {_fmt_price(quote.high, item.market)}",
            f"今天低點（短線支撐參考）：{currency} {_fmt_price(quote.low, item.market)}",
            "完整歷史走勢正在載入中，等幾秒按上方「重新分析」會更準確。",
        ]
    else:
        watch_levels = [
            "歷史走勢剛載入中，點上方「重新分析」即可顯示關鍵價位。",
        ]

    risks = [
        "這份白話摘要是依近期價格與新聞自動整理，僅供看盤參考，不代表一定會照這樣走。",
    ]
    if tech.rsi14 >= 72:
        risks.append("最近已經漲了不少，現在追高比較容易遇到突然拉回。")
    elif tech.rsi14 <= 28:
        risks.append("最近跌得比較重，隨時可能因為一則消息突然急彈，也別急著一次押太多。")
    if item.market == "crypto":
        risks.append("加密貨幣全年 24 小時都在交易，漲跌幅度比一般股票大很多，記得控管投入金額。")
    elif item.market == "forex":
        risks.append("匯率很容易受到央行升息／降息或國際大事影響，短線可能突然跳動。")
    elif item.market == "us":
        risks.append("美股開盤前後、公布通膨或公司財報時，股價常會出現大幅跳動，要多留意。")
    else:
        risks.append("台股容易跟著前一晚美股、台幣匯率與大戶進出一起上下波動。")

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
        "你是親切好懂的投資小幫手，請用繁體中文、完全白話的方式寫給「完全沒學過股票或技術分析的新手」看。"
        "不要直接丟 RSI、MACD、EMA、布林通道、量能比等專有名詞；如果有參考這些數據，請翻譯成日常用語（例如「買氣偏熱」、「平均成本線」、「天花板價／地板價」）。"
        "只能依據提供的即時報價、近期走勢與新聞說明，絕不捏造消息，也絕不給出「建議買進／賣出」指令。"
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
