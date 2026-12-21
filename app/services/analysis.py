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
            signals=["K 線資料筆數較少，僅提供基礎快照"],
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

    # 1. Trend (EMA5 vs EMA20 vs SMA60)
    if last_close > ema20 and ema5 > ema20:
        score += 22
        signals.append("短均線 (EMA5) 位於 EMA20 上方，短線架構偏多")
    elif last_close < ema20 and ema5 < ema20:
        score -= 22
        signals.append("短均線 (EMA5) 位於 EMA20 下方，短線架構偏弱")
    else:
        signals.append("短均線交纏於 EMA20 附近，方向等待表態")

    if last_close > sma60:
        score += 12
    else:
        score -= 12

    # 2. RSI momentum
    if rsi14 >= 72:
        score -= 10
        signals.append(f"RSI(14) 達 {rsi14:.1f}，進入超買區，留意短線震盪獲利了結")
    elif rsi14 >= 55:
        score += 16
        signals.append(f"RSI(14) 為 {rsi14:.1f}，多方動能佔優")
    elif rsi14 <= 28:
        score += 10
        signals.append(f"RSI(14) 降至 {rsi14:.1f}，進入超賣區，留意技術性反彈")
    elif rsi14 <= 45:
        score -= 16
        signals.append(f"RSI(14) 為 {rsi14:.1f}，空方力道偏強")
    else:
        signals.append(f"RSI(14) 為 {rsi14:.1f}，動能落於中性區間")

    # 3. MACD
    if macd_hist > 0 and macd_hist >= prev_hist:
        score += 22
        signals.append("MACD 柱狀體翻紅放大，上行動能增強")
    elif macd_hist > 0:
        score += 8
        signals.append("MACD 仍處零軸上方但柱狀體收斂")
    elif macd_hist < 0 and macd_hist <= prev_hist:
        score -= 22
        signals.append("MACD 柱狀體翻綠擴大，下行動能偏強")
    else:
        score -= 8
        signals.append("MACD 負值收斂中，賣壓可能趨緩")

    # 4. Bollinger position
    if last_close >= bb_upper:
        score -= 5
        signals.append("價格觸及布林通道上軌，短線波動擴大")
    elif last_close <= bb_lower:
        score += 5
        signals.append("價格觸及布林通道下軌，短線具支撐觀察價值")

    # 5. Volume anomaly confirmation
    if vol_ratio >= 1.5:
        delta_pct = (closes[-1] - closes[-2]) / closes[-2] if len(closes) >= 2 and closes[-2] > 0 else 0
        if delta_pct > 0:
            score += 10
            signals.append(f"近期量能放大至均量 {vol_ratio:.1f} 倍，價漲量增")
        elif delta_pct < 0:
            score -= 10
            signals.append(f"近期量能放大至均量 {vol_ratio:.1f} 倍，留意放量下殺")
        else:
            signals.append(f"近期量能放大至均量 {vol_ratio:.1f} 倍，資金關注度升溫")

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

    if abs(pct) >= 3.0:
        headline = f"{item.name} ({item.symbol}) {direction} {pct:+.2f}%，短線波動顯著放大（技術面{tech.bias}）"
    else:
        headline = f"{item.name} ({item.symbol}) {direction} {pct:+.2f}%，目前技術架構呈「{tech.bias}」"

    reasons: List[str] = []
    if related_news:
        top = related_news[0]
        sent_label = "利多" if top.sentiment == "bullish" else ("利空" if top.sentiment == "bearish" else "中性")
        reasons.append(f"焦點新聞（{sent_label}｜{top.source}）：{top.title}")
        if len(related_news) > 1:
            second = related_news[1]
            s2 = "利多" if second.sentiment == "bullish" else ("利空" if second.sentiment == "bearish" else "中性")
            reasons.append(f"關聯消息（{s2}｜{second.source}）：{second.title}")
        if bull_news or bear_news:
            reasons.append(f"近期 {len(related_news)} 則關聯新聞情緒：偏多 {len(bull_news)} 則 / 偏空 {len(bear_news)} 則。")
    else:
        reasons.append("目前未偵測到單一突發重大新聞，漲跌主要由盤中量價結構與大盤情緒驅動。")

    if tech.signals:
        reasons.append(f"量價訊號：{tech.signals[0]}")

    interval_label = {"15m": "15 分", "1h": "1H", "1d": "日線"}.get(tech.interval, tech.interval.upper())
    short_term_trend = (
        f"依近 {interval_label} 技術指標綜合評分（{tech.score:+d}/100），短期情境呈現「{tech.bias}」："
        f"偏多機率約 {bull_prob}%、區間震盪 {neutral_prob}%、偏空機率約 {bear_prob}%。"
        f"目前價格位於 {currency} {_fmt_price(price, item.market)}，"
        f"RSI(14)={tech.rsi14}、量能比={tech.volume_ratio:.2f}x。"
    )

    watch_levels = [
        f"近端壓力位：{currency} {_fmt_price(tech.resistance, item.market)}（布林上軌 {_fmt_price(tech.bb_upper, item.market)}）",
        f"多空分水嶺 (EMA20)：{currency} {_fmt_price(tech.ema20, item.market)}",
        f"近端支撐位：{currency} {_fmt_price(tech.support, item.market)}（布林下軌 {_fmt_price(tech.bb_lower, item.market)}）",
    ]

    risks = [
        "本報告為免 Key「本地量化模式」，未結合 LLM 深層語意解讀；至設定頁填入免費 Gemini API Key 可啟用完整 AI 歸因。",
    ]
    if tech.rsi14 >= 72:
        risks.append("RSI 已進入高檔超買區，追高需留意短線急殺回檔風險。")
    elif tech.rsi14 <= 28:
        risks.append("RSI 落入超賣區，空方追價需防範消息面引發的急速軋空反彈。")
    if item.market == "crypto":
        risks.append("加密貨幣 24H 全天候交易且槓桿較高，易受宏觀利率與爆倉潮放大波動。")
    elif item.market == "forex":
        risks.append("外匯匯率高度受各國央行利率決議、通膨數據與地緣避險情緒影響，請留意跳空風險。")
    elif item.market == "us":
        risks.append("留意美股盤前/盤後流動性較低，以及 CPI / FOMC / 財報公布前後的跳空風險。")
    else:
        risks.append("台股受美股科技股夜盤、新台幣匯率與外資買賣超影響顯著。")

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
        "你是專業且客觀的跨市場金融資訊分析助理，請以繁體中文回答。"
        "你只能依據提供的即時報價、技術指標與近期新聞進行歸因與短期多空情境機率評估，"
        "絕不捏造新聞或數據，也絕不給出「建議買進/賣出/保證目標價」等投顧指令。"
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
            "請產生精簡、有根據、手機易讀的 JSON 分析報告："
            "headline 一句話點出漲跌主因與目前位階；reasons 列 2-4 條具體原因；"
            "short_term_trend 說明未來 1-3 天多空情境；watch_levels 列 2-3 個關鍵價位觀察；"
            "risks 列 2-3 個風險提示。"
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
