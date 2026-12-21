from __future__ import annotations

from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from app.config import MarketType

SentimentType = Literal["bullish", "bearish", "neutral"]


class Quote(BaseModel):
    symbol: str
    market: MarketType
    name: str
    price: float
    prev_close: float = 0.0
    change: float = 0.0
    change_pct: float = 0.0
    high: float = 0.0
    low: float = 0.0
    volume: float = 0.0
    currency: str = "USD"
    is_etf: bool = False
    session_status: str = "即時"
    source: str = ""
    updated_at_ms: int = 0


class Candle(BaseModel):
    time: int  # Unix timestamp in seconds
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


class NewsItem(BaseModel):
    id: str
    title: str
    original_title: str = ""
    translated: bool = False
    summary: str = ""
    url: str
    source: str
    market: Literal["crypto", "us", "tw", "forex", "macro"] = "macro"
    symbols: List[str] = Field(default_factory=list)
    impact_scope: Literal["broad_market", "specific", "mixed"] = "broad_market"
    impact_targets: List[str] = Field(default_factory=list)
    impact_label: str = ""
    personalized: bool = False
    published_at: str = ""
    published_ts: int = 0
    sentiment: SentimentType = "neutral"


class TechnicalSummary(BaseModel):
    interval: str = "1h"
    rsi14: float = 50.0
    macd: float = 0.0
    macd_signal: float = 0.0
    macd_hist: float = 0.0
    ema5: float = 0.0
    ema20: float = 0.0
    sma60: float = 0.0
    bb_upper: float = 0.0
    bb_lower: float = 0.0
    volume_ratio: float = 1.0
    support: float = 0.0
    resistance: float = 0.0
    score: int = 0  # -100 to +100
    bias: str = "中性震盪"
    confidence: int = 50
    signals: List[str] = Field(default_factory=list)


class ForecastPoint(BaseModel):
    time: int  # Unix timestamp in seconds
    price: float
    upper: float
    lower: float


class LearningStats(BaseModel):
    total_samples: int = 0
    live_verified: int = 0
    pending_live: int = 0
    direction_accuracy: float = 0.0
    avg_error_pct: float = 0.0
    band_hit_rate: float = 0.0
    model_updates: int = 0
    note: str = ""


class AnalysisReport(BaseModel):
    symbol: str
    name: str
    market: MarketType
    mode: Literal["gemini", "quant"] = "quant"
    model_used: str = "local-quant"
    generated_at: str
    headline: str
    reasons: List[str] = Field(default_factory=list)
    short_term_trend: str
    bull_prob: int
    neutral_prob: int
    bear_prob: int
    watch_levels: List[str] = Field(default_factory=list)
    risks: List[str] = Field(default_factory=list)
    technical: TechnicalSummary
    forecast_series: List[ForecastPoint] = Field(default_factory=list)
    learning: Optional[LearningStats] = None
    related_news: List[NewsItem] = Field(default_factory=list)
    disclaimer: str = "本內容由即時行情、公開新聞與技術指標自動彙整分析，僅供資訊參考，不構成任何投資建議。"


class FxSnapshot(BaseModel):
    base: str = "USD"
    rates: Dict[str, float] = Field(default_factory=dict)
    updated_at_ms: int = 0
    sources: Dict[str, str] = Field(default_factory=dict)


class AddWatchlistRequest(BaseModel):
    symbol: str
    market: MarketType
    name: Optional[str] = None
    is_etf: bool = False


class UpdateSettingsRequest(BaseModel):
    finnhub_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None
    fugle_api_key: Optional[str] = None
    gemini_model: Optional[str] = None
