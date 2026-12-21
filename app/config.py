from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path
from typing import Dict, List, Literal, Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
ENV_PATH = BASE_DIR / ".env"
WATCHLIST_PATH = DATA_DIR / "watchlist.json"
STATIC_DIR = BASE_DIR / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
if ENV_PATH.exists():
    load_dotenv(ENV_PATH, override=False, encoding="utf-8")


MarketType = Literal["crypto", "us", "tw", "forex"]


class WatchItem(BaseModel):
    symbol: str
    market: MarketType
    name: str
    currency: str = "USD"
    is_etf: bool = False
    keywords: List[str] = Field(default_factory=list)


DEFAULT_WATCHLIST: List[WatchItem] = [
    # Crypto
    WatchItem(symbol="BTCUSDT", market="crypto", name="比特幣", currency="USD", keywords=["BTC", "Bitcoin", "比特幣"]),
    WatchItem(symbol="ETHUSDT", market="crypto", name="以太幣", currency="USD", keywords=["ETH", "Ethereum", "以太幣", "以太坊"]),
    WatchItem(symbol="SOLUSDT", market="crypto", name="Solana", currency="USD", keywords=["SOL", "Solana", "索拉納"]),
    WatchItem(symbol="XRPUSDT", market="crypto", name="瑞波幣", currency="USD", keywords=["XRP", "Ripple", "瑞波"]),
    WatchItem(symbol="DOGEUSDT", market="crypto", name="狗狗幣", currency="USD", keywords=["DOGE", "Dogecoin", "狗狗幣"]),
    # US Core Stocks
    WatchItem(symbol="NVDA", market="us", name="輝達", currency="USD", keywords=["NVDA", "Nvidia", "輝達", "NVIDIA"]),
    WatchItem(symbol="AAPL", market="us", name="蘋果", currency="USD", keywords=["AAPL", "Apple", "蘋果", "iPhone"]),
    WatchItem(symbol="TSLA", market="us", name="特斯拉", currency="USD", keywords=["TSLA", "Tesla", "特斯拉"]),
    WatchItem(symbol="MSFT", market="us", name="微軟", currency="USD", keywords=["MSFT", "Microsoft", "微軟"]),
    # US ETFs (19)
    WatchItem(symbol="SPY", market="us", name="標普500 ETF", currency="USD", is_etf=True, keywords=["SPY", "S&P 500", "標普500", "標普"]),
    WatchItem(symbol="VOO", market="us", name="Vanguard 標普500", currency="USD", is_etf=True, keywords=["VOO", "Vanguard", "標普500"]),
    WatchItem(symbol="VTI", market="us", name="全美股市 ETF", currency="USD", is_etf=True, keywords=["VTI", "Total Stock", "全美股市"]),
    WatchItem(symbol="VT", market="us", name="全世界股市 ETF", currency="USD", is_etf=True, keywords=["VT", "Total World", "全世界股市"]),
    WatchItem(symbol="QQQ", market="us", name="納斯達克100 ETF", currency="USD", is_etf=True, keywords=["QQQ", "Nasdaq", "那斯達克", "納斯達克"]),
    WatchItem(symbol="QQQM", market="us", name="納斯達克100 迷你", currency="USD", is_etf=True, keywords=["QQQM", "Nasdaq 100", "那斯達克"]),
    WatchItem(symbol="DIA", market="us", name="道瓊工業 ETF", currency="USD", is_etf=True, keywords=["DIA", "Dow Jones", "道瓊"]),
    WatchItem(symbol="IWM", market="us", name="羅素2000 小型股", currency="USD", is_etf=True, keywords=["IWM", "Russell 2000", "羅素2000"]),
    WatchItem(symbol="SOXX", market="us", name="費城半導體 ETF", currency="USD", is_etf=True, keywords=["SOXX", "Semiconductor", "費半"]),
    WatchItem(symbol="SMH", market="us", name="VanEck 半導體", currency="USD", is_etf=True, keywords=["SMH", "Semiconductor", "半導體"]),
    WatchItem(symbol="XLK", market="us", name="美國科技 ETF", currency="USD", is_etf=True, keywords=["XLK", "Tech Select", "美國科技"]),
    WatchItem(symbol="TQQQ", market="us", name="3倍做多納指", currency="USD", is_etf=True, keywords=["TQQQ", "3x Nasdaq", "正3"]),
    WatchItem(symbol="SOXL", market="us", name="3倍做多半導體", currency="USD", is_etf=True, keywords=["SOXL", "3x Semiconductor"]),
    WatchItem(symbol="ARKK", market="us", name="方舟創新 ETF", currency="USD", is_etf=True, keywords=["ARKK", "ARK", "方舟"]),
    WatchItem(symbol="SCHD", market="us", name="美國紅利股息 ETF", currency="USD", is_etf=True, keywords=["SCHD", "Dividend", "紅利股息"]),
    WatchItem(symbol="TLT", market="us", name="美國20年公債 ETF", currency="USD", is_etf=True, keywords=["TLT", "20+ Year Treasury", "美債"]),
    WatchItem(symbol="GLD", market="us", name="黃金現貨 ETF", currency="USD", is_etf=True, keywords=["GLD", "Gold", "黃金"]),
    WatchItem(symbol="SLV", market="us", name="白銀現貨 ETF", currency="USD", is_etf=True, keywords=["SLV", "Silver", "白銀"]),
    WatchItem(symbol="IBIT", market="us", name="貝萊德比特幣現貨 ETF", currency="USD", is_etf=True, keywords=["IBIT", "BlackRock Bitcoin", "比特幣ETF"]),
    # TW Core Stocks
    WatchItem(symbol="2330", market="tw", name="台積電", currency="TWD", keywords=["2330", "台積電", "TSMC"]),
    WatchItem(symbol="2317", market="tw", name="鴻海", currency="TWD", keywords=["2317", "鴻海", "Foxconn"]),
    WatchItem(symbol="2454", market="tw", name="聯發科", currency="TWD", keywords=["2454", "聯發科", "MediaTek"]),
    WatchItem(symbol="2308", market="tw", name="台達電", currency="TWD", keywords=["2308", "台達電", "Delta"]),
    # TW ETFs (23)
    WatchItem(symbol="0050", market="tw", name="元大台灣50", currency="TWD", is_etf=True, keywords=["0050", "元大台灣50", "台灣50"]),
    WatchItem(symbol="006208", market="tw", name="富邦台50", currency="TWD", is_etf=True, keywords=["006208", "富邦台50"]),
    WatchItem(symbol="00631L", market="tw", name="元大台灣50正2", currency="TWD", is_etf=True, keywords=["00631L", "正2", "元大台灣50正2"]),
    WatchItem(symbol="00922", market="tw", name="國泰台灣領袖50", currency="TWD", is_etf=True, keywords=["00922", "國泰台灣領袖50"]),
    WatchItem(symbol="00923", market="tw", name="群益台ESG低碳50", currency="TWD", is_etf=True, keywords=["00923", "群益台ESG低碳50"]),
    WatchItem(symbol="0056", market="tw", name="元大高股息", currency="TWD", is_etf=True, keywords=["0056", "元大高股息", "高股息"]),
    WatchItem(symbol="00878", market="tw", name="國泰永續高股息", currency="TWD", is_etf=True, keywords=["00878", "國泰永續高股息", "永續高股息"]),
    WatchItem(symbol="00919", market="tw", name="群益台灣精選高息", currency="TWD", is_etf=True, keywords=["00919", "群益台灣精選高息"]),
    WatchItem(symbol="00929", market="tw", name="復華台灣科技優息", currency="TWD", is_etf=True, keywords=["00929", "復華台灣科技優息"]),
    WatchItem(symbol="00940", market="tw", name="元大台灣價值高息", currency="TWD", is_etf=True, keywords=["00940", "元大台灣價值高息"]),
    WatchItem(symbol="00713", market="tw", name="元大台灣高息低波", currency="TWD", is_etf=True, keywords=["00713", "元大台灣高息低波"]),
    WatchItem(symbol="00915", market="tw", name="凱基優選高股息30", currency="TWD", is_etf=True, keywords=["00915", "凱基優選高股息30"]),
    WatchItem(symbol="00918", market="tw", name="大華優利高填息30", currency="TWD", is_etf=True, keywords=["00918", "大華優利高填息30"]),
    WatchItem(symbol="00939", market="tw", name="統一台灣高息動能", currency="TWD", is_etf=True, keywords=["00939", "統一台灣高息動能"]),
    WatchItem(symbol="00757", market="tw", name="統一FANG+", currency="TWD", is_etf=True, keywords=["00757", "統一FANG+"]),
    WatchItem(symbol="00830", market="tw", name="國泰費城半導體", currency="TWD", is_etf=True, keywords=["00830", "國泰費城半導體"]),
    WatchItem(symbol="00881", market="tw", name="國泰台灣5G+", currency="TWD", is_etf=True, keywords=["00881", "國泰台灣5G+"]),
    WatchItem(symbol="00891", market="tw", name="中信關鍵半導體", currency="TWD", is_etf=True, keywords=["00891", "中信關鍵半導體"]),
    WatchItem(symbol="00662", market="tw", name="富邦NASDAQ", currency="TWD", is_etf=True, keywords=["00662", "富邦NASDAQ"]),
    WatchItem(symbol="00646", market="tw", name="元大S&P500", currency="TWD", is_etf=True, keywords=["00646", "元大S&P500"]),
    WatchItem(symbol="00679B", market="tw", name="元大美債20年", currency="TWD", is_etf=True, keywords=["00679B", "元大美債20年", "美債"]),
    WatchItem(symbol="00687B", market="tw", name="國泰20年美債", currency="TWD", is_etf=True, keywords=["00687B", "國泰20年美債", "美債"]),
    WatchItem(symbol="00937B", market="tw", name="群益ESG投等債20+", currency="TWD", is_etf=True, keywords=["00937B", "群益ESG投等債20+", "投等債"]),
    # Forex / 外幣 (12 major pairs)
    WatchItem(symbol="USDTWD", market="forex", name="美元/台幣", currency="TWD", keywords=["USD/TWD", "USDTWD", "美元", "美金", "新台幣", "台幣"]),
    WatchItem(symbol="JPYTWD", market="forex", name="日圓/台幣", currency="TWD", keywords=["JPY", "JPYTWD", "日圓", "日幣", "Yen", "BOJ", "日銀"]),
    WatchItem(symbol="EURTWD", market="forex", name="歐元/台幣", currency="TWD", keywords=["EUR", "EURTWD", "歐元", "ECB", "歐洲央行"]),
    WatchItem(symbol="GBPTWD", market="forex", name="英鎊/台幣", currency="TWD", keywords=["GBP", "GBPTWD", "英鎊", "BOE", "英國央行"]),
    WatchItem(symbol="AUDTWD", market="forex", name="澳幣/台幣", currency="TWD", keywords=["AUD", "AUDTWD", "澳幣", "澳元", "RBA"]),
    WatchItem(symbol="CNYTWD", market="forex", name="人民幣/台幣", currency="TWD", keywords=["CNY", "CNH", "CNYTWD", "人民幣", "人行", "RMB"]),
    WatchItem(symbol="HKDTWD", market="forex", name="港幣/台幣", currency="TWD", keywords=["HKD", "HKDTWD", "港幣", "港元"]),
    WatchItem(symbol="KRWTWD", market="forex", name="韓元/台幣", currency="TWD", keywords=["KRW", "KRWTWD", "韓元", "韓圓", "韓圜"]),
    WatchItem(symbol="SGDTWD", market="forex", name="新幣/台幣", currency="TWD", keywords=["SGD", "SGDTWD", "新幣", "新加坡幣"]),
    WatchItem(symbol="CHFTWD", market="forex", name="瑞郎/台幣", currency="TWD", keywords=["CHF", "CHFTWD", "瑞郎", "瑞士法郎"]),
    WatchItem(symbol="CADTWD", market="forex", name="加幣/台幣", currency="TWD", keywords=["CAD", "CADTWD", "加幣", "加元"]),
    WatchItem(symbol="EURUSD", market="forex", name="歐元/美元", currency="USD", keywords=["EUR/USD", "EURUSD", "歐元", "美元"]),
]


def _mask_key(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    if len(value) <= 6:
        return "*" * len(value)
    return f"{value[:3]}{'*' * min(6, len(value) - 5)}{value[-2:]}"


def get_lan_ips() -> List[str]:
    ips: List[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary = s.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.append(primary)
    except OSError:
        pass
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


class SettingsManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.finnhub_api_key: str = os.getenv("FINNHUB_API_KEY", "").strip()
        self.gemini_api_key: str = os.getenv("GEMINI_API_KEY", "").strip()
        self.gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
        self.fugle_api_key: str = os.getenv("FUGLE_API_KEY", "").strip()
        self.port: int = int(os.getenv("PORT", "8000") or "8000")
        self._watchlist: List[WatchItem] = self._load_watchlist()

    def _load_watchlist(self) -> List[WatchItem]:
        if WATCHLIST_PATH.exists():
            try:
                raw = json.loads(WATCHLIST_PATH.read_text(encoding="utf-8"))
                items = [WatchItem(**item) for item in raw]
                if items:
                    defaults_by_key = {(d.symbol.upper(), d.market): d for d in DEFAULT_WATCHLIST}
                    existing_keys = {(w.symbol.upper(), w.market) for w in items}
                    changed = False
                    # Backfill is_etf on existing items matching default ETFs or 00* TW codes
                    for w in items:
                        dk = (w.symbol.upper(), w.market)
                        if dk in defaults_by_key and defaults_by_key[dk].is_etf and not w.is_etf:
                            w.is_etf = True
                            changed = True
                        elif w.market == "tw" and w.symbol.startswith("00") and not w.is_etf:
                            w.is_etf = True
                            changed = True
                    # Merge newly added default ETFs without dropping custom entries
                    for d in DEFAULT_WATCHLIST:
                        if (d.symbol.upper(), d.market) not in existing_keys:
                            items.append(d)
                            changed = True
                    if changed:
                        self._save_watchlist(items)
                    return items
            except Exception:
                pass
        self._save_watchlist(DEFAULT_WATCHLIST)
        return list(DEFAULT_WATCHLIST)

    def _save_watchlist(self, items: List[WatchItem]) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = [item.model_dump() for item in items]
        WATCHLIST_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def get_watchlist(self) -> List[WatchItem]:
        with self._lock:
            return list(self._watchlist)

    def get_watch_item(self, symbol: str) -> Optional[WatchItem]:
        sym = symbol.upper().strip()
        with self._lock:
            for item in self._watchlist:
                if item.symbol.upper() == sym:
                    return item
        return None

    def add_watch_item(
        self,
        symbol: str,
        market: MarketType,
        name: Optional[str] = None,
        is_etf: bool = False,
    ) -> WatchItem:
        raw_sym = symbol.upper().strip()
        if not raw_sym:
            raise ValueError("代碼不可為空")
        detected_etf = bool(is_etf)
        if market == "crypto":
            if raw_sym.endswith("-USD"):
                raw_sym = raw_sym[:-4] + "USDT"
            elif not raw_sym.endswith(("USDT", "USDC", "BUSD")):
                raw_sym = raw_sym + "USDT"
            currency = "USD"
            base = raw_sym.replace("USDT", "").replace("USDC", "").replace("BUSD", "")
            default_name = name or base
            keywords = [base, raw_sym]
            detected_etf = False
        elif market == "tw":
            raw_sym = raw_sym.replace(".TWO", "").replace(".TW", "")
            currency = "TWD"
            default_name = name or f"台股 {raw_sym}"
            keywords = [raw_sym, default_name] if name else [raw_sym]
            if raw_sym.startswith("00"):
                detected_etf = True
        elif market == "forex":
            raw_sym = raw_sym.replace("/", "").replace("=X", "").replace("-", "")
            currency = "TWD" if raw_sym.endswith("TWD") else "USD"
            base = raw_sym[:3]
            quote_cur = raw_sym[3:6] if len(raw_sym) >= 6 else currency
            default_name = name or f"{base}/{quote_cur}"
            keywords = [raw_sym, f"{base}/{quote_cur}", base, default_name]
            detected_etf = False
        else:
            raw_sym = raw_sym.replace(" ", "")
            currency = "USD"
            default_name = name or raw_sym
            keywords = [raw_sym, default_name] if name else [raw_sym]

        item = WatchItem(
            symbol=raw_sym,
            market=market,
            name=default_name.strip(),
            currency=currency,
            is_etf=detected_etf,
            keywords=list(dict.fromkeys([k for k in keywords if k])),
        )
        with self._lock:
            for idx, existing in enumerate(self._watchlist):
                if existing.symbol.upper() == raw_sym and existing.market == market:
                    self._watchlist[idx] = item
                    self._save_watchlist(self._watchlist)
                    return item
            self._watchlist.append(item)
            self._save_watchlist(self._watchlist)
            return item

    def remove_watch_item(self, symbol: str) -> bool:
        sym = symbol.upper().strip()
        with self._lock:
            before = len(self._watchlist)
            self._watchlist = [w for w in self._watchlist if w.symbol.upper() != sym]
            if len(self._watchlist) != before:
                self._save_watchlist(self._watchlist)
                return True
        return False

    def get_public_settings(self) -> Dict[str, object]:
        with self._lock:
            return {
                "finnhub_configured": bool(self.finnhub_api_key),
                "finnhub_masked": _mask_key(self.finnhub_api_key),
                "gemini_configured": bool(self.gemini_api_key),
                "gemini_masked": _mask_key(self.gemini_api_key),
                "gemini_model": self.gemini_model,
                "fugle_configured": bool(self.fugle_api_key),
                "fugle_masked": _mask_key(self.fugle_api_key),
                "port": self.port,
                "lan_urls": [f"http://{ip}:{self.port}" for ip in get_lan_ips()],
            }

    def update_keys(
        self,
        finnhub_api_key: Optional[str] = None,
        gemini_api_key: Optional[str] = None,
        fugle_api_key: Optional[str] = None,
        gemini_model: Optional[str] = None,
    ) -> Dict[str, object]:
        with self._lock:
            if finnhub_api_key is not None:
                self.finnhub_api_key = finnhub_api_key.strip()
            if gemini_api_key is not None:
                self.gemini_api_key = gemini_api_key.strip()
            if fugle_api_key is not None:
                self.fugle_api_key = fugle_api_key.strip()
            if gemini_model is not None and gemini_model.strip():
                self.gemini_model = gemini_model.strip()

            self._persist_env()
            return self.get_public_settings()

    def _persist_env(self) -> None:
        lines: List[str] = []
        existing: Dict[str, str] = {}
        if ENV_PATH.exists():
            try:
                for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#") and "=" in stripped:
                        k, v = stripped.split("=", 1)
                        existing[k.strip()] = v.strip()
            except Exception:
                pass

        updates = {
            "FINNHUB_API_KEY": self.finnhub_api_key,
            "GEMINI_API_KEY": self.gemini_api_key,
            "GEMINI_MODEL": self.gemini_model,
            "FUGLE_API_KEY": self.fugle_api_key,
            "PORT": str(self.port),
        }
        existing.update(updates)
        lines.append("# MarketPulse (脈動行情) 環境變數設定")
        for key, value in existing.items():
            lines.append(f"{key}={value}")
        try:
            ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            # Read-only cloud container filesystem; keep updated keys in memory.
            pass


settings = SettingsManager()
