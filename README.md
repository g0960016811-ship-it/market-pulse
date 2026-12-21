---
title: MarketPulse
emoji: 📈
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
pinned: false
---

# MarketPulse 脈動行情（免費、低延遲手機 App & PWA）

專為少數人自用打造的跨市場即時行情工具：**美股、台股、加密貨幣即時 WebSocket 串流 + 漲跌原因分析 + 短期趨勢指標 + 相關即時新聞 + 即時幣值換算**。

## 特色
- **開箱即用（免 API Key）**：
  - 加密貨幣：`Binance` 公開 WebSocket 毫秒級即時串流（`data-stream.binance.vision`）
  - 美股：`Yahoo Finance` 盤前／盤中／盤後即時快照 + K 線
  - 台股：盤中自動切換 `TWSE MIS` 即時行情，盤後以 `Yahoo (.TW / .TWO)` 補齊
  - 匯率：`open.er-api.com` + `Yahoo FX` + 台灣 `MAX` 交易所即時 `USDT/TWD`
  - 新聞：Google 新聞（繁中）、Yahoo 奇摩股市、Yahoo Finance、CoinDesk、CoinTelegraph RSS 聚合
  - 分析：NumPy 本地量化引擎（RSI、MACD、EMA/SMA、布林通道、量能比、支撐壓力、多空情境機率）
- **選填免費 API Key 升級**（可在手機「設定」頁直接貼上，即時生效免重啟）：
  - `Gemini API Key`（[Google AI Studio](https://aistudio.google.com/apikey)）：升級 `gemini-4-hydrogen` AI 漲跌歸因與趨勢摘要
  - `Finnhub API Key`（[Finnhub](https://finnhub.io/)）：升級美股即時 WebSocket 報價與公司新聞
  - `Fugle API Key`（[富果開發者](https://developer.fugle.tw/)）：升級台股盤中即時報價

## 雲端 24 小時免開電腦（Hugging Face Spaces 免費版 / Render 相容）
本專案已內建 `Dockerfile`（預設連接埠 `7860`，非 root `uid=1000`）與 `render.yaml`，並透過 GitHub Actions 每 4 小時自動喚醒保持在線：

1. 到 [Hugging Face Spaces](https://huggingface.co/new-space) 建立一個免費 Space：
   - **Space SDK**：選擇 **Docker**（Blank）
   - **Visibility**：Public（才能讓手機與朋友免費直接開用）
2. 在本 GitHub Repository 設定 **Variables**：
   - `CLOUD_APP_URL`：填入你的 Space 網址（例如 `https://<你的帳號>-marketpulse.hf.space`）
   - `HF_SPACE_ID`（選填，用於自動推送部署）：例如 `<你的帳號>/marketpulse`
3. 在本 GitHub Repository 設定 **Secrets**（選填，用於自動部署到 Hugging Face）：
   - `HF_TOKEN`：具有 Write 權限的 Hugging Face Access Token
4. 執行 Actions 頁面的 **Build Android APK**，即會自動編譯內建雲端網址的 `MarketPulse.apk` 並發佈到 Releases！

## 手機安裝成 App（iPhone & Android）
- **iPhone (Safari)**：開啟雲端網址 → 點下方「分享」→「加入主畫面」。
- **Android (Chrome)**：開啟雲端網址 → 點「設定」頁的「安裝成桌面 App」，或直接下載最新 Release 的 **`MarketPulse.apk`** 安裝。

## 本機開發啟動

```powershell
cd C:\Users\g0960\.gemini\antigravity\scratch\market-pulse
.\start.ps1
```

> **免責聲明**：本專案所有分析與趨勢機率僅供市場資訊彙整與技術指標參考，不構成任何投資建議。
