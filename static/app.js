/* MarketPulse (脈動行情) Mobile-First PWA Client v12 */
(() => {
  const CLIENT_VERSION = "1.2.0";
  const DEFAULT_PINS = ["BTCUSDT", "NVDA", "2330"];
  const SNAPSHOT_CACHE_KEY = "mp_last_snapshot";
  const LW_LOCAL_URL = "/static/vendor/lightweight-charts.standalone.production.js";
  const LW_CDN_URL = "https://unpkg.com/lightweight-charts@4.2.1/dist/lightweight-charts.standalone.production.js";

  function loadDisplayCurrency() {
    const saved = localStorage.getItem("mp_currency");
    return saved === "USD" || saved === "TWD" ? saved : "TWD";
  }

  function loadJson(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      if (!raw) return fallback;
      const parsed = JSON.parse(raw);
      return parsed != null ? parsed : fallback;
    } catch {
      return fallback;
    }
  }

  const state = {
    watchlist: [],
    quotes: {},
    fx: { base: "USD", rates: { USD: 1, TWD: 32, USDT_TWD: 32 }, sources: {}, updated_at_ms: 0 },
    feedStatus: {},
    marketFilter: "all",
    searchQuery: "",
    sortBy: "default",
    pins: loadJson("mp_pins", DEFAULT_PINS),
    alerts: loadJson("mp_alerts", []),
    clicks: loadJson("mp_clicks", {}),
    clicksDirty: false,
    newsFilter: "all",
    displayCurrency: loadDisplayCurrency(),
    colorScheme: localStorage.getItem("mp_scheme") || "tw",
    selectedSymbol: null,
    selectedInterval: "1h",
    lwChart: null,
    lwSeries: null,
    lwPriceLines: [],
    lwForecastLine: null,
    lwForecastUpper: null,
    lwForecastLower: null,
    forecastVisible: true,
    levelsVisible: false,
    lastTech: null,
    lastForecast: [],
    lastCandles: [],
    lastCandle: null,
    chartResizeObs: null,
    ws: null,
    wsRetryMs: 1200,
    newsLoaded: false,
    hasLiveSnapshot: false,
    lastCacheSaveMs: 0,
    lwLoadPromise: null,
  };

  const $ = (id) => document.getElementById(id);

  function savePins() {
    localStorage.setItem("mp_pins", JSON.stringify(state.pins));
  }

  function saveAlerts() {
    localStorage.setItem("mp_alerts", JSON.stringify(state.alerts));
  }

  function recordSymbolClick(symbol, weight = 1) {
    const sym = String(symbol || "").toUpperCase().trim();
    if (!sym) return;
    state.clicks[sym] = (Number(state.clicks[sym]) || 0) + weight;
    localStorage.setItem("mp_clicks", JSON.stringify(state.clicks));
    state.clicksDirty = true;
  }

  function getTopPreferredEntries(limit = 6) {
    return Object.entries(state.clicks)
      .filter(([, cnt]) => Number(cnt) > 0)
      .sort((a, b) => Number(b[1]) - Number(a[1]))
      .slice(0, limit);
  }

  function buildPreferredParam() {
    return getTopPreferredEntries(6)
      .map(([sym, cnt]) => `${sym}:${cnt}`)
      .join(",");
  }

  function showToast(text, type = "info") {
    const stack = $("toast-stack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = `toast-item ${type}`;
    el.textContent = text;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s ease";
      setTimeout(() => el.remove(), 260);
    }, 3600);
  }

  function playBeep() {
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = 880;
      gain.gain.value = 0.06;
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      setTimeout(() => {
        osc.stop();
        ctx.close().catch(() => {});
      }, 160);
    } catch {
      // Ignore autoplay errors
    }
  }

  function applyColorScheme() {
    document.body.classList.toggle("scheme-us", state.colorScheme === "us");
    document.body.classList.toggle("scheme-tw", state.colorScheme !== "us");
    const btn = $("color-scheme-btn");
    if (btn) btn.textContent = state.colorScheme === "us" ? "綠漲紅跌 (美)" : "紅漲綠跌 (台)";
  }

  function updateNotifyButton() {
    const btn = $("notify-perm-btn");
    if (!btn) return;
    if (!("Notification" in window)) {
      btn.textContent = "瀏覽器不支援";
      btn.disabled = true;
      return;
    }
    if (Notification.permission === "granted") {
      btn.textContent = "已啟用 ✓";
    } else if (Notification.permission === "denied") {
      btn.textContent = "已被封鎖";
    } else {
      btn.textContent = "啟用通知";
    }
  }

  function formatNumber(val, decimals = 2) {
    if (val == null || Number.isNaN(Number(val))) return "--";
    return Number(val).toLocaleString("zh-TW", {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    });
  }

  function smartDecimals(price, currency = "USD") {
    if (price < 0.05) return 4;
    if (price < 2) return 4;
    if (currency === "TWD") return price >= 100 ? 1 : 2;
    if (price >= 1000) return 2;
    if (price >= 1) return 2;
    if (price >= 0.01) return 4;
    return 6;
  }

  function currencySymbol(code) {
    if (code === "TWD") return "NT$";
    if (code === "USD") return "$";
    return code + " ";
  }

  function convertPrice(amount, fromCur, toCur) {
    const rates = state.fx.rates || {};
    const toUsd = (code) => {
      const c = String(code || "USD").toUpperCase();
      if (c === "USD") return 1;
      if (c === "USDT") {
        return rates.USDT_TWD && rates.TWD ? rates.USDT_TWD / rates.TWD : 1;
      }
      const q = state.quotes[c] || state.quotes[c + "USDT"];
      if (q && q.price > 0) {
        if (q.currency === "USD") return q.price;
        return rates[q.currency] ? q.price / rates[q.currency] : q.price;
      }
      return rates[c] ? 1 / rates[c] : 1;
    };
    const usdVal = amount * toUsd(fromCur);
    return usdVal / toUsd(toCur);
  }

  function marketLabel(market) {
    if (market === "us") return "美股";
    if (market === "tw") return "台股";
    if (market === "forex") return "外匯";
    return "幣圈";
  }

  function relativeTime(tsSeconds) {
    if (!tsSeconds) return "";
    const diff = Math.max(0, Math.floor(Date.now() / 1000) - tsSeconds);
    if (diff < 60) return "剛剛";
    if (diff < 3600) return `${Math.floor(diff / 60)} 分鐘前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小時前`;
    return `${Math.floor(diff / 86400)} 天前`;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function populateConverterStocks() {
    const fromGroup = $("conv-from-stocks");
    const toGroup = $("conv-to-stocks");
    if (!fromGroup || !toGroup) return;
    const prevFrom = $("conv-from").value;
    const prevTo = $("conv-to").value;
    const stocks = state.watchlist.filter((w) => w.market === "us" || w.market === "tw");
    const html = stocks
      .map((w) => `<option value="${escapeHtml(w.symbol)}">${escapeHtml(w.symbol)} (${escapeHtml(w.name)})</option>`)
      .join("");
    fromGroup.innerHTML = html;
    toGroup.innerHTML = html;
    if ([...$("conv-from").options].some((o) => o.value === prevFrom)) $("conv-from").value = prevFrom;
    if ([...$("conv-to").options].some((o) => o.value === prevTo)) $("conv-to").value = prevTo;
  }

  function renderFxTicker() {
    const r = state.fx.rates || {};
    $("ticker-usdtwd").textContent = r.TWD ? formatNumber(r.TWD, 2) : "--";
    $("ticker-usdttwd").textContent = r.USDT_TWD ? formatNumber(r.USDT_TWD, 2) : "--";

    if (state.fx.updated_at_ms) {
      const t = new Date(state.fx.updated_at_ms).toLocaleTimeString("zh-TW", { hour12: false });
      $("fx-updated-label").textContent = `更新 ${t}`;
    }

    const grid = $("fx-grid");
    if (!grid) return;
    const twd = r.TWD || 0;
    const crossTwd = (code) => (twd && r[code] ? twd / r[code] : null);
    const tiles = [
      { label: "USD / TWD", val: r.TWD, dec: 3, src: state.fx.sources?.TWD || "FX" },
      { label: "USDT / TWD", val: r.USDT_TWD, dec: 3, src: state.fx.sources?.USDT_TWD || "MAX" },
      { label: "JPY / TWD", val: crossTwd("JPY"), dec: 4, src: state.fx.sources?.JPY || "FX" },
      { label: "EUR / TWD", val: crossTwd("EUR"), dec: 3, src: state.fx.sources?.EUR || "FX" },
      { label: "GBP / TWD", val: crossTwd("GBP"), dec: 3, src: state.fx.sources?.GBP || "FX" },
      { label: "CNY / TWD", val: crossTwd("CNY"), dec: 3, src: state.fx.sources?.CNY || "FX" },
      { label: "AUD / TWD", val: crossTwd("AUD"), dec: 3, src: state.fx.sources?.AUD || "FX" },
      { label: "KRW / TWD", val: crossTwd("KRW"), dec: 4, src: state.fx.sources?.KRW || "FX" },
    ];
    grid.innerHTML = tiles
      .map(
        (t) => `<div class="fx-tile">
          <div class="fx-tile-label">${escapeHtml(t.label)}</div>
          <div class="fx-tile-val">${t.val != null ? formatNumber(t.val, t.dec) : "--"}</div>
          <div class="fx-tile-src">${escapeHtml(t.src)}</div>
        </div>`
      )
      .join("");
  }

  function renderMoversBar() {
    const bar = $("movers-bar");
    if (!bar) return;
    const allQuotes = Object.values(state.quotes);
    if (allQuotes.length < 2) {
      bar.classList.add("hidden");
      return;
    }
    const upCount = allQuotes.filter((q) => q.change_pct > 0.005).length;
    const downCount = allQuotes.filter((q) => q.change_pct < -0.005).length;
    const sorted = [...allQuotes].sort((a, b) => b.change_pct - a.change_pct);
    const best = sorted[0];
    const worst = sorted[sorted.length - 1];

    bar.classList.remove("hidden");
    bar.innerHTML = `
      <span class="breadth-pill">漲 <strong class="breadth-up">${upCount}</strong> · 跌 <strong class="breadth-down">${downCount}</strong></span>
      <button class="mover-pill up" data-sym="${escapeHtml(best.symbol)}">領漲 ${escapeHtml(best.name)} ${best.change_pct >= 0 ? "+" : ""}${best.change_pct.toFixed(2)}%</button>
      <button class="mover-pill down" data-sym="${escapeHtml(worst.symbol)}">領跌 ${escapeHtml(worst.name)} ${worst.change_pct >= 0 ? "+" : ""}${worst.change_pct.toFixed(2)}%</button>
    `;
    bar.querySelectorAll(".mover-pill").forEach((btn) => {
      btn.addEventListener("click", () => openDetail(btn.dataset.sym));
    });
  }

  function renderQuotes(flashMap = {}) {
    const list = $("quote-list");
    const qLower = state.searchQuery.trim().toLowerCase();
    const pinSet = new Set(state.pins.map((s) => s.toUpperCase()));

    let items = state.watchlist.filter((w) => {
      if (state.marketFilter === "starred" && !pinSet.has(w.symbol.toUpperCase())) return false;
      if (state.marketFilter === "etf" && !w.is_etf) return false;
      if (!["all", "starred", "etf"].includes(state.marketFilter) && w.market !== state.marketFilter) return false;
      if (qLower) {
        const hitSym = w.symbol.toLowerCase().includes(qLower);
        const hitName = w.name.toLowerCase().includes(qLower);
        return hitSym || hitName;
      }
      return true;
    });

    items = [...items].sort((a, b) => {
      const aSym = a.symbol.toUpperCase();
      const bSym = b.symbol.toUpperCase();
      if (state.sortBy === "gain") {
        const ap = state.quotes[aSym]?.change_pct ?? -9999;
        const bp = state.quotes[bSym]?.change_pct ?? -9999;
        return bp - ap;
      }
      if (state.sortBy === "loss") {
        const ap = state.quotes[aSym]?.change_pct ?? 9999;
        const bp = state.quotes[bSym]?.change_pct ?? 9999;
        return ap - bp;
      }
      const aPin = pinSet.has(aSym);
      const bPin = pinSet.has(bSym);
      if (aPin !== bPin) return aPin ? -1 : 1;
      if (aPin && bPin) {
        return state.pins.indexOf(aSym) - state.pins.indexOf(bSym);
      }
      return 0;
    });

    if (!items.length) {
      const msg = state.marketFilter === "starred"
        ? "尚未置頂任何標的，點擊任一卡片左側的 ☆ 即可加入自選置頂。"
        : qLower
          ? `找不到符合「${escapeHtml(state.searchQuery)}」的標的。`
          : "此分類尚無追蹤標的，點右上角「＋」新增。";
      list.innerHTML = `<div class="skeleton-card">${msg}</div>`;
      return;
    }

    list.innerHTML = items
      .map((w) => {
        const sym = w.symbol.toUpperCase();
        const isPinned = pinSet.has(sym);
        const q = state.quotes[sym];
        const flashCls = flashMap[sym] || "";
        const starBtn = `<button class="pin-btn ${isPinned ? "pinned" : ""}" data-pin="${escapeHtml(sym)}" title="${isPinned ? "取消置頂" : "置頂自選"}" aria-label="置頂">${isPinned ? "★" : "☆"}</button>`;

        const etfBadge = (w.is_etf || (q && q.is_etf)) ? `<span class="etf-tag">ETF</span>` : "";

        if (!q) {
          return `<div class="quote-card" data-symbol="${escapeHtml(w.symbol)}">
            <div class="q-left">
              <div class="q-name-row">
                ${starBtn}
                <span class="q-name">${escapeHtml(w.name)}</span>
                <span class="market-tag ${w.market}">${marketLabel(w.market)}</span>
                ${etfBadge}
              </div>
              <div class="q-meta">${escapeHtml(w.symbol)} · 等待即時報價…</div>
            </div>
            <div class="q-right"><div class="q-price">--</div></div>
          </div>`;
        }

        const pct = Number(q.change_pct || 0);
        const dirCls = pct > 0.005 ? "up" : pct < -0.005 ? "down" : "flat";
        const targetCur = state.displayCurrency === "USD" ? "USD" : "TWD";
        const otherCur = targetCur === "TWD" ? "USD" : "TWD";
        const mainVal = q.currency === targetCur ? q.price : convertPrice(q.price, q.currency, targetCur);
        const mainDec = smartDecimals(mainVal, targetCur);
        const mainPrice = `${currencySymbol(targetCur)}${formatNumber(mainVal, targetCur === "TWD" && mainVal >= 1000 ? 0 : mainDec)}`;

        const otherVal = q.currency === otherCur ? q.price : convertPrice(q.price, q.currency, otherCur);
        const otherDec = smartDecimals(otherVal, otherCur);
        const otherLabel = q.currency === otherCur ? "原價" : "≈";
        const subLine = `${otherLabel} ${currencySymbol(otherCur)}${formatNumber(otherVal, otherCur === "TWD" && otherVal >= 1000 ? 0 : otherDec)}`;

        return `<div class="quote-card ${flashCls}" data-symbol="${escapeHtml(q.symbol)}">
          <div class="q-left">
            <div class="q-name-row">
              ${starBtn}
              <span class="q-name">${escapeHtml(q.name)}</span>
              <span class="market-tag ${q.market}">${marketLabel(q.market)}</span>
              ${etfBadge}
            </div>
            <div class="q-meta">
              <span>${escapeHtml(q.symbol)}</span>
              <span>·</span>
              <span>${escapeHtml(q.session_status)}</span>
            </div>
          </div>
          <div class="q-right">
            <div class="q-price">${mainPrice}</div>
            ${subLine ? `<div class="q-converted">${subLine}</div>` : ""}
            <span class="q-pct ${dirCls}">${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%</span>
          </div>
        </div>`;
      })
      .join("");

    list.querySelectorAll(".pin-btn").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const sym = btn.dataset.pin.toUpperCase();
        const idx = state.pins.map((s) => s.toUpperCase()).indexOf(sym);
        if (idx >= 0) {
          state.pins.splice(idx, 1);
          showToast(`已取消置頂 ${sym}`);
        } else {
          state.pins.unshift(sym);
          recordSymbolClick(sym, 2);
          showToast(`已置頂 ${sym} ★`);
        }
        savePins();
        renderQuotes();
      });
    });

    list.querySelectorAll(".quote-card").forEach((el) => {
      el.addEventListener("click", () => {
        openDetail(el.dataset.symbol);
      });
    });

    if (Object.keys(flashMap).length > 0) {
      setTimeout(() => {
        list.querySelectorAll(".flash-up, .flash-down").forEach((el) => {
          el.classList.remove("flash-up", "flash-down");
        });
      }, 450);
    }
  }

  function checkPriceAlerts(updatedQuotes) {
    let changed = false;
    updatedQuotes.forEach((q) => {
      const sym = q.symbol.toUpperCase();
      state.alerts.forEach((a) => {
        if (a.triggered || a.symbol !== sym) return;
        const hit = a.cond === "above" ? q.price >= a.price : q.price <= a.price;
        if (hit) {
          a.triggered = true;
          changed = true;
          const label = a.cond === "above" ? "高於" : "低於";
          const msg = `🔔 到價提醒：${q.name} (${sym}) 已${label} ${a.price}（現價 ${q.price}）`;
          showToast(msg, "alert");
          playBeep();
          if ("Notification" in window && Notification.permission === "granted") {
            try {
              new Notification("MarketPulse 到價提醒", { body: msg, icon: "/icon.svg" });
            } catch {
              // Ignore notification errors in restricted contexts
            }
          }
        }
      });
    });
    if (changed) {
      saveAlerts();
      renderAlertsForSelected();
    }
  }

  function renderAlertsForSelected() {
    const container = $("alert-list");
    if (!container || !state.selectedSymbol) return;
    const items = state.alerts.filter((a) => a.symbol === state.selectedSymbol);
    container.innerHTML = items
      .map((a) => {
        const condTxt = a.cond === "above" ? "≥" : "≤";
        const tagCls = a.triggered ? "alert-tag triggered" : "alert-tag";
        const prefix = a.triggered ? "✓ 已觸發 " : "🔔 ";
        return `<span class="${tagCls}">${prefix}${condTxt} ${formatNumber(a.price, smartDecimals(a.price, state.quotes[a.symbol]?.currency || "USD"))} <button class="alert-del" data-id="${escapeHtml(a.id)}" aria-label="刪除提醒">✕</button></span>`;
      })
      .join("");
    container.querySelectorAll(".alert-del").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.alerts = state.alerts.filter((a) => a.id !== btn.dataset.id);
        saveAlerts();
        renderAlertsForSelected();
      });
    });
  }

  function updateDetailHeaderIfOpen() {
    if (!state.selectedSymbol) return;
    const q = state.quotes[state.selectedSymbol];
    if (!q) return;
    $("detail-name").textContent = q.name;
    $("detail-symbol").textContent = q.symbol;
    $("detail-session").textContent = `${q.session_status} · ${q.source}`;

    const targetCur = state.displayCurrency === "USD" ? "USD" : "TWD";
    const otherCur = targetCur === "TWD" ? "USD" : "TWD";
    const mainPrice = q.currency === targetCur ? q.price : convertPrice(q.price, q.currency, targetCur);
    const mainChange = q.currency === targetCur ? q.change : convertPrice(q.change, q.currency, targetCur);
    const dec = smartDecimals(mainPrice, targetCur);
    $("detail-price").textContent = `${currencySymbol(targetCur)}${formatNumber(mainPrice, targetCur === "TWD" && mainPrice >= 1000 ? 0 : dec)}`;
    const pct = Number(q.change_pct || 0);
    const chgEl = $("detail-change");
    chgEl.textContent = `${mainChange >= 0 ? "+" : ""}${formatNumber(mainChange, dec)} (${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%)`;
    chgEl.className = "detail-change " + (pct > 0 ? "up" : pct < 0 ? "down" : "");

    const otherVal = q.currency === otherCur ? q.price : convertPrice(q.price, q.currency, otherCur);
    const otherDec = smartDecimals(otherVal, otherCur);
    const otherLabel = q.currency === otherCur ? "原價" : "換算約";
    $("detail-converted").textContent = `${otherLabel} ${currencySymbol(otherCur)}${formatNumber(otherVal, otherCur === "TWD" && otherVal >= 1000 ? 0 : otherDec)}`;
  }

  function saveSnapshotCache(force = false) {
    const now = Date.now();
    if (!force && now - state.lastCacheSaveMs < 8000) return;
    if (!state.watchlist || !state.watchlist.length) return;
    state.lastCacheSaveMs = now;
    try {
      localStorage.setItem(
        SNAPSHOT_CACHE_KEY,
        JSON.stringify({
          watchlist: state.watchlist,
          quotes: state.quotes,
          fx: state.fx,
          feed_status: state.feedStatus,
          saved_at_ms: now,
        })
      );
    } catch {
      // Ignore storage quota issues
    }
  }

  function applySnapshotPayload(msg, isLive = true) {
    state.watchlist = msg.watchlist || [];
    if (Array.isArray(msg.quotes)) {
      state.quotes = {};
      msg.quotes.forEach((q) => {
        if (q && q.symbol) state.quotes[q.symbol.toUpperCase()] = q;
      });
    } else if (msg.quotes && typeof msg.quotes === "object") {
      state.quotes = { ...msg.quotes };
    }
    if (msg.fx) state.fx = msg.fx;
    if (msg.feed_status) state.feedStatus = msg.feed_status;
    populateConverterStocks();
    renderFxTicker();
    renderMoversBar();
    renderQuotes();
    updateConverter();
    renderFeedStatus();
    if (isLive) {
      state.hasLiveSnapshot = true;
      saveSnapshotCache(true);
      if (msg.app_version) {
        checkAppVersion({ version: msg.app_version, notes: msg.release_notes || "" });
      }
    }
  }

  function hydrateCachedSnapshot() {
    const cached = loadJson(SNAPSHOT_CACHE_KEY, null);
    if (!cached || !Array.isArray(cached.watchlist) || !cached.watchlist.length) return false;
    applySnapshotPayload(cached, false);
    const label = $("ws-label");
    if (label) label.textContent = "更新即時報價中…";
    return true;
  }

  function fetchInitialSnapshotFallback() {
    setTimeout(async () => {
      if (state.hasLiveSnapshot) return;
      try {
        const res = await fetch("/api/snapshot", { cache: "no-store" });
        if (!res.ok || state.hasLiveSnapshot) return;
        const data = await res.json();
        if (state.hasLiveSnapshot) return;
        applySnapshotPayload(data, true);
        const label = $("ws-label");
        if (label && state.ws?.readyState !== WebSocket.OPEN) {
          label.textContent = "已載入最新報價，連線串流中…";
        }
      } catch {
        // WS retry loop will keep trying
      }
    }, 1500);
  }

  function loadScriptOnce(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.async = true;
      s.onload = () => resolve(true);
      s.onerror = () => reject(new Error(`Failed to load ${src}`));
      document.head.appendChild(s);
    });
  }

  function ensureLightweightCharts() {
    if (window.LightweightCharts) return Promise.resolve(true);
    if (state.lwLoadPromise) return state.lwLoadPromise;
    state.lwLoadPromise = loadScriptOnce(LW_LOCAL_URL)
      .catch(() => loadScriptOnce(LW_CDN_URL))
      .then(() => Boolean(window.LightweightCharts))
      .catch(() => false);
    return state.lwLoadPromise;
  }

  function updateLiveCandle(updatedQuotes) {
    if (!state.selectedSymbol || !state.lwSeries || !state.lastCandle) return;
    const q = updatedQuotes.find((x) => x.symbol.toUpperCase() === state.selectedSymbol);
    if (!q || !q.price) return;
    state.lastCandle.close = q.price;
    if (q.price > state.lastCandle.high) state.lastCandle.high = q.price;
    if (q.price < state.lastCandle.low) state.lastCandle.low = q.price;
    try {
      state.lwSeries.update(state.lastCandle);
      if (state.lwForecastLine && state.lastForecast.length > 0 && state.lastCandle.time >= state.lastForecast[0].time) {
        const fcAnchor = buildAnchoredForecast(state.lastForecast, state.lastCandle);
        if (fcAnchor.length >= 2) {
          state.lwForecastLine.setData(fcAnchor.map((p) => ({ time: p.time, value: p.price })));
          if (state.lwForecastUpper) {
            state.lwForecastUpper.setData(fcAnchor.map((p) => ({ time: p.time, value: p.upper })));
          }
          if (state.lwForecastLower) {
            state.lwForecastLower.setData(fcAnchor.map((p) => ({ time: p.time, value: p.lower })));
          }
        }
      }
    } catch {
      // Ignore transient chart update errors
    }
  }

  function updateConverter() {
    const amount = parseFloat($("conv-amount").value || "0");
    const fromCode = $("conv-from").value;
    const toCode = $("conv-to").value;
    if (!amount || amount <= 0 || Number.isNaN(amount)) {
      $("conv-result").textContent = "0";
      $("conv-rate-line").textContent = "";
      return;
    }
    const result = convertPrice(amount, fromCode, toCode);
    const unit = convertPrice(1, fromCode, toCode);
    $("conv-result").textContent = formatNumber(result, smartDecimals(result, toCode));
    $("conv-rate-line").textContent = `即時參考匯率：1 ${fromCode} ≈ ${formatNumber(unit, smartDecimals(unit, toCode))} ${toCode}`;
  }

  // WebSocket stream with auto-reconnect
  function connectWS() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/stream`);
    state.ws = ws;

    ws.onopen = () => {
      state.wsRetryMs = 1200;
      $("ws-dot").className = "ws-dot online";
      $("ws-label").textContent = "即時串流中";
    };

    ws.onmessage = (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }
      if (msg.type === "snapshot") {
        applySnapshotPayload(msg, true);
      } else if (msg.type === "quote_update") {
        const flashMap = {};
        const batch = msg.quotes || [];
        batch.forEach((q) => {
          const key = q.symbol.toUpperCase();
          const prev = state.quotes[key];
          if (prev && q.price !== prev.price) {
            flashMap[key] = q.price > prev.price ? "flash-up" : "flash-down";
          }
          state.quotes[key] = q;
        });
        const t = new Date(msg.server_time_ms || Date.now()).toLocaleTimeString("zh-TW", { hour12: false });
        $("ws-label").textContent = `即時 · ${t}`;
        saveSnapshotCache(false);
        renderMoversBar();
        renderQuotes(flashMap);
        renderFxTicker();
        updateDetailHeaderIfOpen();
        updateLiveCandle(batch);
        updateConverter();
        checkPriceAlerts(batch);
      } else if (msg.type === "fx_update") {
        if (msg.fx) state.fx = msg.fx;
        renderFxTicker();
        renderQuotes();
        updateConverter();
      } else if (msg.type === "watchlist_update") {
        state.watchlist = msg.watchlist || [];
        populateConverterStocks();
        renderQuotes();
      } else if (msg.type === "heartbeat") {
        if (msg.feed_status) {
          state.feedStatus = msg.feed_status;
          renderFeedStatus();
        }
      }
    };

    ws.onclose = () => {
      $("ws-dot").className = "ws-dot offline";
      $("ws-label").textContent = "重新連線中…";
      setTimeout(connectWS, state.wsRetryMs);
      state.wsRetryMs = Math.min(10000, state.wsRetryMs * 1.5);
    };

    ws.onerror = () => ws.close();
  }

  setInterval(() => {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send("ping");
    }
  }, 25000);

  function renderNewsPrefBar() {
    const bar = $("news-pref-bar");
    if (!bar) return;
    const top = getTopPreferredEntries(3);
    if (!top.length) {
      bar.classList.add("hidden");
      bar.innerHTML = "";
      return;
    }
    const labels = top.map(([sym]) => {
      const w = state.watchlist.find((x) => x.symbol.toUpperCase() === sym);
      return w ? w.name : sym;
    });
    bar.innerHTML = `<span>🎯 依你常看優先：${escapeHtml(labels.join(" · "))}</span><button id="pref-reset-btn" class="pref-reset-btn" type="button">重置</button>`;
    bar.classList.remove("hidden");
    const resetBtn = $("pref-reset-btn");
    if (resetBtn) {
      resetBtn.addEventListener("click", () => {
        state.clicks = {};
        localStorage.removeItem("mp_clicks");
        state.clicksDirty = false;
        showToast("已重置常看新聞排序");
        loadNews(false);
      });
    }
  }

  // News tab
  async function loadNews(force = false) {
    const list = $("news-list");
    renderNewsPrefBar();
    if (force) list.innerHTML = `<div class="skeleton-card">重新整理最新新聞中…</div>`;
    try {
      const pref = buildPreferredParam();
      const prefQs = pref ? `&preferred=${encodeURIComponent(pref)}` : "";
      const res = await fetch(`/api/news?market=${state.newsFilter}&refresh=${force ? "true" : "false"}${prefQs}`);
      const data = await res.json();
      const items = data.items || [];
      state.newsLoaded = true;
      state.clicksDirty = false;
      if (!items.length) {
        list.innerHTML = `<div class="skeleton-card">目前暫無新聞，請稍後重試。</div>`;
        return;
      }
      list.innerHTML = items
        .map((n) => {
          const sentText = n.sentiment === "bullish" ? "偏多" : n.sentiment === "bearish" ? "偏空" : "中性";
          const rightLabel = n.impact_label || `大盤 · ${sentText}`;
          const broadTag =
            n.impact_scope === "broad_market" || n.impact_scope === "mixed"
              ? `<span class="market-tag impact-tag broad">大盤</span>`
              : "";
          const prefTag = n.personalized ? `<span class="pref-badge">★ 你常看</span>` : "";
          const symTags = (n.symbols || [])
            .slice(0, 4)
            .map((s) => {
              const w = state.watchlist.find((x) => x.symbol.toUpperCase() === s.toUpperCase());
              const cls = w && w.is_etf ? "etf-tag" : "market-tag";
              return `<span class="${cls}">${escapeHtml(s)}</span>`;
            })
            .join("");
          const trBadge = n.translated ? `<span class="tr-badge" title="已自動翻譯為繁體中文">譯</span>` : "";
          return `<a class="news-card" href="${escapeHtml(n.url)}" target="_blank" rel="noopener noreferrer">
            <div class="news-top">
              <span>${escapeHtml(n.source)}${trBadge} · ${relativeTime(n.published_ts)}</span>
              <span class="sent-badge ${n.sentiment}" title="${escapeHtml(rightLabel)}">${escapeHtml(rightLabel)}</span>
            </div>
            <div class="news-title">${escapeHtml(n.title)}</div>
            ${n.summary ? `<div class="news-summary">${escapeHtml(n.summary)}</div>` : ""}
            ${prefTag || broadTag || symTags ? `<div class="news-tags">${prefTag}${broadTag}${symTags}</div>` : ""}
          </a>`;
        })
        .join("");
    } catch {
      list.innerHTML = `<div class="skeleton-card">新聞載入失敗，請確認網路連線。</div>`;
    }
  }

  // Chart helpers
  function clearPriceLines() {
    if (state.lwSeries && state.lwPriceLines.length) {
      state.lwPriceLines.forEach((line) => {
        try {
          state.lwSeries.removePriceLine(line);
        } catch {
          // ignore
        }
      });
    }
    state.lwPriceLines = [];
  }

  function renderLevelsStrip() {
    const strip = $("chart-levels-strip");
    if (!strip) return;
    const tech = state.lastTech;
    const fc = state.lastForecast;
    const cur = state.quotes[state.selectedSymbol]?.currency || "USD";
    const fmt = (v) => (v != null && v > 0 ? formatNumber(v, smartDecimals(v, cur)) : "--");
    const chips = [];

    if (fc && fc.length >= 2) {
      const anchored = state.lastCandle ? buildAnchoredForecast(fc, state.lastCandle) : fc;
      const endPt = anchored[anchored.length - 1];
      chips.push(`<span class="level-chip"><span class="level-dot fc"></span>AI 預測 <strong>${fmt(endPt.price)}</strong></span>`);
      chips.push(`<span class="level-chip">可能區間 <strong>${fmt(endPt.lower)}–${fmt(endPt.upper)}</strong></span>`);
    }
    if (tech) {
      if (tech.resistance > 0) chips.push(`<span class="level-chip"><span class="level-dot res"></span>天花板 <strong>${fmt(tech.resistance)}</strong></span>`);
      if (tech.ema20 > 0) chips.push(`<span class="level-chip"><span class="level-dot ema"></span>均線 <strong>${fmt(tech.ema20)}</strong></span>`);
      if (tech.support > 0) chips.push(`<span class="level-chip"><span class="level-dot sup"></span>地板 <strong>${fmt(tech.support)}</strong></span>`);
    }

    if (!chips.length) {
      strip.classList.add("hidden");
      strip.innerHTML = "";
      return;
    }
    strip.innerHTML = chips.join("");
    strip.classList.remove("hidden");
  }

  function applyChartZoom() {
    if (!state.lwChart || !state.lastCandles.length) return;
    const total = state.lastCandles.length;
    const fcSteps = state.forecastVisible && state.lastForecast.length > 1 ? state.lastForecast.length - 1 : 0;
    const fromIdx = Math.max(0, total - 36);
    const toIdx = total + fcSteps + 2;
    try {
      state.lwChart.timeScale().setVisibleLogicalRange({ from: fromIdx, to: toIdx });
    } catch {
      state.lwChart.timeScale().fitContent();
    }
  }

  function applyTechnicalOverlays(tech) {
    state.lastTech = tech || null;
    clearPriceLines();
    renderLevelsStrip();
    if (!state.levelsVisible || !state.lwSeries || !tech || !window.LightweightCharts) return;
    const lineStyleDashed = window.LightweightCharts.LineStyle?.Dashed ?? 2;
    const specs = [
      { price: tech.resistance, color: "rgba(239, 68, 68, 0.48)" },
      { price: tech.ema20, color: "rgba(56, 189, 248, 0.48)" },
      { price: tech.support, color: "rgba(34, 197, 94, 0.48)" },
    ];
    specs.forEach((s) => {
      if (s.price && s.price > 0) {
        try {
          const pl = state.lwSeries.createPriceLine({
            price: s.price,
            color: s.color,
            lineWidth: 1,
            lineStyle: lineStyleDashed,
            axisLabelVisible: false,
            title: "",
          });
          state.lwPriceLines.push(pl);
        } catch {
          // ignore
        }
      }
    });
  }

  function clearForecastSeries() {
    if (state.lwChart) {
      ["lwForecastLine", "lwForecastUpper", "lwForecastLower"].forEach((key) => {
        if (state[key]) {
          try {
            state.lwChart.removeSeries(state[key]);
          } catch {
            // ignore
          }
          state[key] = null;
        }
      });
    }
    if (state.lwSeries && typeof state.lwSeries.setMarkers === "function") {
      try {
        state.lwSeries.setMarkers([]);
      } catch {
        // ignore
      }
    }
  }

  function buildAnchoredForecast(forecastPoints, lastCandle) {
    if (!Array.isArray(forecastPoints) || forecastPoints.length < 2) return [];
    if (!lastCandle || !(lastCandle.close > 0) || !lastCandle.time) return forecastPoints;
    const fc0 = forecastPoints[0];
    const basePrice = Number(fc0?.price || 0);
    const ratio = basePrice > 0 ? Number(lastCandle.close) / basePrice : 1;
    const anchored = [
      {
        time: Number(lastCandle.time),
        price: Number(lastCandle.close),
        upper: Number(lastCandle.close),
        lower: Number(lastCandle.close),
      },
    ];
    let prevTs = Number(lastCandle.time);
    for (let i = 1; i < forecastPoints.length; i++) {
      const p = forecastPoints[i];
      const stepDelta = i >= 1 ? Math.max(60, Number(p.time) - Number(forecastPoints[i - 1].time)) : 3600;
      const ts = Math.max(prevTs + stepDelta, Number(p.time));
      prevTs = ts;
      const price = Number(p.price) * ratio;
      const upper = Math.max(price, Number(p.upper) * ratio);
      const lower = Math.min(price, Number(p.lower) * ratio);
      anchored.push({ time: ts, price, upper, lower });
    }
    return anchored;
  }

  function applyForecastOverlay(forecastPoints) {
    state.lastForecast = Array.isArray(forecastPoints) ? forecastPoints : [];
    clearForecastSeries();
    renderLevelsStrip();
    if (!state.forecastVisible || state.lastForecast.length < 2) {
      if (state.lwChart && window.LightweightCharts) {
        applyChartZoom();
      } else if (state.lastCandles.length) {
        drawFallbackCanvas(state.lastCandles, []);
      }
      return;
    }

    const anchored = state.lastCandle ? buildAnchoredForecast(state.lastForecast, state.lastCandle) : state.lastForecast;

    if (window.LightweightCharts && state.lwChart && state.lwSeries) {
      const LineStyle = window.LightweightCharts.LineStyle || { Dashed: 2, Dotted: 1 };
      const lineData = anchored.map((p) => ({ time: p.time, value: p.price }));
      const upperData = anchored.map((p) => ({ time: p.time, value: p.upper }));
      const lowerData = anchored.map((p) => ({ time: p.time, value: p.lower }));

      state.lwForecastUpper = state.lwChart.addLineSeries({
        color: "rgba(168, 85, 247, 0.30)",
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
        autoscaleInfoProvider: () => null,
      });
      state.lwForecastUpper.setData(upperData);

      state.lwForecastLower = state.lwChart.addLineSeries({
        color: "rgba(168, 85, 247, 0.30)",
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
        autoscaleInfoProvider: () => null,
      });
      state.lwForecastLower.setData(lowerData);

      state.lwForecastLine = state.lwChart.addLineSeries({
        color: "#a855f7",
        lineWidth: 2,
        lineStyle: LineStyle.Dashed,
        title: "",
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: true,
      });
      state.lwForecastLine.setData(lineData);

      if (state.lastCandle && typeof state.lwSeries.setMarkers === "function") {
        try {
          state.lwSeries.setMarkers([
            {
              time: state.lastCandle.time,
              position: "inBar",
              color: "#a855f7",
              shape: "circle",
              size: 1,
            },
          ]);
        } catch {
          // ignore
        }
      }

      state.lwChart.applyOptions({ timeScale: { rightOffset: 3 } });
      applyChartZoom();
    } else if (state.lastCandles.length) {
      drawFallbackCanvas(state.lastCandles, anchored);
    }
  }

  function drawFallbackCanvas(candles, forecast = []) {
    const canvas = $("fallback-canvas");
    const lwDiv = $("lw-chart");
    lwDiv.classList.add("hidden");
    canvas.classList.remove("hidden");
    const rect = canvas.parentElement.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.max(300, rect.width * dpr);
    canvas.height = Math.max(180, rect.height * dpr);
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    const w = rect.width;
    const h = rect.height;
    ctx.clearRect(0, 0, w, h);
    if (!candles || !candles.length) return;

    const showFc = state.forecastVisible && Array.isArray(forecast) && forecast.length >= 2;
    const fcTail = showFc ? forecast.slice(1) : [];
    const totalPts = candles.length + fcTail.length;

    const values = candles.map((c) => c.close);
    if (showFc) {
      forecast.forEach((p) => {
        values.push(p.upper, p.lower, p.price);
      });
    }
    const min = Math.min(...values);
    const max = Math.max(...values);
    const span = max - min || 1;
    const pad = 16;
    const xAt = (idx) => pad + (idx / Math.max(1, totalPts - 1)) * (w - pad * 2);
    const yAt = (val) => h - pad - ((val - min) / span) * (h - pad * 2);

    const isUp = candles[candles.length - 1].close >= candles[0].close;
    const color = getComputedStyle(document.body).getPropertyValue(isUp ? "--up" : "--down").trim() || "#38bdf8";

    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.setLineDash([]);
    ctx.beginPath();
    candles.forEach((c, i) => {
      const x = xAt(i);
      const y = yAt(c.close);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    if (showFc) {
      const startIdx = candles.length - 1;
      // Shaded forecast cone
      ctx.fillStyle = "rgba(168, 85, 247, 0.14)";
      ctx.beginPath();
      forecast.forEach((p, i) => {
        const x = xAt(startIdx + i);
        const y = yAt(p.upper);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      for (let i = forecast.length - 1; i >= 0; i--) {
        ctx.lineTo(xAt(startIdx + i), yAt(forecast[i].lower));
      }
      ctx.closePath();
      ctx.fill();

      // Purple dashed trend line
      ctx.strokeStyle = "#a855f7";
      ctx.lineWidth = 2;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      forecast.forEach((p, i) => {
        const x = xAt(startIdx + i);
        const y = yAt(p.price);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
      ctx.setLineDash([]);
    }
  }

  async function loadCandles(symbol, interval) {
    const loading = $("chart-loading");
    loading.textContent = "載入 K 線中…";
    loading.classList.remove("hidden");
    state.lastCandle = null;
    state.lastCandles = [];
    state.lastForecast = [];
    state.lastTech = null;
    clearForecastSeries();
    renderLevelsStrip();
    try {
      const [res] = await Promise.all([
        fetch(`/api/candles/${encodeURIComponent(symbol)}?interval=${interval}`),
        ensureLightweightCharts(),
      ]);
      const data = await res.json();
      const candles = data.candles || [];
      state.lastCandles = candles;
      loading.classList.add("hidden");
      if (!candles.length) {
        drawFallbackCanvas([]);
        return;
      }

      if (window.LightweightCharts) {
        $("fallback-canvas").classList.add("hidden");
        const container = $("lw-chart");
        container.classList.remove("hidden");
        if (!state.lwChart) {
          state.lwChart = window.LightweightCharts.createChart(container, {
            width: container.clientWidth || 340,
            height: 250,
            layout: {
              background: { color: "#0a101d" },
              textColor: "#94a3b8",
            },
            grid: {
              vertLines: { color: "rgba(148,163,184,0.05)" },
              horzLines: { color: "rgba(148,163,184,0.05)" },
            },
            timeScale: { timeVisible: true, rightOffset: 4, borderColor: "rgba(148,163,184,0.14)" },
            rightPriceScale: {
              borderColor: "rgba(148,163,184,0.14)",
              scaleMargins: { top: 0.14, bottom: 0.14 },
            },
          });
          if (window.ResizeObserver) {
            state.chartResizeObs = new ResizeObserver(() => {
              if (state.lwChart && container.clientWidth > 0) {
                state.lwChart.applyOptions({ width: container.clientWidth });
              }
            });
            state.chartResizeObs.observe(container);
          }
        } else if (container.clientWidth > 0) {
          state.lwChart.applyOptions({ width: container.clientWidth });
        }

        const upColor = getComputedStyle(document.body).getPropertyValue("--up").trim() || "#ef4444";
        const downColor = getComputedStyle(document.body).getPropertyValue("--down").trim() || "#22c55e";
        clearPriceLines();
        if (state.lwSeries) {
          state.lwChart.removeSeries(state.lwSeries);
        }
        state.lwSeries = state.lwChart.addCandlestickSeries({
          upColor,
          downColor,
          wickUpColor: upColor,
          wickDownColor: downColor,
          borderVisible: false,
          priceLineVisible: false,
          lastValueVisible: true,
        });
        state.lwSeries.setData(candles);
        state.lastCandle = { ...candles[candles.length - 1] };
        applyChartZoom();
      } else {
        drawFallbackCanvas(candles);
      }
    } catch {
      loading.textContent = "K 線載入失敗";
    }
  }

  async function loadAnalysis(symbol, interval = "1h", force = false) {
    const area = $("analysis-area");
    area.innerHTML = `<div class="skeleton-card">${force ? "正在重新彙整即時新聞與 AI 分析…" : "分析即時量價與新聞中…"}</div>`;
    try {
      const res = await fetch(
        `/api/analysis/${encodeURIComponent(symbol)}?interval=${encodeURIComponent(interval)}&force=${force ? "true" : "false"}`
      );
      const r = await res.json();
      if (state.selectedSymbol !== symbol.toUpperCase() || state.selectedInterval !== interval) return;
      const t = r.technical || {};
      applyTechnicalOverlays(t);
      applyForecastOverlay(r.forecast_series || []);

      const modeBadge = r.mode === "gemini"
        ? `<span class="mode-pill gemini">AI 白話分析</span>`
        : `<span class="mode-pill quant">白話分析模式</span>`;

      const heatLabel = (() => {
        const rsi = Number(t.rsi14);
        if (!Number.isFinite(rsi)) return "計算中";
        if (rsi >= 72) return "熱過頭了";
        if (rsi >= 55) return "買氣不錯";
        if (rsi <= 28) return "跌蠻深了";
        if (rsi <= 45) return "想賣較多";
        return "剛剛好";
      })();
      const pushLabel = (() => {
        const hist = Number(t.macd_hist);
        if (!Number.isFinite(hist) || hist === 0) return "原地晃";
        return hist > 0 ? "往上推" : "往下壓";
      })();
      const crowdLabel = (() => {
        const vr = Number(t.volume_ratio);
        if (!Number.isFinite(vr)) return "計算中";
        if (vr >= 1.5) return "很熱絡";
        if (vr <= 0.7) return "偏冷清";
        return "正常";
      })();
      const plainBias = t.bias === "偏多" ? "買氣較旺" : t.bias === "偏空" ? "想賣較多" : "原地整理";

      const newsHtml = (r.related_news || [])
        .map((n) => {
          const sTxt = n.sentiment === "bullish" ? "偏多" : n.sentiment === "bearish" ? "偏空" : "中性";
          const trBadge = n.translated ? `<span class="tr-badge" title="已自動翻譯為繁體中文">譯</span>` : "";
          return `<a class="news-card" style="padding:10px 12px" href="${escapeHtml(n.url)}" target="_blank" rel="noopener noreferrer">
            <div class="news-top"><span>${escapeHtml(n.source)}${trBadge} · ${relativeTime(n.published_ts)}</span><span class="sent-badge ${n.sentiment}">${sTxt}</span></div>
            <div class="news-title" style="font-size:13px">${escapeHtml(n.title)}</div>
          </a>`;
        })
        .join("");

      const lrn = r.learning;
      const learningHtml = lrn
        ? `<div class="learning-box">
            <div class="learning-head">
              <span class="learning-badge">🧠 過去預測準確度</span>
              <span class="muted small">已修正 ${lrn.model_updates ?? 0} 次</span>
            </div>
            <div class="learning-grid">
              <div class="metric-box"><div class="metric-label">參考樣本</div><div class="metric-val">${lrn.total_samples ?? 0}</div></div>
              <div class="metric-box"><div class="metric-label">方向猜對</div><div class="metric-val">${Number(lrn.direction_accuracy ?? 0).toFixed(1)}%</div></div>
              <div class="metric-box"><div class="metric-label">範圍有中</div><div class="metric-val">${Number(lrn.band_hit_rate ?? 0).toFixed(1)}%</div></div>
              <div class="metric-box"><div class="metric-label">平均差約</div><div class="metric-val">${Number(lrn.avg_error_pct ?? 0).toFixed(2)}%</div></div>
            </div>
            <div class="learning-foot muted">實際追蹤對答案 ${lrn.live_verified ?? 0} 次 · 等待到期 ${lrn.pending_live ?? 0} 次</div>
          </div>`
        : "";

      area.innerHTML = `
        <div class="analysis-card">
          <div class="analysis-mode-row">
            ${modeBadge}
            <span>${new Date(r.generated_at).toLocaleTimeString("zh-TW", { hour12: false })} 更新</span>
          </div>
          <div class="analysis-headline">${escapeHtml(r.headline)}</div>
          <div class="muted small" style="font-weight:700;margin-top:8px">為什麼會漲跌？（白話重點）</div>
          <ul class="analysis-list">
            ${(r.reasons || []).map((x) => `<li>${escapeHtml(x)}</li>`).join("")}
          </ul>
        </div>

        <div class="analysis-card">
          <div class="muted small" style="font-weight:700">接下來可能怎麼走？（${escapeHtml(plainBias)}）</div>
          <div class="prob-bar">
            <div class="prob-bull" style="width:${r.bull_prob}%"></div>
            <div class="prob-neu" style="width:${r.neutral_prob}%"></div>
            <div class="prob-bear" style="width:${r.bear_prob}%"></div>
          </div>
          <div class="prob-legend">
            <span>往上漲 ${r.bull_prob}%</span>
            <span>原地晃 ${r.neutral_prob}%</span>
            <span>往下跌 ${r.bear_prob}%</span>
          </div>
          <p class="small" style="line-height:1.6;margin:8px 0 0">${escapeHtml(r.short_term_trend)}</p>
          <div class="metrics-grid">
            <div class="metric-box"><div class="metric-label">大家想買嗎</div><div class="metric-val">${heatLabel}</div></div>
            <div class="metric-box"><div class="metric-label">現在方向</div><div class="metric-val">${pushLabel}</div></div>
            <div class="metric-box"><div class="metric-label">交易熱鬧度</div><div class="metric-val">${crowdLabel}</div></div>
          </div>
          <div class="muted small" style="font-weight:700;margin-top:10px">先記住這 3 個價位</div>
          <ul class="analysis-list" style="margin-top:6px">
            ${(r.watch_levels || []).map((x) => `<li>${escapeHtml(x)}</li>`).join("")}
          </ul>
          ${learningHtml}
        </div>

        <div class="analysis-card">
          <div class="muted small" style="font-weight:700">新手提醒事項</div>
          <ul class="analysis-list">
            ${(r.risks || []).map((x) => `<li>${escapeHtml(x)}</li>`).join("")}
          </ul>
          <div class="disclaimer">${escapeHtml(r.disclaimer)}</div>
        </div>

        ${newsHtml ? `<div class="subhead" style="margin-top:8px">相關即時新聞</div><div class="news-list">${newsHtml}</div>` : ""}
      `;
    } catch {
      area.innerHTML = `<div class="skeleton-card">分析暫時失敗，請稍後點擊「重新分析」。</div>`;
    }
  }

  async function openDetail(symbol) {
    state.selectedSymbol = symbol.toUpperCase();
    recordSymbolClick(state.selectedSymbol, 1);
    state.selectedInterval = "1h";
    document.querySelectorAll("#interval-tabs .chip").forEach((c) => {
      c.classList.toggle("active", c.dataset.interval === "1h");
    });
    const q = state.quotes[state.selectedSymbol];
    $("alert-price").value = "";
    $("alert-price").placeholder = q ? `例如 ${q.price}` : "輸入目標價設定提醒";
    $("detail-backdrop").classList.remove("hidden");
    updateDetailHeaderIfOpen();
    renderAlertsForSelected();
    await loadCandles(state.selectedSymbol, state.selectedInterval);
    loadAnalysis(state.selectedSymbol, state.selectedInterval, false);
  }

  function closeDetail() {
    state.selectedSymbol = null;
    state.lastCandle = null;
    state.lastCandles = [];
    state.lastForecast = [];
    state.lastTech = null;
    clearForecastSeries();
    clearPriceLines();
    renderLevelsStrip();
    $("detail-backdrop").classList.add("hidden");
  }

  // Settings
  function renderFeedStatus() {
    const el = $("feed-status-list");
    if (!el) return;
    const labels = {
      crypto: "加密貨幣 (Crypto)",
      us: "美股 (US)",
      tw: "台股 (TW)",
      fx: "即時匯率 (FX)",
      news: "新聞串流 (News)",
    };
    el.innerHTML = Object.entries(labels)
      .map(([k, label]) => `<div class="status-row"><span>${label}</span><span class="muted">${escapeHtml(state.feedStatus[k] || "initializing")}</span></div>`)
      .join("");
  }

  async function loadSettings() {
    updateNotifyButton();
    try {
      const res = await fetch("/api/settings");
      const s = await res.json();
      if (s.feed_status) {
        state.feedStatus = s.feed_status;
        renderFeedStatus();
      }
      const setBadge = (id, ok, masked) => {
        const b = $(id);
        b.className = "badge" + (ok ? " ok" : "");
        b.textContent = ok ? `已設定 (${masked})` : "未設定（免 Key）";
      };
      setBadge("status-gemini", s.gemini_configured, s.gemini_masked);
      setBadge("status-finnhub", s.finnhub_configured, s.finnhub_masked);
      setBadge("status-fugle", s.fugle_configured, s.fugle_masked);

      const lanBox = $("lan-urls");
      const urls =
        location.protocol === "https:"
          ? [location.origin]
          : s.lan_urls && s.lan_urls.length
          ? s.lan_urls
          : [location.origin];
      lanBox.innerHTML = urls
        .map(
          (u) => `<div class="lan-row"><span>${escapeHtml(u)}</span><button class="copy-btn" data-url="${escapeHtml(u)}">複製</button></div>`
        )
        .join("");
      lanBox.querySelectorAll(".copy-btn").forEach((btn) => {
        btn.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(btn.dataset.url);
            showToast(`已複製 ${btn.dataset.url}`);
          } catch {
            showToast("複製失敗，請長按手動複製");
          }
        });
      });
    } catch {
      $("lan-urls").textContent = location.origin;
    }
  }

  async function saveKeys() {
    const body = {};
    const g = $("key-gemini").value.trim();
    const f = $("key-finnhub").value.trim();
    const fg = $("key-fugle").value.trim();
    if (g !== "") body.gemini_api_key = g;
    if (f !== "") body.finnhub_api_key = f;
    if (fg !== "") body.fugle_api_key = fg;
    const msg = $("settings-msg");
    if (!Object.keys(body).length) {
      msg.className = "feedback-msg";
      msg.textContent = "請先輸入要新增或更新的 API Key。";
      return;
    }
    try {
      const res = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error("save failed");
      $("key-gemini").value = "";
      $("key-finnhub").value = "";
      $("key-fugle").value = "";
      msg.className = "feedback-msg";
      msg.textContent = "已儲存並即時套用！";
      showToast("API Key 已即時套用");
      await loadSettings();
    } catch {
      msg.className = "feedback-msg error";
      msg.textContent = "儲存失敗，請稍後再試。";
    }
  }

  async function clearAllKeys() {
    if (!confirm("確定要清除全部已儲存的 API Key，切回免 Key 模式？")) return;
    try {
      const res = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ finnhub_api_key: "", gemini_api_key: "", fugle_api_key: "" }),
      });
      if (!res.ok) throw new Error("clear failed");
      $("settings-msg").className = "feedback-msg";
      $("settings-msg").textContent = "已清除全部 Key，目前為免 Key 模式。";
      showToast("已切回免 Key 模式");
      await loadSettings();
    } catch {
      $("settings-msg").className = "feedback-msg error";
      $("settings-msg").textContent = "清除失敗，請稍後再試。";
    }
  }

  // Event bindings
  function initEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.tab;
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${target}`));
        if (target === "news" && (!state.newsLoaded || state.clicksDirty)) loadNews(false);
        if (target === "settings") loadSettings();
      });
    });

    function syncCurrencySwitch() {
      document.querySelectorAll("#currency-switch .cur-opt").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.cur === state.displayCurrency);
      });
    }
    syncCurrencySwitch();
    document.querySelectorAll("#currency-switch .cur-opt").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextCur = btn.dataset.cur === "USD" ? "USD" : "TWD";
        if (state.displayCurrency === nextCur) return;
        state.displayCurrency = nextCur;
        localStorage.setItem("mp_currency", nextCur);
        syncCurrencySwitch();
        renderQuotes();
        updateDetailHeaderIfOpen();
      });
    });

    // Search, sort, refresh + live full-market ETF/stock search
    let remoteSearchTimer = null;
    let modalSearchTimer = null;

    async function addWatchlistSymbol(item) {
      try {
        const res = await fetch("/api/watchlist", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            market: item.market,
            symbol: item.symbol,
            name: item.name || null,
            is_etf: Boolean(item.is_etf),
          }),
        });
        if (!res.ok) {
          const d = await res.json();
          throw new Error(d.detail || "新增失敗");
        }
        showToast(`已新增 ${item.symbol} (${item.name || item.symbol})！`);
        return true;
      } catch (err) {
        showToast(err.message || "新增失敗");
        return false;
      }
    }

    function renderRemoteResults(container, items, headingText = "") {
      if (!container) return;
      if (!items || !items.length) {
        container.classList.add("hidden");
        container.innerHTML = "";
        return;
      }
      const listHtml = items
        .map(
          (it, idx) => `<div class="remote-result-card">
            <div class="rr-info">
              <div class="rr-title">
                <span>${escapeHtml(it.symbol)}</span>
                <span class="market-tag ${it.market}">${marketLabel(it.market)}</span>
                ${it.is_etf ? `<span class="etf-tag">ETF</span>` : ""}
              </div>
              <div class="rr-sub">${escapeHtml(it.name)} · ${escapeHtml(it.exchange || "")}</div>
            </div>
            <button class="rr-add-btn ${it.in_watchlist ? "added" : ""}" data-ridx="${idx}" ${it.in_watchlist ? "disabled" : ""}>${it.in_watchlist ? "已追蹤" : "＋ 加入"}</button>
          </div>`
        )
        .join("");
      container.innerHTML = headingText
        ? `<div class="remote-search-head">${escapeHtml(headingText)}</div><div class="remote-search-list">${listHtml}</div>`
        : listHtml;
      container.classList.remove("hidden");
      container.querySelectorAll(".rr-add-btn:not(.added)").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const it = items[Number(btn.dataset.ridx)];
          if (!it) return;
          btn.textContent = "加入中…";
          btn.disabled = true;
          const ok = await addWatchlistSymbol(it);
          if (ok) {
            btn.textContent = "已追蹤";
            btn.classList.add("added");
          } else {
            btn.textContent = "＋ 加入";
            btn.disabled = false;
          }
        });
      });
    }

    async function runRemoteSearch(query, container, headingText) {
      const q = (query || "").trim();
      if (q.length < 2) {
        container.classList.add("hidden");
        container.innerHTML = "";
        return;
      }
      try {
        const res = await fetch(`/api/search?q=${encodeURIComponent(q)}&limit=12`);
        if (!res.ok) return;
        const data = await res.json();
        renderRemoteResults(container, data.items || [], headingText);
      } catch {
        // ignore transient search errors
      }
    }

    $("search-input").addEventListener("input", (e) => {
      state.searchQuery = e.target.value;
      renderQuotes();
      clearTimeout(remoteSearchTimer);
      const area = $("remote-search-area");
      if (state.searchQuery.trim().length < 2) {
        area.classList.add("hidden");
        area.innerHTML = "";
        return;
      }
      remoteSearchTimer = setTimeout(() => {
        runRemoteSearch(state.searchQuery, area, "🌐 全市場搜尋結果（點擊即可加入追蹤）");
      }, 320);
    });
    $("sort-select").addEventListener("change", (e) => {
      state.sortBy = e.target.value;
      renderQuotes();
    });
    $("force-refresh-btn").addEventListener("click", async () => {
      const btn = $("force-refresh-btn");
      btn.classList.add("spinning");
      try {
        await fetch("/api/refresh", { method: "POST" });
        showToast("已觸發即時刷新行情與新聞");
      } catch {
        showToast("刷新請求失敗");
      } finally {
        setTimeout(() => btn.classList.remove("spinning"), 700);
      }
    });

    document.querySelectorAll("#market-filters .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.marketFilter = chip.dataset.market;
        document.querySelectorAll("#market-filters .chip").forEach((c) => c.classList.toggle("active", c === chip));
        renderQuotes();
      });
    });

    document.querySelectorAll("#news-filters .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.newsFilter = chip.dataset.market;
        document.querySelectorAll("#news-filters .chip").forEach((c) => c.classList.toggle("active", c === chip));
        loadNews(false);
      });
    });
    $("refresh-news-btn").addEventListener("click", () => loadNews(true));

    // Converter
    $("conv-amount").addEventListener("input", updateConverter);
    $("conv-from").addEventListener("change", updateConverter);
    $("conv-to").addEventListener("change", updateConverter);
    $("conv-swap-btn").addEventListener("click", () => {
      const tmp = $("conv-from").value;
      $("conv-from").value = $("conv-to").value;
      $("conv-to").value = tmp;
      updateConverter();
    });
    document.querySelectorAll(".quick-amounts .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        $("conv-amount").value = chip.dataset.amt;
        updateConverter();
      });
    });

    // Settings
    $("color-scheme-btn").addEventListener("click", () => {
      state.colorScheme = state.colorScheme === "tw" ? "us" : "tw";
      localStorage.setItem("mp_scheme", state.colorScheme);
      applyColorScheme();
      renderQuotes();
      updateDetailHeaderIfOpen();
    });
    $("notify-perm-btn").addEventListener("click", async () => {
      if (!("Notification" in window)) return;
      await Notification.requestPermission();
      updateNotifyButton();
      if (Notification.permission === "granted") {
        showToast("已啟用到價通知！");
      }
    });
    $("save-keys-btn").addEventListener("click", saveKeys);
    $("clear-keys-btn").addEventListener("click", clearAllKeys);

    // Detail sheet
    $("detail-close-btn").addEventListener("click", closeDetail);
    $("detail-backdrop").addEventListener("click", (e) => {
      if (e.target === $("detail-backdrop")) closeDetail();
    });
    document.querySelectorAll("#interval-tabs .chip").forEach((chip) => {
      chip.addEventListener("click", async () => {
        state.selectedInterval = chip.dataset.interval;
        document.querySelectorAll("#interval-tabs .chip").forEach((c) => c.classList.toggle("active", c === chip));
        if (state.selectedSymbol) {
          await loadCandles(state.selectedSymbol, state.selectedInterval);
          loadAnalysis(state.selectedSymbol, state.selectedInterval, false);
        }
      });
    });
    $("refresh-analysis-btn").addEventListener("click", () => {
      if (state.selectedSymbol) loadAnalysis(state.selectedSymbol, state.selectedInterval, true);
    });
    $("toggle-forecast-btn").addEventListener("click", () => {
      state.forecastVisible = !state.forecastVisible;
      const btn = $("toggle-forecast-btn");
      btn.classList.toggle("active", state.forecastVisible);
      applyForecastOverlay(state.lastForecast);
    });
    $("toggle-levels-btn").addEventListener("click", () => {
      state.levelsVisible = !state.levelsVisible;
      const btn = $("toggle-levels-btn");
      btn.classList.toggle("active", state.levelsVisible);
      applyTechnicalOverlays(state.lastTech);
    });
    $("detail-delete-btn").addEventListener("click", async () => {
      if (!state.selectedSymbol) return;
      const sym = state.selectedSymbol;
      if (!confirm(`確定要從自選清單移除 ${sym}？`)) return;
      await fetch(`/api/watchlist/${encodeURIComponent(sym)}`, { method: "DELETE" });
      state.pins = state.pins.filter((p) => p.toUpperCase() !== sym);
      savePins();
      closeDetail();
    });
    $("add-alert-btn").addEventListener("click", () => {
      if (!state.selectedSymbol) return;
      const price = parseFloat($("alert-price").value);
      const cond = $("alert-cond").value;
      if (!price || price <= 0 || Number.isNaN(price)) {
        showToast("請輸入有效的目標價格");
        return;
      }
      state.alerts.push({
        id: `${Date.now()}-${Math.random().toString(16).slice(2, 6)}`,
        symbol: state.selectedSymbol,
        cond,
        price,
        triggered: false,
      });
      saveAlerts();
      $("alert-price").value = "";
      renderAlertsForSelected();
      showToast(`已設定 ${state.selectedSymbol} ${cond === "above" ? "高於" : "低於"} ${price} 提醒`);
    });

    // Add watchlist modal
    $("add-symbol-btn").addEventListener("click", () => {
      $("add-error-msg").textContent = "";
      $("new-symbol").value = "";
      $("new-name").value = "";
      $("modal-search-results").classList.add("hidden");
      $("modal-search-results").innerHTML = "";
      $("add-modal-backdrop").classList.remove("hidden");
    });
    $("new-symbol").addEventListener("input", (e) => {
      clearTimeout(modalSearchTimer);
      const box = $("modal-search-results");
      if (e.target.value.trim().length < 2) {
        box.classList.add("hidden");
        box.innerHTML = "";
        return;
      }
      modalSearchTimer = setTimeout(() => {
        runRemoteSearch(e.target.value, box, "");
      }, 300);
    });
    $("add-modal-close").addEventListener("click", () => $("add-modal-backdrop").classList.add("hidden"));
    $("add-modal-backdrop").addEventListener("click", (e) => {
      if (e.target === $("add-modal-backdrop")) $("add-modal-backdrop").classList.add("hidden");
    });
    $("confirm-add-btn").addEventListener("click", async () => {
      const market = $("new-market").value;
      const symbol = $("new-symbol").value.trim();
      const name = $("new-name").value.trim() || null;
      const errEl = $("add-error-msg");
      if (!symbol) {
        errEl.textContent = "請輸入股票或幣種代碼。";
        return;
      }
      try {
        const res = await fetch("/api/watchlist", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ market, symbol, name }),
        });
        if (!res.ok) {
          const d = await res.json();
          throw new Error(d.detail || "新增失敗");
        }
        $("add-modal-backdrop").classList.add("hidden");
        showToast(`已新增 ${symbol.toUpperCase()} 至追蹤清單`);
      } catch (err) {
        errEl.textContent = err.message || "新增失敗";
      }
    });
  }

  let deferredInstallPrompt = null;
  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    deferredInstallPrompt = e;
    const btn = $("pwa-install-btn");
    if (btn) btn.textContent = "立即安裝成桌面 App";
  });
  window.addEventListener("appinstalled", () => {
    deferredInstallPrompt = null;
    const btn = $("pwa-install-btn");
    if (btn) btn.textContent = "已安裝成 App";
    showToast("已成功將脈動行情安裝至主畫面");
  });

  function setupPwaInstallButton() {
    const btn = $("pwa-install-btn");
    if (!btn) return;
    const isStandalone =
      window.matchMedia("(display-mode: standalone)").matches ||
      window.navigator.standalone === true ||
      navigator.userAgent.includes("MarketPulseAndroid");
    if (isStandalone) {
      btn.textContent = "目前已是 App 模式";
    }
    btn.addEventListener("click", async () => {
      if (isStandalone) {
        showToast("目前已經在 App 全螢幕模式下執行");
        return;
      }
      if (deferredInstallPrompt) {
        deferredInstallPrompt.prompt();
        const choice = await deferredInstallPrompt.userChoice.catch(() => ({ outcome: "dismissed" }));
        if (choice && choice.outcome === "accepted") {
          showToast("正在安裝脈動行情 App…");
        }
        deferredInstallPrompt = null;
        return;
      }
      const ua = navigator.userAgent || "";
      const isIOS = /iPad|iPhone|iPod/.test(ua) && !window.MSStream;
      if (isIOS) {
        showToast("請點選 Safari 下方「分享」按鈕 →「加入主畫面」");
      } else {
        showToast("請點選瀏覽器右上「⋮」→「安裝應用程式」或「加到主畫面」");
      }
    });
  }

  let updateBannerMode = "none";
  let lastNotifiedVersion = "";

  async function applyAppUpdate(targetVersion) {
    try {
      if ("caches" in window) {
        const keys = await caches.keys();
        await Promise.all(keys.map((k) => caches.delete(k)));
      }
      if ("serviceWorker" in navigator) {
        const reg = await navigator.serviceWorker.getRegistration();
        if (reg) await reg.update().catch(() => {});
      }
    } catch {
      // Ignore cache clear failures and still reload
    }
    if (targetVersion) {
      localStorage.setItem("mp_seen_version", targetVersion);
    }
    location.reload();
  }

  function showUpdateBanner(title, notes, btnLabel, mode, serverVersion) {
    const banner = $("update-banner");
    const tEl = $("update-banner-title");
    const nEl = $("update-banner-notes");
    const applyBtn = $("update-apply-btn");
    const closeBtn = $("update-close-btn");
    if (!banner || !tEl || !nEl || !applyBtn || !closeBtn) return;

    updateBannerMode = mode;
    tEl.textContent = title;
    nEl.textContent = notes || "";
    applyBtn.textContent = btnLabel;
    banner.dataset.version = serverVersion || CLIENT_VERSION;
    banner.classList.remove("hidden");

    applyBtn.onclick = () => {
      if (updateBannerMode === "reload") {
        applyAppUpdate(serverVersion);
      } else {
        localStorage.setItem("mp_seen_version", serverVersion || CLIENT_VERSION);
        banner.classList.add("hidden");
      }
    };
    closeBtn.onclick = () => {
      if (updateBannerMode === "seen") {
        localStorage.setItem("mp_seen_version", serverVersion || CLIENT_VERSION);
      }
      banner.classList.add("hidden");
    };
  }

  async function checkAppVersion(serverInfo = null) {
    try {
      let info = serverInfo;
      if (!info || !info.version) {
        const res = await fetch("/api/version", { cache: "no-store" });
        if (!res.ok) return;
        info = await res.json();
      }
      const serverVersion = String(info.version || "").trim();
      const notes = String(info.notes || "").trim();
      if (!serverVersion) return;

      if (serverVersion !== CLIENT_VERSION) {
        showUpdateBanner(
          `✨ 發現新版本 v${serverVersion}`,
          notes || "點擊立即更新以取得最新功能與修正",
          "立即更新",
          "reload",
          serverVersion
        );
        if (lastNotifiedVersion !== serverVersion) {
          lastNotifiedVersion = serverVersion;
          showToast(`發現新版本 v${serverVersion}，點上方按鈕立即更新`);
          if ("Notification" in window && Notification.permission === "granted") {
            new Notification(`脈動行情新版本 v${serverVersion}`, { body: notes || "打開 App 即可自動更新！" });
          }
        }
      } else if (localStorage.getItem("mp_seen_version") !== serverVersion) {
        showUpdateBanner(
          `✨ 已自動更新至 v${serverVersion}`,
          notes || "已套用最新介面與功能",
          "知道了",
          "seen",
          serverVersion
        );
        if (lastNotifiedVersion !== serverVersion) {
          lastNotifiedVersion = serverVersion;
          showToast(`已更新至 v${serverVersion}`);
        }
      }
    } catch {
      // Ignore transient network errors during version check
    }
  }

  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    });
  }

  applyColorScheme();
  initEvents();
  setupPwaInstallButton();
  hydrateCachedSnapshot();
  connectWS();
  fetchInitialSnapshotFallback();
  loadSettings();
  checkAppVersion();
  setInterval(() => checkAppVersion(), 5 * 60 * 1000);
})();
