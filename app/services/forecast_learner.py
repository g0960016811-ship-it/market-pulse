from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np

from app.config import DATA_DIR, settings
from app.models import Candle, ForecastPoint, LearningStats, TechnicalSummary

logger = logging.getLogger(__name__)

DB_PATH = DATA_DIR / "forecast_memory.sqlite"
FEATURE_DIM = 6
HORIZON_MAP = {
    "15m": (900, 10),
    "1h": (3600, 12),
    "1d": (86400, 7),
}
RLS_LAMBDA = 0.97
DEFAULT_WEIGHTS = np.array([0.0, 0.22, 0.14, 0.06, 0.10, 0.04], dtype=float)
DEFAULT_COV = np.eye(FEATURE_DIM, dtype=float) * 0.5


def _ema_array(values: np.ndarray, period: int) -> np.ndarray:
    alpha = 2.0 / (period + 1.0)
    out = np.empty_like(values, dtype=float)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def _rsi_val(closes: np.ndarray, period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    deltas = np.diff(closes[-(period * 2 + 1) :])
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_g = float(np.mean(gains[:period]))
    avg_l = float(np.mean(losses[:period]))
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return float(100.0 - 100.0 / (1.0 + rs))


def extract_features(candles: List[Candle], prob_bias: float = 0.0) -> Tuple[np.ndarray, float]:
    """Return standardized 6-element feature vector and realized per-bar sigma."""
    closes = np.array([c.close for c in candles[-40:] if c.close > 0], dtype=float)
    vols = np.array([c.volume for c in candles[-25:]], dtype=float)
    if len(closes) < 6:
        return np.array([1.0, float(prob_bias), 0.0, 0.0, 0.0, 0.0], dtype=float), 0.008

    last_close = float(closes[-1])
    log_rets = np.diff(np.log(closes[-21:])) if len(closes) >= 6 else np.array([0.0])
    sigma = float(np.std(log_rets)) if len(log_rets) >= 3 else 0.008
    sigma = max(0.0015, min(0.045, sigma))

    ema5 = float(_ema_array(closes, 5)[-1])
    ema20 = float(_ema_array(closes, 20)[-1])
    trend_norm = float(np.clip((ema5 - ema20) / (last_close * max(sigma, 0.002) * 3.0), -2.5, 2.5))

    rsi = _rsi_val(closes, 14)
    rsi_norm = float(np.clip((rsi - 50.0) / 25.0, -2.0, 2.0))

    ema12 = _ema_array(closes, 12)
    ema26 = _ema_array(closes, 26)
    macd = ema12 - ema26
    sig = _ema_array(macd, 9)
    hist = float(macd[-1] - sig[-1])
    macd_norm = float(np.clip(hist / (last_close * max(sigma, 0.002)), -2.5, 2.5))

    vol_norm = 0.0
    if len(vols) >= 6:
        base_v = float(np.mean(vols[-20:])) if len(vols) >= 20 else float(np.mean(vols))
        rec_v = float(np.mean(vols[-3:]))
        if base_v > 0:
            ratio = (rec_v / base_v) - 1.0
            sign = 1.0 if closes[-1] >= closes[-2] else -1.0
            vol_norm = float(np.clip(ratio * sign, -2.0, 2.0))

    feat = np.array(
        [
            1.0,
            float(np.clip(prob_bias, -1.0, 1.0)),
            trend_norm,
            rsi_norm,
            macd_norm,
            vol_norm,
        ],
        dtype=float,
    )
    return feat, sigma


def _rls_update(
    weights: np.ndarray,
    cov: np.ndarray,
    x: np.ndarray,
    y: float,
    lam: float = RLS_LAMBDA,
) -> Tuple[np.ndarray, np.ndarray]:
    y_clamped = float(np.clip(y, -3.5, 3.5))
    px = cov @ x
    denom = lam + float(x @ px)
    if denom <= 1e-8:
        return weights, cov
    gain = px / denom
    err = y_clamped - float(x @ weights)
    new_w = weights + gain * err
    new_w = np.clip(new_w, -1.2, 1.2)
    new_cov = (cov - np.outer(gain, px)) / lam
    # Keep covariance bounded and well-conditioned
    diag_max = float(np.max(np.diag(new_cov)))
    if diag_max > 25.0:
        new_cov = new_cov * (25.0 / diag_max)
    return new_w, new_cov


class ForecastLearner:
    """Persistent SQLite online-learning forecast calibration engine."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._task: Optional[asyncio.Task[None]] = None
        self._init_db()

    def _init_db(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS model_state (
                        key TEXT PRIMARY KEY,
                        weights_json TEXT NOT NULL,
                        cov_json TEXT NOT NULL,
                        band_scale REAL NOT NULL DEFAULT 0.85,
                        drift_scale REAL NOT NULL DEFAULT 0.42,
                        total_samples INTEGER NOT NULL DEFAULT 0,
                        live_verified INTEGER NOT NULL DEFAULT 0,
                        dir_hits INTEGER NOT NULL DEFAULT 0,
                        band_hits INTEGER NOT NULL DEFAULT 0,
                        err_sum REAL NOT NULL DEFAULT 0.0,
                        updates INTEGER NOT NULL DEFAULT 0,
                        last_cal_candle_ts INTEGER NOT NULL DEFAULT 0,
                        updated_at INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS live_predictions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        symbol TEXT NOT NULL,
                        interval TEXT NOT NULL,
                        anchor_time INTEGER NOT NULL,
                        anchor_price REAL NOT NULL,
                        target_time INTEGER NOT NULL,
                        horizon INTEGER NOT NULL,
                        features_json TEXT NOT NULL,
                        sigma REAL NOT NULL,
                        pred_price REAL NOT NULL,
                        pred_upper REAL NOT NULL,
                        pred_lower REAL NOT NULL,
                        evaluated INTEGER NOT NULL DEFAULT 0,
                        actual_price REAL,
                        error_pct REAL,
                        dir_hit INTEGER,
                        band_hit INTEGER,
                        created_at INTEGER NOT NULL,
                        UNIQUE(symbol, interval, anchor_time, horizon)
                    )
                    """
                )
                conn.commit()

    def _load_state(self, conn: sqlite3.Connection, key: str) -> Dict[str, object]:
        row = conn.execute(
            """
            SELECT weights_json, cov_json, band_scale, drift_scale, total_samples,
                   live_verified, dir_hits, band_hits, err_sum, updates, last_cal_candle_ts
            FROM model_state WHERE key = ?
            """,
            (key,),
        ).fetchone()
        if row:
            return {
                "weights": np.array(json.loads(row[0]), dtype=float),
                "cov": np.array(json.loads(row[1]), dtype=float),
                "band_scale": float(row[2]),
                "drift_scale": float(row[3]),
                "total_samples": int(row[4]),
                "live_verified": int(row[5]),
                "dir_hits": int(row[6]),
                "band_hits": int(row[7]),
                "err_sum": float(row[8]),
                "updates": int(row[9]),
                "last_cal_candle_ts": int(row[10]),
            }
        return {
            "weights": DEFAULT_WEIGHTS.copy(),
            "cov": DEFAULT_COV.copy(),
            "band_scale": 0.85,
            "drift_scale": 0.42,
            "total_samples": 0,
            "live_verified": 0,
            "dir_hits": 0,
            "band_hits": 0,
            "err_sum": 0.0,
            "updates": 0,
            "last_cal_candle_ts": 0,
        }

    def _save_state(self, conn: sqlite3.Connection, key: str, st: Dict[str, object]) -> None:
        conn.execute(
            """
            INSERT INTO model_state (
                key, weights_json, cov_json, band_scale, drift_scale,
                total_samples, live_verified, dir_hits, band_hits, err_sum,
                updates, last_cal_candle_ts, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                weights_json=excluded.weights_json,
                cov_json=excluded.cov_json,
                band_scale=excluded.band_scale,
                drift_scale=excluded.drift_scale,
                total_samples=excluded.total_samples,
                live_verified=excluded.live_verified,
                dir_hits=excluded.dir_hits,
                band_hits=excluded.band_hits,
                err_sum=excluded.err_sum,
                updates=excluded.updates,
                last_cal_candle_ts=excluded.last_cal_candle_ts,
                updated_at=excluded.updated_at
            """,
            (
                key,
                json.dumps(np.asarray(st["weights"], dtype=float).tolist()),
                json.dumps(np.asarray(st["cov"], dtype=float).tolist()),
                float(st["band_scale"]),
                float(st["drift_scale"]),
                int(st["total_samples"]),
                int(st["live_verified"]),
                int(st["dir_hits"]),
                int(st["band_hits"]),
                float(st["err_sum"]),
                int(st["updates"]),
                int(st["last_cal_candle_ts"]),
                int(time.time()),
            ),
        )

    def _evaluate_matured_in_tx(
        self,
        conn: sqlite3.Connection,
        symbol: str,
        interval: str,
        candles: List[Candle],
        st: Dict[str, object],
    ) -> int:
        if not candles:
            return 0
        latest_ts = candles[-1].time
        rows = conn.execute(
            """
            SELECT id, anchor_price, target_time, horizon, features_json, sigma,
                   pred_price, pred_upper, pred_lower
            FROM live_predictions
            WHERE symbol = ? AND interval = ? AND evaluated = 0 AND target_time <= ?
            ORDER BY target_time ASC
            """,
            (symbol, interval, latest_ts),
        ).fetchall()
        if not rows:
            return 0

        verified_now = 0
        weights = np.asarray(st["weights"], dtype=float)
        cov = np.asarray(st["cov"], dtype=float)
        band_scale = float(st["band_scale"])
        drift_scale = float(st["drift_scale"])

        for row in rows:
            pid, anchor_price, target_time, horizon, feat_json, sigma, pred_price, pred_upper, pred_lower = row
            # Match closest candle at or after target_time
            actual_candle = next((c for c in candles if c.time >= target_time), None)
            if not actual_candle or anchor_price <= 0:
                continue
            actual_price = float(actual_candle.close)
            actual_ret = (actual_price - anchor_price) / anchor_price
            pred_ret = (pred_price - anchor_price) / anchor_price
            err_pct = abs(actual_price - pred_price) / max(actual_price, 1e-9) * 100.0
            dir_hit = 1 if (actual_ret * pred_ret > 0 or (abs(actual_ret) < 0.001 and abs(pred_ret) < 0.0015)) else 0
            band_hit = 1 if (pred_lower <= actual_price <= pred_upper) else 0

            norm_denom = max(float(sigma), 0.0015) * (max(1, int(horizon)) ** 0.5)
            y_norm = actual_ret / norm_denom
            x = np.array(json.loads(feat_json), dtype=float)

            # Stronger emphasis on genuine live outcomes (two updates with higher recency)
            weights, cov = _rls_update(weights, cov, x, y_norm, lam=0.95)
            band_scale = float(np.clip(band_scale * (0.96 if band_hit else 1.07), 0.55, 1.85))
            if dir_hit:
                drift_scale = float(np.clip(drift_scale * 1.02, 0.18, 0.72))
            else:
                drift_scale = float(np.clip(drift_scale * 0.94, 0.18, 0.72))

            conn.execute(
                """
                UPDATE live_predictions
                SET evaluated = 1, actual_price = ?, error_pct = ?, dir_hit = ?, band_hit = ?
                WHERE id = ?
                """,
                (actual_price, round(err_pct, 4), dir_hit, band_hit, pid),
            )

            st["total_samples"] = int(st["total_samples"]) + 1
            st["live_verified"] = int(st["live_verified"]) + 1
            st["dir_hits"] = int(st["dir_hits"]) + dir_hit
            st["band_hits"] = int(st["band_hits"]) + band_hit
            st["err_sum"] = float(st["err_sum"]) + err_pct
            st["updates"] = int(st["updates"]) + 1
            verified_now += 1

        st["weights"] = weights
        st["cov"] = cov
        st["band_scale"] = band_scale
        st["drift_scale"] = drift_scale
        return verified_now

    def _walk_forward_in_tx(
        self,
        candles: List[Candle],
        st: Dict[str, object],
        horizon: int = 3,
    ) -> int:
        if len(candles) < 35:
            return 0
        last_cal_ts = int(st["last_cal_candle_ts"])
        weights = np.asarray(st["weights"], dtype=float)
        cov = np.asarray(st["cov"], dtype=float)
        band_scale = float(st["band_scale"])
        calibrated = 0
        newest_ts = last_cal_ts

        start_idx = 22
        end_idx = len(candles) - horizon
        for i in range(start_idx, end_idx):
            anchor = candles[i]
            target = candles[i + horizon]
            if anchor.time <= last_cal_ts or anchor.close <= 0:
                continue
            window = candles[max(0, i - 35) : i + 1]
            # Approximate prior bias from short-term momentum
            prev_close = candles[max(0, i - 5)].close
            mom_bias = float(np.clip(((anchor.close - prev_close) / max(prev_close, 1e-9)) * 12.0, -1.0, 1.0))
            x, sigma = extract_features(window, prob_bias=mom_bias)
            if sigma <= 0:
                continue

            pred_norm = float(x @ weights)
            pred_ret = float(np.clip(pred_norm * sigma * (horizon ** 0.5) * float(st["drift_scale"]), -0.18, 0.18))
            pred_price = anchor.close * (1.0 + pred_ret)
            band = anchor.close * sigma * (horizon ** 0.5) * band_scale
            actual_price = float(target.close)
            actual_ret = (actual_price - anchor.close) / anchor.close
            y_norm = actual_ret / (sigma * (horizon ** 0.5))

            err_pct = abs(actual_price - pred_price) / max(actual_price, 1e-9) * 100.0
            dir_hit = 1 if (actual_ret * pred_ret > 0 or (abs(actual_ret) < 0.001 and abs(pred_ret) < 0.0015)) else 0
            band_hit = 1 if (pred_price - band <= actual_price <= pred_price + band) else 0

            # Online RLS step
            weights, cov = _rls_update(weights, cov, x, y_norm, lam=RLS_LAMBDA)
            band_scale = float(np.clip(band_scale * (0.985 if band_hit else 1.03), 0.55, 1.85))

            st["total_samples"] = int(st["total_samples"]) + 1
            st["dir_hits"] = int(st["dir_hits"]) + dir_hit
            st["band_hits"] = int(st["band_hits"]) + band_hit
            st["err_sum"] = float(st["err_sum"]) + err_pct
            st["updates"] = int(st["updates"]) + 1
            newest_ts = max(newest_ts, int(anchor.time))
            calibrated += 1

        if calibrated > 0:
            st["weights"] = weights
            st["cov"] = cov
            st["band_scale"] = band_scale
            st["last_cal_candle_ts"] = newest_ts
        return calibrated

    def generate_calibrated_forecast(
        self,
        candles: List[Candle],
        tech: TechnicalSummary,
        bull_prob: int,
        bear_prob: int,
        interval: str = "1h",
        market: str = "crypto",
        symbol: str = "UNKNOWN",
    ) -> Tuple[List[ForecastPoint], LearningStats]:
        if len(candles) < 5:
            return [], LearningStats(note="K 線資料不足，等待更多行情")

        sym = symbol.upper().strip() or "UNKNOWN"
        iv = interval if interval in HORIZON_MAP else "1h"
        step_sec, steps = HORIZON_MAP[iv]
        key = f"{sym}:{iv}"

        last = candles[-1]
        last_close = float(last.close)
        if last_close <= 0:
            return [], LearningStats(note="價格異常")

        prob_bias = (bull_prob - bear_prob) / 100.0
        features, sigma = extract_features(candles, prob_bias=prob_bias)

        with self._lock:
            with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
                st = self._load_state(conn, key)
                self._evaluate_matured_in_tx(conn, sym, iv, candles, st)
                self._walk_forward_in_tx(candles, st, horizon=3)

                weights = np.asarray(st["weights"], dtype=float)
                band_scale = float(st["band_scale"])
                drift_scale = float(st["drift_scale"])

                # Blend learned RLS prediction with current probability/score prior
                rls_pred = float(features @ weights)
                prior_pred = 0.5 * prob_bias + 0.5 * (tech.score / 100.0)
                live_n = int(st["live_verified"])
                rls_trust = min(0.75, 0.35 + live_n * 0.025 + min(int(st["total_samples"]), 100) * 0.002)
                combined_signal = rls_trust * rls_pred + (1.0 - rls_trust) * prior_pred
                drift = float(np.clip(combined_signal * sigma * drift_scale, -0.028, 0.028))

                # Mild mean-reversion pull toward EMA20 on stretched RSI
                ema_pull = 0.0
                if (tech.rsi14 > 70 or tech.rsi14 < 30) and tech.ema20 > 0:
                    ema_pull = (tech.ema20 - last_close) / last_close * 0.03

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
                skip_weekends = iv == "1d" and market in ("us", "tw")
                proj = last_close
                max_band_pct = 0.075 if market == "crypto" else 0.045
                res_level = float(tech.resistance) if tech.resistance and tech.resistance > last_close else 0.0
                sup_level = float(tech.support) if tech.support and 0 < tech.support < last_close else 0.0

                for k in range(1, steps + 1):
                    cur_ts += step_sec
                    if skip_weekends:
                        dt = datetime.fromtimestamp(cur_ts, tz=timezone.utc)
                        while dt.weekday() >= 5:
                            cur_ts += 86400
                            dt = datetime.fromtimestamp(cur_ts, tz=timezone.utc)

                    decay = 0.88 ** (k - 1)
                    step_ret = (drift + ema_pull * (0.75 ** (k - 1))) * decay

                    # Soft damping when approaching resistance/support so the curve bends naturally
                    if step_ret > 0 and res_level > proj:
                        room = (res_level - proj) / max(proj, 1e-9)
                        if room < sigma * 3.0:
                            step_ret *= max(0.22, room / max(sigma * 3.0, 1e-9))
                    elif step_ret < 0 and sup_level > 0 and proj > sup_level:
                        room = (proj - sup_level) / max(proj, 1e-9)
                        if room < sigma * 3.0:
                            step_ret *= max(0.22, room / max(sigma * 3.0, 1e-9))

                    proj = max(last_close * 0.02, proj * (1.0 + step_ret))
                    band = min(
                        last_close * max_band_pct,
                        last_close * sigma * (k ** 0.45) * (band_scale * 0.68),
                    )
                    upper = proj + band
                    lower = max(last_close * 0.01, proj - band)

                    proj_r = _r(proj)
                    upper_r = max(proj_r, _r(upper))
                    lower_r = min(proj_r, _r(lower))
                    points.append(ForecastPoint(time=cur_ts, price=proj_r, upper=upper_r, lower=lower_r))

                # Record horizon=1 and horizon=3 checkpoints for future live verification
                now_ts = int(time.time())
                for h in (1, 3):
                    if h < len(points):
                        pt = points[h]
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO live_predictions (
                                symbol, interval, anchor_time, anchor_price, target_time, horizon,
                                features_json, sigma, pred_price, pred_upper, pred_lower, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                sym,
                                iv,
                                int(last.time),
                                last_close,
                                int(pt.time),
                                h,
                                json.dumps(features.tolist()),
                                sigma,
                                float(pt.price),
                                float(pt.upper),
                                float(pt.lower),
                                now_ts,
                            ),
                        )

                self._save_state(conn, key, st)
                pending_live = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM live_predictions WHERE symbol = ? AND interval = ? AND evaluated = 0",
                        (sym, iv),
                    ).fetchone()[0]
                )
                conn.commit()

        total = int(st["total_samples"])
        stats = LearningStats(
            total_samples=total,
            live_verified=int(st["live_verified"]),
            pending_live=pending_live,
            direction_accuracy=round((int(st["dir_hits"]) / total * 100.0), 1) if total > 0 else 0.0,
            avg_error_pct=round((float(st["err_sum"]) / total), 2) if total > 0 else 0.0,
            band_hit_rate=round((int(st["band_hits"]) / total * 100.0), 1) if total > 0 else 0.0,
            model_updates=int(st["updates"]),
            note=f"已校準 {int(st['updates'])} 次，每次到期自動回測並更新權重",
        )
        return points, stats

    def get_learning_details(self, symbol: str, interval: str = "1h", limit: int = 12) -> Dict[str, object]:
        sym = symbol.upper().strip()
        iv = interval if interval in HORIZON_MAP else "1h"
        key = f"{sym}:{iv}"
        with self._lock:
            with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
                st = self._load_state(conn, key)
                pending = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM live_predictions WHERE symbol = ? AND interval = ? AND evaluated = 0",
                        (sym, iv),
                    ).fetchone()[0]
                )
                rows = conn.execute(
                    """
                    SELECT anchor_time, target_time, horizon, anchor_price, pred_price,
                           actual_price, error_pct, dir_hit, band_hit, evaluated
                    FROM live_predictions
                    WHERE symbol = ? AND interval = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (sym, iv, limit),
                ).fetchall()

        total = int(st["total_samples"])
        return {
            "symbol": sym,
            "interval": iv,
            "stats": LearningStats(
                total_samples=total,
                live_verified=int(st["live_verified"]),
                pending_live=pending,
                direction_accuracy=round((int(st["dir_hits"]) / total * 100.0), 1) if total > 0 else 0.0,
                avg_error_pct=round((float(st["err_sum"]) / total), 2) if total > 0 else 0.0,
                band_hit_rate=round((int(st["band_hits"]) / total * 100.0), 1) if total > 0 else 0.0,
                model_updates=int(st["updates"]),
                note=f"band_scale={float(st['band_scale']):.2f}, drift_scale={float(st['drift_scale']):.2f}",
            ).model_dump(),
            "recent_predictions": [
                {
                    "anchor_time": r[0],
                    "target_time": r[1],
                    "horizon": r[2],
                    "anchor_price": r[3],
                    "pred_price": r[4],
                    "actual_price": r[5],
                    "error_pct": r[6],
                    "dir_hit": bool(r[7]) if r[7] is not None else None,
                    "band_hit": bool(r[8]) if r[8] is not None else None,
                    "evaluated": bool(r[9]),
                }
                for r in rows
            ],
        }

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._auto_eval_loop())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _auto_eval_loop(self) -> None:
        from app.services.crypto_feed import fetch_crypto_candles
        from app.services.fx_feed import fetch_fx_candles
        from app.services.tw_feed import fetch_tw_candles
        from app.services.us_feed import fetch_us_candles

        while True:
            try:
                await asyncio.sleep(600.0)
                now_ts = int(time.time())
                with self._lock:
                    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
                        pairs = conn.execute(
                            """
                            SELECT DISTINCT symbol, interval FROM live_predictions
                            WHERE evaluated = 0 AND target_time <= ?
                            """,
                            (now_ts,),
                        ).fetchall()
                for sym, iv in pairs:
                    item = settings.get_watch_item(sym)
                    market = (
                        item.market
                        if item
                        else (
                            "crypto"
                            if sym.endswith("USDT")
                            else ("tw" if re.match(r"^\d{4,6}[A-Z]?$", sym) else "us")
                        )
                    )
                    if market == "crypto":
                        candles = await fetch_crypto_candles(sym, interval=iv)
                    elif market == "forex":
                        candles = await fetch_fx_candles(sym, interval=iv)
                    elif market == "tw":
                        candles = await fetch_tw_candles(sym, interval=iv)
                    else:
                        candles = await fetch_us_candles(sym, interval=iv)
                    if not candles:
                        continue
                    key = f"{sym}:{iv}"
                    with self._lock:
                        with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
                            st = self._load_state(conn, key)
                            n = self._evaluate_matured_in_tx(conn, sym, iv, candles, st)
                            if n > 0:
                                self._save_state(conn, key, st)
                                conn.commit()
                                logger.info("Auto-evaluated %d matured predictions for %s", n, key)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Auto-eval loop error: %s", exc)


forecast_learner = ForecastLearner()
