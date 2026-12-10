import html
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime
from threading import RLock, Thread

import ccxt
import numpy as np
import pandas as pd
import requests
import ta
from flask import Flask, jsonify

# Render / Docker log pipelines buffer stdout by default; force line buffering.
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

# --- CONFIGURATION ---
STATE_FILE = os.environ.get("STATE_FILE", "bot_state.json")
EXCHANGE_FAIL_COOLDOWN_SEC = 600  # Skip geo-blocked/failing exchanges for 10 min
BOT_START_TIME = time.time()

# Order matters: futures/spot lookups scan top-to-bottom and stop on first match.
EXCHANGE_IDS = [
    "okx",
    "gate",
    "binance",
    "bybit",
    "kucoin",
    "mexc",
    "bitget",
    "htx",
    "bingx",
]

# --- THREAD-SAFE GLOBAL STATE ---
STATE_LOCK = RLock()
TRACKED_COINS_ROUTER = {}   # symbol -> {'exchange': 'OKX', 'type': 'FUTURES'}
PERSISTENCE_TRACKER = {}    # symbol -> {'count': int, 'last_candle_ts': int}
LATEST_METRICS_CACHE = {}   # clean_coin -> metrics dict

BOT_SETTINGS = {
    "paused": False,
    "auto_report": True,
    "report_interval": 300,     # seconds (default 5 min instead of spamming every 60s)
    "score_threshold": 75,      # 50..95
    "spot_alerts": True,        # fire TRIGGER alerts for SPOT routes too
}

app = Flask(__name__)


@app.route("/")
def home():
    with STATE_LOCK:
        active_coins = list(TRACKED_COINS_ROUTER.keys())
        paused = BOT_SETTINGS["paused"]
    return jsonify({
        "service": "Institutional Scalper V19 Smart Routing",
        "status": "paused" if paused else "active",
        "tracked_count": len(active_coins),
        "tracked_symbols": active_coins,
        "uptime_sec": int(time.time() - BOT_START_TIME),
    }), 200


def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


# --- PERSISTENCE HELPERS ---
def save_state():
    """Persist watchlist and settings to local JSON (best-effort)."""
    try:
        with STATE_LOCK:
            payload = {
                "tracked_coins": TRACKED_COINS_ROUTER,
                "settings": BOT_SETTINGS,
            }
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except Exception as e:
        print(f"[STATE SAVE WARNING] {e}")


def load_state():
    """Restore watchlist and settings on startup if state file exists."""
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        with STATE_LOCK:
            saved_coins = payload.get("tracked_coins", {})
            if isinstance(saved_coins, dict):
                TRACKED_COINS_ROUTER.update(saved_coins)
                for sym in saved_coins:
                    PERSISTENCE_TRACKER[sym] = {"count": 0, "last_candle_ts": None}
            saved_settings = payload.get("settings", {})
            if isinstance(saved_settings, dict):
                for k in BOT_SETTINGS:
                    if k in saved_settings:
                        BOT_SETTINGS[k] = saved_settings[k]
        print(f"[STATE] Loaded {len(TRACKED_COINS_ROUTER)} tracked coin(s) from {STATE_FILE}")
    except Exception as e:
        print(f"[STATE LOAD WARNING] {e}")


# --- ENV & FORMATTING HELPERS ---
def get_clean_env_var(key):
    val = os.environ.get(key, None)
    if not val:
        return None
    clean_val = str(val).strip()
    for char in ["[", "]", "(", ")", "'", '"']:
        clean_val = clean_val.replace(char, "")
    return clean_val.strip() or None


def sanitize_telegram_token(token):
    """Strip only a leading URL or 'bot' prefix — never strip 'bot' inside the token."""
    if not token:
        return None
    cleaned = str(token).strip()
    cleaned = re.sub(r"^https?://api\.telegram\.org/", "", cleaned, flags=re.IGNORECASE)
    if cleaned.lower().startswith("bot"):
        cleaned = cleaned[3:]
    return cleaned.strip()


def normalize_coin_input(raw_text):
    """Turn 'btc', 'BTC/USDT', 'BTC/USDT:USDT', or 'BTCUSDT' into 'BTC'."""
    coin = raw_text.strip().upper()
    coin = coin.split(":")[0]
    if "/" in coin:
        coin = coin.split("/")[0]
    if coin.endswith("USDT") and len(coin) > 4:
        coin = coin[:-4]
    coin = re.sub(r"[^A-Z0-9]", "", coin)
    return coin


def safe_int(value, default=0):
    try:
        if value is None or (isinstance(value, float) and np.isnan(value)):
            return default
        return int(round(float(value)))
    except Exception:
        return default


def format_price(price):
    try:
        p = float(price)
        if p >= 1000:
            return f"{p:,.2f}"
        if p >= 1:
            return f"{p:.4f}"
        return f"{p:.6f}"
    except Exception:
        return str(price)


def format_uptime(seconds):
    s = int(seconds)
    hrs, rem = divmod(s, 3600)
    mins, secs = divmod(rem, 60)
    if hrs:
        return f"{hrs}h {mins}m"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


# --- TELEGRAM API HELPERS (HTML MODE + INLINE KEYBOARDS) ---
def telegram_api_request(token, method, payload=None, timeout=15):
    clean_token = sanitize_telegram_token(token)
    if not clean_token:
        return None
    url = f"https://api.telegram.org/bot{clean_token}/{method}"
    try:
        resp = requests.post(url, json=payload or {}, timeout=timeout)
        data = resp.json()
        if not resp.ok or not data.get("ok"):
            print(f"[TELEGRAM API ERROR] {method} HTTP {resp.status_code}: {data.get('description')}")
        return data
    except Exception as e:
        print(f"[TELEGRAM TRANSPORT ERROR] {method}: {e}")
        return None


def send_telegram_message(token, chat_id, text, reply_markup=None):
    if not token or not chat_id:
        return None
    payload = {
        "chat_id": str(chat_id).strip(),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return telegram_api_request(token, "sendMessage", payload)


def edit_telegram_message(token, chat_id, message_id, text, reply_markup=None):
    if not token or not chat_id or not message_id:
        return None
    payload = {
        "chat_id": str(chat_id).strip(),
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return telegram_api_request(token, "editMessageText", payload)


def answer_callback_query(token, callback_id, text=None):
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text[:180]
    telegram_api_request(token, "answerCallbackQuery", payload)


def register_bot_commands(token):
    commands = [
        {"command": "menu", "description": "Open interactive control panel"},
        {"command": "add", "description": "Add coin(s): /add BTC ETH"},
        {"command": "remove", "description": "Remove coin(s): /remove BTC"},
        {"command": "list", "description": "View active watchlist"},
        {"command": "report", "description": "Instant live metrics report"},
        {"command": "status", "description": "Bot health & settings"},
        {"command": "pause", "description": "Pause scanning loop"},
        {"command": "resume", "description": "Resume scanning loop"},
        {"command": "interval", "description": "Auto-report seconds: /interval 300"},
        {"command": "threshold", "description": "Trigger score (50-95): /threshold 75"},
        {"command": "clear", "description": "Clear entire watchlist"},
        {"command": "help", "description": "Show all commands"},
    ]
    telegram_api_request(token, "setMyCommands", {"commands": commands})


def build_control_panel_markup():
    with STATE_LOCK:
        paused = BOT_SETTINGS["paused"]
        auto_rep = BOT_SETTINGS["auto_report"]
        spot_on = BOT_SETTINGS["spot_alerts"]
        interval = BOT_SETTINGS["report_interval"]
        thresh = BOT_SETTINGS["score_threshold"]

    pause_btn = (
        {"text": "▶️ Resume Scan", "callback_data": "toggle_pause"}
        if paused
        else {"text": "⏸️ Pause Scan", "callback_data": "toggle_pause"}
    )
    auto_btn = {
        "text": f"🔔 Auto-Report: {'ON' if auto_rep else 'OFF'} ({interval}s)",
        "callback_data": "toggle_auto_report",
    }
    spot_btn = {
        "text": f"🪙 Spot Alerts: {'ON' if spot_on else 'OFF'}",
        "callback_data": "toggle_spot_alerts",
    }
    return {
        "inline_keyboard": [
            [
                {"text": "📊 Live Report", "callback_data": "action_report"},
                {"text": "📋 Watchlist", "callback_data": "action_list"},
            ],
            [
                pause_btn,
                {"text": "⚙️ Status", "callback_data": "action_status"},
            ],
            [auto_btn, spot_btn],
            [
                {"text": f"🎯 Threshold -5 ({thresh})", "callback_data": "thresh_down"},
                {"text": f"🎯 Threshold +5 ({thresh})", "callback_data": "thresh_up"},
            ],
            [
                {"text": "🗑️ Clear Watchlist", "callback_data": "confirm_clear"},
            ],
        ]
    }


def build_control_panel_text():
    with STATE_LOCK:
        paused = BOT_SETTINGS["paused"]
        count = len(TRACKED_COINS_ROUTER)
        interval = BOT_SETTINGS["report_interval"]
        thresh = BOT_SETTINGS["score_threshold"]
        auto_rep = BOT_SETTINGS["auto_report"]
        spot_on = BOT_SETTINGS["spot_alerts"]

    state_badge = "⏸️ PAUSED" if paused else "🟢 ACTIVE"
    return (
        f"🎛️ <b>Hybrid Scalper V19 Control Panel</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Engine:</b> {state_badge}\n"
        f"<b>Tracked Coins:</b> <code>{count}</code>\n"
        f"<b>Trigger Threshold:</b> <code>{thresh}/100</code>\n"
        f"<b>Auto-Report:</b> <code>{'ON (' + str(interval) + 's)' if auto_rep else 'OFF'}</code>\n"
        f"<b>Spot Alerts:</b> <code>{'ON' if spot_on else 'OFF'}</code>\n\n"
        f"<i>Quick add:</i> <code>/add BTC ETH SOL</code>"
    )


def build_help_text():
    return (
        "📖 <b>Available Commands</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• <code>/menu</code> — Interactive buttons panel\n"
        "• <code>/add BTC</code> (or <code>/add BTC ETH</code>) — Add coin(s)\n"
        "• <code>/remove BTC</code> — Remove coin(s)\n"
        "• <code>/list</code> — Active watchlist + quick remove\n"
        "• <code>/report</code> — Instant exhaustion report\n"
        "• <code>/status</code> — Uptime, exchanges & settings\n"
        "• <code>/pause</code> / <code>/resume</code> — Pause or resume scanner\n"
        "• <code>/interval 300</code> — Set auto-report seconds (<code>0</code> = off)\n"
        "• <code>/threshold 75</code> — Set trigger score (50–95)\n"
        "• <code>/clear</code> — Clear all tracked coins"
    )


# --- SHARED HYBRID ROUTER ENGINE CORE ---
class HybridExhaustionEngineV19:
    def __init__(self):
        self.exchanges = {}
        self.failed_exchanges = {}  # ex_name -> last_fail_timestamp
        self.lock = RLock()
        for ex_id in EXCHANGE_IDS:
            try:
                exchange_class = getattr(ccxt, ex_id)
                self.exchanges[ex_id.upper()] = exchange_class({
                    "enableRateLimit": True,
                    "timeout": 12000,
                    "headers": {"User-Agent": "Mozilla/5.0"},
                })
            except Exception as e:
                print(f"[EXCHANGE INIT SKIPPED] {ex_id}: {e}")
        self.timeframes = ["1m", "5m", "15m"]

    def _is_in_cooldown(self, ex_name):
        ts = self.failed_exchanges.get(ex_name)
        if not ts:
            return False
        if time.time() - ts < EXCHANGE_FAIL_COOLDOWN_SEC:
            return True
        self.failed_exchanges.pop(ex_name, None)
        return False

    def safe_api_call(self, ex_name, func, *args, **kwargs):
        for attempt in range(2):
            try:
                return func(*args, **kwargs)
            except ccxt.RateLimitExceeded:
                time.sleep(3)
            except (ccxt.NetworkError, ccxt.RequestTimeout):
                time.sleep(1.5)
            except ccxt.ExchangeError as e:
                err_str = str(e)
                if any(code in err_str for code in ("451", "403", "restricted", "geo", "unavailable")):
                    self.failed_exchanges[ex_name] = time.time()
                print(f"[API EXCEPTION] {ex_name}: {e}")
                return None
            except Exception as e:
                print(f"[API EXCEPTION] {ex_name}: {e}")
                return None
        self.failed_exchanges[ex_name] = time.time()
        return None

    def ensure_markets_loaded(self, ex_name):
        if self._is_in_cooldown(ex_name):
            return {}
        ex = self.exchanges.get(ex_name)
        if ex is None:
            return {}
        with self.lock:
            if ex.markets:
                return ex.markets
            markets = self.safe_api_call(ex_name, ex.load_markets)
            return markets or {}

    def resolve_coin_route(self, raw_coin):
        """Lazy-load exchanges in priority order; stop immediately once Futures is found."""
        swap_symbol = f"{raw_coin}/USDT:USDT"
        spot_symbol = f"{raw_coin}/USDT"
        spot_fallback = None

        for ex_id in EXCHANGE_IDS:
            ex_name = ex_id.upper()
            markets = self.ensure_markets_loaded(ex_name)
            if not markets:
                continue
            if swap_symbol in markets:
                return ex_name, "FUTURES", swap_symbol
            if spot_fallback is None and spot_symbol in markets:
                spot_fallback = (ex_name, "SPOT", spot_symbol)

        if spot_fallback:
            return spot_fallback
        return None, None, None

    def get_confirmed_pivots(self, df, left_bars=4, right_bars=4):
        highs = df["high"].values
        lows = df["low"].values
        size = len(df)
        pivot_highs, pivot_lows = [], []
        for i in range(left_bars, size - right_bars):
            if all(highs[i] > highs[i - l] for l in range(1, left_bars + 1)) and \
               all(highs[i] >= highs[i + r] for r in range(1, right_bars + 1)):
                pivot_highs.append((i, highs[i]))
            if all(lows[i] < lows[i - l] for l in range(1, left_bars + 1)) and \
               all(lows[i] <= lows[i + r] for r in range(1, right_bars + 1)):
                pivot_lows.append((i, lows[i]))
        return pivot_highs, pivot_lows

    def analyze_divergence_and_mss(self, df):
        p_highs, p_lows = self.get_confirmed_pivots(df)
        closes = df["close"].values
        rsi = df["rsi"].values
        mss = False
        if p_lows:
            last_low = p_lows[-1][1]
            if closes[-1] < last_low and closes[-2] < last_low:
                mss = True
        bearish_div = False
        if len(p_highs) >= 2:
            idx1, peak1 = p_highs[-2]
            idx2, peak2 = p_highs[-1]
            if idx2 < len(rsi) and idx1 < len(rsi):
                if peak2 > peak1 and rsi[idx2] < rsi[idx1]:
                    bearish_div = True
        return mss, bearish_div

    def run_quantitative_indicators(self, df):
        df["ema_20"] = ta.trend.ema_indicator(df["close"], window=20)
        df["ema_50"] = ta.trend.ema_indicator(df["close"], window=50)
        df["adx"] = ta.trend.adx(df["high"], df["low"], df["close"], window=14)
        df["rsi"] = ta.momentum.rsi(df["close"], window=14)
        df["macd_hist"] = ta.trend.MACD(df["close"]).macd_diff()
        df["atr"] = ta.volatility.average_true_range(df["high"], df["low"], df["close"], window=14)
        return df

    def evaluate_hybrid_asset(self, symbol, route_info):
        try:
            ex_name = route_info["exchange"]
            m_type = route_info["type"]
            ex = self.exchanges.get(ex_name)
            if ex is None:
                return None

            markets = self.ensure_markets_loaded(ex_name)
            if not markets or symbol not in markets:
                return None

            # Single fetch_ticker call (works cleanly for both SPOT and SWAP)
            ticker = self.safe_api_call(ex_name, ex.fetch_ticker, symbol)
            if not ticker:
                return None
            live_price = ticker.get("last") or ticker.get("close")
            if live_price is None:
                return None

            tf_data = {}
            for tf in self.timeframes:
                candles = self.safe_api_call(ex_name, ex.fetch_ohlcv, symbol, tf, limit=200)
                if not candles or len(candles) < 60:
                    return None
                df = pd.DataFrame(
                    candles, columns=["timestamp", "open", "high", "low", "close", "volume"]
                )
                df = self.run_quantitative_indicators(df)
                if df[["ema_20", "ema_50", "adx", "rsi", "macd_hist", "atr"]].iloc[-2:].isnull().values.any():
                    return None
                tf_data[tf] = df

            m1_df, m5_df, m15_df = tf_data["1m"], tf_data["5m"], tf_data["15m"]
            i1, i5, i15 = m1_df.index[-1], m5_df.index[-1], m15_df.index[-1]
            p_i1 = m1_df.index[-2]

            m1_mss, m1_div = self.analyze_divergence_and_mss(m1_df)
            m5_mss, _ = self.analyze_divergence_and_mss(m5_df)
            m15_mss, _ = self.analyze_divergence_and_mss(m15_df)

            # Clean 0-100 Exhaustion Score
            score = 0
            if m1_mss:
                score += 10
            if m5_mss:
                score += 20
            if m15_mss:
                score += 30
            if m1_div:
                score += 15

            macd_weakening_1m = m1_df.loc[i1, "macd_hist"] < m1_df.loc[p_i1, "macd_hist"]
            if (m1_df.loc[i1, "rsi"] > 68 or m5_df.loc[i5, "rsi"] > 68) and macd_weakening_1m:
                score += 10

            atr_ma_50 = m1_df["atr"].tail(50).mean()
            atr_ratio = m1_df.loc[i1, "atr"] / atr_ma_50 if atr_ma_50 and atr_ma_50 > 0 else 1.0
            if atr_ratio > 1.5:
                score += 10

            # Real 15m Volume Climax: current/previous bar volume >= 1.8x 20-bar average
            vol_ma_20 = m15_df["volume"].iloc[-21:-1].mean()
            cur_vol_15m = max(m15_df.loc[i15, "volume"], m15_df.loc[m15_df.index[-2], "volume"])
            vol_ratio = (cur_vol_15m / vol_ma_20) if vol_ma_20 and vol_ma_20 > 0 else 1.0
            if vol_ratio >= 1.8:
                score += 15

            score = min(score, 100)

            hyper_bullish_15m = (
                m15_df.loc[i15, "ema_20"] > m15_df.loc[i15, "ema_50"]
                and m15_df.loc[i15, "adx"] > 32
                and m15_df.loc[i15, "rsi"] > 65
            )
            if hyper_bullish_15m and not m5_mss:
                with STATE_LOCK:
                    PERSISTENCE_TRACKER[symbol] = {"count": 0, "last_candle_ts": None}
                return {
                    "status": "BLOCKED",
                    "score": score,
                    "price": live_price,
                    "rsi_15m": m15_df.loc[i15, "rsi"],
                    "rsi_5m": m5_df.loc[i5, "rsi"],
                    "rsi_1m": m1_df.loc[i1, "rsi"],
                    "vol_ratio": round(float(vol_ratio), 2),
                    "route": f"{ex_name} ({m_type})",
                }

            # Candle-based persistence (increments at most once per 1m candle)
            candle_ts = int(m1_df.loc[i1, "timestamp"])
            with STATE_LOCK:
                threshold = BOT_SETTINGS["score_threshold"]
                tracker = PERSISTENCE_TRACKER.setdefault(
                    symbol, {"count": 0, "last_candle_ts": None}
                )
                if score >= threshold:
                    if tracker["last_candle_ts"] != candle_ts:
                        tracker["count"] += 1
                        tracker["last_candle_ts"] = candle_ts
                else:
                    tracker["count"] = 0
                    tracker["last_candle_ts"] = candle_ts

                persist_count = tracker["count"]
                report_status = "NORMAL"
                if score >= threshold and persist_count >= 3:
                    report_status = "TRIGGER"
                    tracker["count"] = 0
                elif score >= 50:
                    report_status = "WATCHING"

            return {
                "status": report_status,
                "score": score,
                "price": live_price,
                "rsi_15m": m15_df.loc[i15, "rsi"],
                "rsi_5m": m5_df.loc[i5, "rsi"],
                "rsi_1m": m1_df.loc[i1, "rsi"],
                "vol_ratio": round(float(vol_ratio), 2),
                "route": f"{ex_name} ({m_type})",
            }

        except Exception as e:
            print(f"[EVALUATE EXCEPTION] {symbol}: {e}")
            traceback.print_exc()
            return None


# Single shared engine instance used by both Telegram controller and scanner loop
ENGINE = HybridExhaustionEngineV19()


# --- REPORT & STATUS BUILDERS ---
def build_premium_report_string():
    with STATE_LOCK:
        router_copy = dict(TRACKED_COINS_ROUTER)
        cache_copy = dict(LATEST_METRICS_CACHE)

    if not router_copy:
        return "📋 <b>Watchlist Khali Hai!</b>\nChat me <code>/add BTC</code> bhejkar scanning shuru karein."
    if not cache_copy:
        return "⏳ <b>Data sync ho raha hai...</b> Please wait 1 cycle."

    timestamp = datetime.now().strftime("%H:%M:%S")
    lines = [
        f"📊 <b>SMART ROUTING WATCHLIST — {timestamp}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    shown = 0
    for coin, data in cache_copy.items():
        swap_sym = f"{coin}/USDT:USDT"
        spot_sym = f"{coin}/USDT"
        if swap_sym not in router_copy and spot_sym not in router_copy:
            continue

        status = data.get("status", "NORMAL")
        if status == "TRIGGER":
            status_banner = "🚨 <b>REVERSAL TRIGGERED</b>"
        elif status == "BLOCKED":
            status_banner = "❌ <b>SHORT BLOCKED (Hyper-Bull)</b>"
        elif status == "WATCHING":
            status_banner = "⚠️ <b>EXHAUSTION WATCH</b>"
        else:
            status_banner = "🟢 <b>TREND INTACT</b>"

        lines.append(
            f"🪙 <b>{html.escape(coin)}</b> | Price: <code>{format_price(data.get('price'))}</code>\n"
            f"🏢 Route: <code>{html.escape(str(data.get('route', 'N/A')))}</code>\n"
            f"🔥 Score: <code>{data.get('score', 0):.0f}/100</code> | {status_banner}\n"
            f"📈 RSI: <code>15M: {safe_int(data.get('rsi_15m'))}</code> • "
            f"<code>5M: {safe_int(data.get('rsi_5m'))}</code> • "
            f"<code>1M: {safe_int(data.get('rsi_1m'))}</code> | "
            f"Vol: <code>{data.get('vol_ratio', 1.0)}x</code>\n"
            f"────────────────────"
        )
        shown += 1

    if shown == 0:
        return "⏳ <b>Data sync ho raha hai...</b> Please wait 1 cycle."
    return "\n".join(lines)


def build_watchlist_view():
    with STATE_LOCK:
        router_copy = dict(TRACKED_COINS_ROUTER)

    if not router_copy:
        return (
            "📋 <b>Active Watchlist:</b> <code>Empty</code>\nUse <code>/add BTC</code> to start.",
            {"inline_keyboard": [[{"text": "🎛️ Control Panel", "callback_data": "action_menu"}]]},
        )

    lines = ["📋 <b>Active Routing Watchlist</b>", "━━━━━━━━━━━━━━━━━━━━"]
    buttons = []
    row = []
    for sym, info in router_copy.items():
        coin = sym.split("/")[0]
        lines.append(f"• <b>{html.escape(coin)}</b> → <code>{html.escape(info['exchange'])} ({html.escape(info['type'])})</code>")
        row.append({"text": f"❌ {coin}", "callback_data": f"rm_{coin}"})
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        {"text": "📊 Live Report", "callback_data": "action_report"},
        {"text": "🎛️ Control Panel", "callback_data": "action_menu"},
    ])
    return "\n".join(lines), {"inline_keyboard": buttons}


def build_status_text():
    with STATE_LOCK:
        paused = BOT_SETTINGS["paused"]
        count = len(TRACKED_COINS_ROUTER)
        interval = BOT_SETTINGS["report_interval"]
        thresh = BOT_SETTINGS["score_threshold"]
        auto_rep = BOT_SETTINGS["auto_report"]
        spot_on = BOT_SETTINGS["spot_alerts"]

    loaded = [name for name, ex in ENGINE.exchanges.items() if ex.markets]
    blocked = [name for name in ENGINE.failed_exchanges]
    return (
        f"⚙️ <b>Bot System Status</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>State:</b> {'⏸️ PAUSED' if paused else '🟢 RUNNING'}\n"
        f"<b>Uptime:</b> <code>{format_uptime(time.time() - BOT_START_TIME)}</code>\n"
        f"<b>Tracked Coins:</b> <code>{count}</code>\n"
        f"<b>Trigger Score:</b> <code>{thresh}/100</code>\n"
        f"<b>Auto-Report:</b> <code>{'ON (' + str(interval) + 's)' if auto_rep else 'OFF'}</code>\n"
        f"<b>Spot Alerts:</b> <code>{'ON' if spot_on else 'OFF'}</code>\n"
        f"<b>Loaded Exchanges:</b> <code>{', '.join(loaded) if loaded else 'Lazy (none yet)'}</code>\n"
        f"<b>Cooldown/Blocked:</b> <code>{', '.join(blocked) if blocked else 'None'}</code>"
    )


# --- COMMAND HANDLERS ---
def handle_add_coins(token, chat_id, raw_args):
    coins = [normalize_coin_input(c) for c in re.split(r"[\s,]+", raw_args) if c.strip()]
    coins = [c for c in coins if c]
    if not coins:
        send_telegram_message(token, chat_id, "⚠️ Usage: <code>/add BTC</code> ya <code>/add BTC ETH SOL</code>")
        return

    for raw_coin in coins:
        swap_sym = f"{raw_coin}/USDT:USDT"
        spot_sym = f"{raw_coin}/USDT"
        with STATE_LOCK:
            if swap_sym in TRACKED_COINS_ROUTER or spot_sym in TRACKED_COINS_ROUTER:
                send_telegram_message(token, chat_id, f"⚠️ <b>{html.escape(raw_coin)}</b> already watchlist me active hai.")
                continue

        send_telegram_message(token, chat_id, f"🔍 Searching route for <b>{html.escape(raw_coin)}</b>...")
        determined_ex, market_type, final_symbol = ENGINE.resolve_coin_route(raw_coin)

        if not determined_ex:
            scanned_list = ", ".join(EXCHANGE_IDS)
            send_telegram_message(
                token,
                chat_id,
                f"❌ <b>{html.escape(raw_coin)}</b> Spot ya Futures kisi bhi exchange par nahi mila!\n"
                f"<i>Scanned: {html.escape(scanned_list)}</i>",
            )
            continue

        route_info = {"exchange": determined_ex, "type": market_type}
        with STATE_LOCK:
            TRACKED_COINS_ROUTER[final_symbol] = route_info
            PERSISTENCE_TRACKER[final_symbol] = {"count": 0, "last_candle_ts": None}
        save_state()

        instant_metrics = ENGINE.evaluate_hybrid_asset(final_symbol, route_info)
        if instant_metrics:
            with STATE_LOCK:
                LATEST_METRICS_CACHE[raw_coin] = instant_metrics
            send_telegram_message(
                token,
                chat_id,
                f"✅ <b>{html.escape(raw_coin)}</b> added via <code>{determined_ex} ({market_type})</code>\n"
                f"💰 Price: <code>{format_price(instant_metrics['price'])}</code> | "
                f"Score: <code>{instant_metrics['score']:.0f}/100</code>",
            )
        else:
            send_telegram_message(
                token,
                chat_id,
                f"✅ <b>{html.escape(raw_coin)}</b> added via <code>{determined_ex} ({market_type})</code> "
                f"(first metrics sync next cycle).",
            )


def handle_remove_coins(token, chat_id, raw_args):
    coins = [normalize_coin_input(c) for c in re.split(r"[\s,]+", raw_args) if c.strip()]
    coins = [c for c in coins if c]
    if not coins:
        send_telegram_message(token, chat_id, "⚠️ Usage: <code>/remove BTC</code>")
        return

    removed, missing = [], []
    with STATE_LOCK:
        for raw_coin in coins:
            swap_sym = f"{raw_coin}/USDT:USDT"
            spot_sym = f"{raw_coin}/USDT"
            target = swap_sym if swap_sym in TRACKED_COINS_ROUTER else (spot_sym if spot_sym in TRACKED_COINS_ROUTER else None)
            if target:
                TRACKED_COINS_ROUTER.pop(target, None)
                PERSISTENCE_TRACKER.pop(target, None)
                LATEST_METRICS_CACHE.pop(raw_coin, None)
                removed.append(raw_coin)
            else:
                missing.append(raw_coin)
    if removed:
        save_state()
        send_telegram_message(token, chat_id, f"🗑️ Removed: <b>{html.escape(', '.join(removed))}</b>")
    if missing:
        send_telegram_message(token, chat_id, f"❌ Watchlist me nahi mila: <b>{html.escape(', '.join(missing))}</b>")


def handle_callback_query(token, chat_id, callback):
    cb_id = callback.get("id")
    data = callback.get("data", "")
    msg = callback.get("message", {})
    msg_id = msg.get("message_id")
    incoming_chat_id = str(msg.get("chat", {}).get("id", ""))

    if incoming_chat_id != str(chat_id).strip():
        answer_callback_query(token, cb_id, "Unauthorized chat.")
        return

    if data == "action_menu":
        answer_callback_query(token, cb_id)
        edit_telegram_message(token, chat_id, msg_id, build_control_panel_text(), build_control_panel_markup())
    elif data == "action_report":
        answer_callback_query(token, cb_id, "Fetching report...")
        send_telegram_message(token, chat_id, build_premium_report_string())
    elif data == "action_list":
        answer_callback_query(token, cb_id)
        txt, markup = build_watchlist_view()
        edit_telegram_message(token, chat_id, msg_id, txt, markup)
    elif data == "action_status":
        answer_callback_query(token, cb_id)
        edit_telegram_message(
            token,
            chat_id,
            msg_id,
            build_status_text(),
            {"inline_keyboard": [[{"text": "⬅️ Back to Panel", "callback_data": "action_menu"}]]},
        )
    elif data == "toggle_pause":
        with STATE_LOCK:
            BOT_SETTINGS["paused"] = not BOT_SETTINGS["paused"]
            state_lbl = "Paused" if BOT_SETTINGS["paused"] else "Resumed"
        save_state()
        answer_callback_query(token, cb_id, f"Scanner {state_lbl}")
        edit_telegram_message(token, chat_id, msg_id, build_control_panel_text(), build_control_panel_markup())
    elif data == "toggle_auto_report":
        with STATE_LOCK:
            BOT_SETTINGS["auto_report"] = not BOT_SETTINGS["auto_report"]
            lbl = "ON" if BOT_SETTINGS["auto_report"] else "OFF"
        save_state()
        answer_callback_query(token, cb_id, f"Auto-Report {lbl}")
        edit_telegram_message(token, chat_id, msg_id, build_control_panel_text(), build_control_panel_markup())
    elif data == "toggle_spot_alerts":
        with STATE_LOCK:
            BOT_SETTINGS["spot_alerts"] = not BOT_SETTINGS["spot_alerts"]
            lbl = "ON" if BOT_SETTINGS["spot_alerts"] else "OFF"
        save_state()
        answer_callback_query(token, cb_id, f"Spot Alerts {lbl}")
        edit_telegram_message(token, chat_id, msg_id, build_control_panel_text(), build_control_panel_markup())
    elif data in ("thresh_up", "thresh_down"):
        with STATE_LOCK:
            delta = 5 if data == "thresh_up" else -5
            BOT_SETTINGS["score_threshold"] = max(50, min(95, BOT_SETTINGS["score_threshold"] + delta))
            new_t = BOT_SETTINGS["score_threshold"]
        save_state()
        answer_callback_query(token, cb_id, f"Threshold set to {new_t}/100")
        edit_telegram_message(token, chat_id, msg_id, build_control_panel_text(), build_control_panel_markup())
    elif data == "confirm_clear":
        answer_callback_query(token, cb_id)
        edit_telegram_message(
            token,
            chat_id,
            msg_id,
            "⚠️ <b>Poori watchlist clear karni hai?</b>",
            {
                "inline_keyboard": [
                    [
                        {"text": "✅ Haan, Clear Karo", "callback_data": "do_clear"},
                        {"text": "❌ Cancel", "callback_data": "action_menu"},
                    ]
                ]
            },
        )
    elif data == "do_clear":
        with STATE_LOCK:
            TRACKED_COINS_ROUTER.clear()
            PERSISTENCE_TRACKER.clear()
            LATEST_METRICS_CACHE.clear()
        save_state()
        answer_callback_query(token, cb_id, "Watchlist cleared")
        edit_telegram_message(token, chat_id, msg_id, build_control_panel_text(), build_control_panel_markup())
    elif data.startswith("rm_"):
        coin = data[3:]
        with STATE_LOCK:
            for sym in (f"{coin}/USDT:USDT", f"{coin}/USDT"):
                TRACKED_COINS_ROUTER.pop(sym, None)
                PERSISTENCE_TRACKER.pop(sym, None)
            LATEST_METRICS_CACHE.pop(coin, None)
        save_state()
        answer_callback_query(token, cb_id, f"Removed {coin}")
        txt, markup = build_watchlist_view()
        edit_telegram_message(token, chat_id, msg_id, txt, markup)
    else:
        answer_callback_query(token, cb_id)


# --- TELEGRAM LISTENER ---
def telegram_control_panel_listener():
    raw_token = get_clean_env_var("TELEGRAM_TOKEN")
    token = sanitize_telegram_token(raw_token)
    chat_id = get_clean_env_var("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("[TELEGRAM LISTENER] TELEGRAM_TOKEN or TELEGRAM_CHAT_ID missing — listener not starting.")
        return

    masked = f"{token[:6]}...{token[-4:]}" if len(token) > 10 else "***"
    print(f"[TELEGRAM LISTENER] Starting. Token={masked} ChatID={chat_id}")

    # Clear any stale webhook so getUpdates never hits 409 Conflict
    wh_info = telegram_api_request(token, "getWebhookInfo")
    if wh_info and wh_info.get("result", {}).get("url"):
        telegram_api_request(token, "deleteWebhook", {"drop_pending_updates": True})
        print("[TELEGRAM LISTENER] Cleared active webhook.")

    register_bot_commands(token)

    offset = 0
    poll_count = 0

    while True:
        url = f"https://api.telegram.org/bot{token}/getUpdates"
        try:
            raw_response = requests.get(
                url, params={"offset": offset, "timeout": 20}, timeout=25
            )
            response = raw_response.json()
            poll_count += 1

            if response.get("ok") is False:
                print(f"[TELEGRAM API ERROR] {response.get('error_code')}: {response.get('description')}")
                time.sleep(3)
                continue

            if poll_count % 30 == 0:
                print(f"[TELEGRAM LISTENER] Still polling... (cycle {poll_count}, offset {offset})")

            for update in response.get("result", []):
                offset = update["update_id"] + 1

                if "callback_query" in update:
                    handle_callback_query(token, chat_id, update["callback_query"])
                    continue

                message = update.get("message")
                if not message or "text" not in message:
                    continue

                incoming_chat_id = str(message["chat"]["id"])
                msg_text = message["text"].strip()
                print(f"[TELEGRAM LISTENER] Incoming chat_id={incoming_chat_id}: '{msg_text}'")

                if incoming_chat_id != str(chat_id).strip():
                    print(f"[TELEGRAM LISTENER] Ignored chat_id mismatch (expected {chat_id})")
                    continue

                parts = msg_text.split(maxsplit=1)
                cmd = parts[0].split("@")[0].lower()
                args = parts[1].strip() if len(parts) > 1 else ""

                if cmd in ("/start", "/menu"):
                    send_telegram_message(token, chat_id, build_control_panel_text(), build_control_panel_markup())
                elif cmd == "/help":
                    send_telegram_message(token, chat_id, build_help_text())
                elif cmd == "/add":
                    handle_add_coins(token, chat_id, args)
                elif cmd == "/remove":
                    handle_remove_coins(token, chat_id, args)
                elif cmd == "/list":
                    txt, markup = build_watchlist_view()
                    send_telegram_message(token, chat_id, txt, markup)
                elif cmd == "/report":
                    send_telegram_message(token, chat_id, build_premium_report_string())
                elif cmd == "/status":
                    send_telegram_message(token, chat_id, build_status_text())
                elif cmd == "/pause":
                    with STATE_LOCK:
                        BOT_SETTINGS["paused"] = True
                    save_state()
                    send_telegram_message(token, chat_id, "⏸️ <b>Scanner Paused.</b> <code>/resume</code> se wapas chalu karein.")
                elif cmd == "/resume":
                    with STATE_LOCK:
                        BOT_SETTINGS["paused"] = False
                    save_state()
                    send_telegram_message(token, chat_id, "▶️ <b>Scanner Resumed!</b>")
                elif cmd == "/interval":
                    try:
                        secs = int(args)
                        if secs == 0:
                            with STATE_LOCK:
                                BOT_SETTINGS["auto_report"] = False
                            save_state()
                            send_telegram_message(token, chat_id, "🔕 <b>Auto-report OFF</b> kar diya gaya hai.")
                        elif 30 <= secs <= 86400:
                            with STATE_LOCK:
                                BOT_SETTINGS["report_interval"] = secs
                                BOT_SETTINGS["auto_report"] = True
                            save_state()
                            send_telegram_message(token, chat_id, f"⏱️ Auto-report interval set to <code>{secs}s</code>.")
                        else:
                            send_telegram_message(token, chat_id, "⚠️ Interval <code>30</code> se <code>86400</code> sec ke beech (ya <code>0</code> for OFF) rakhein.")
                    except ValueError:
                        send_telegram_message(token, chat_id, "⚠️ Usage: <code>/interval 300</code> (ya <code>/interval 0</code> for OFF)")
                elif cmd == "/threshold":
                    try:
                        val = int(args)
                        if 50 <= val <= 95:
                            with STATE_LOCK:
                                BOT_SETTINGS["score_threshold"] = val
                            save_state()
                            send_telegram_message(token, chat_id, f"🎯 Trigger threshold set to <code>{val}/100</code>.")
                        else:
                            send_telegram_message(token, chat_id, "⚠️ Threshold <code>50</code> se <code>95</code> ke beech rakhein.")
                    except ValueError:
                        send_telegram_message(token, chat_id, "⚠️ Usage: <code>/threshold 75</code>")
                elif cmd == "/clear":
                    send_telegram_message(
                        token,
                        chat_id,
                        "⚠️ <b>Poori watchlist clear karni hai?</b>",
                        {
                            "inline_keyboard": [
                                [
                                    {"text": "✅ Haan, Clear Karo", "callback_data": "do_clear"},
                                    {"text": "❌ Cancel", "callback_data": "action_menu"},
                                ]
                            ]
                        },
                    )
        except Exception as e:
            print(f"[CONTROL PANEL ERROR] {e}")
            traceback.print_exc()
            time.sleep(2)
        time.sleep(0.5)


# --- MAIN SCANNER LOOP ---
def run_bot_loop():
    token = sanitize_telegram_token(get_clean_env_var("TELEGRAM_TOKEN"))
    chat_id = get_clean_env_var("TELEGRAM_CHAT_ID")

    send_telegram_message(
        token,
        chat_id,
        "🚀 <b>Smart Fallback Hybrid Scalper V19 Live!</b>\n"
        "Use <code>/menu</code> for interactive controls or <code>/add BTC</code> to start tracking.",
        build_control_panel_markup(),
    )

    last_report_time = time.time()

    while True:
        try:
            with STATE_LOCK:
                paused = BOT_SETTINGS["paused"]
                active_router_snapshot = dict(TRACKED_COINS_ROUTER)
                auto_report = BOT_SETTINGS["auto_report"]
                report_interval = BOT_SETTINGS["report_interval"]
                spot_alerts = BOT_SETTINGS["spot_alerts"]

            if paused or not active_router_snapshot:
                time.sleep(5)
                continue

            for asset, route_info in active_router_snapshot.items():
                try:
                    metrics = ENGINE.evaluate_hybrid_asset(asset, route_info)
                    if metrics:
                        clean_name = asset.split("/")[0]
                        with STATE_LOCK:
                            LATEST_METRICS_CACHE[clean_name] = metrics

                        allow_alert = route_info["type"] == "FUTURES" or spot_alerts
                        if metrics["status"] == "TRIGGER" and allow_alert:
                            alert_txt = (
                                f"🚨 <b>[{html.escape(route_info['type'])} REVERSAL TRIGGER]</b> 🚨\n\n"
                                f"<b>Coin:</b> <code>{html.escape(clean_name)}</code>\n"
                                f"<b>Exchange:</b> <code>{html.escape(route_info['exchange'])}</code>\n"
                                f"<b>Price:</b> <code>{format_price(metrics['price'])}</code>\n"
                                f"<b>Exhaustion Score:</b> <code>{metrics['score']:.0f}/100</code>\n"
                                f"<b>RSI (15M/5M/1M):</b> <code>{safe_int(metrics['rsi_15m'])} / "
                                f"{safe_int(metrics['rsi_5m'])} / {safe_int(metrics['rsi_1m'])}</code>\n"
                                f"<b>15M Volume:</b> <code>{metrics['vol_ratio']}x avg</code>"
                            )
                            send_telegram_message(token, chat_id, alert_txt)
                except Exception as e:
                    print(f"[BOT LOOP EXCEPTION] {asset}: {e}")
                    traceback.print_exc()
                time.sleep(0.5)

            current_time = time.time()
            if auto_report and (current_time - last_report_time >= report_interval):
                try:
                    send_telegram_message(token, chat_id, build_premium_report_string())
                except Exception as e:
                    print(f"[REPORT SEND EXCEPTION] {e}")
                last_report_time = current_time

            time.sleep(5)

        except Exception as e:
            print(f"[MAIN LOOP EXCEPTION] {e}")
            traceback.print_exc()
            send_telegram_message(
                token,
                chat_id,
                f"⚠️ <b>Bot hit an internal error and recovered:</b> <code>{html.escape(str(e))}</code>",
            )
            time.sleep(7)


if __name__ == "__main__":
    load_state()

    server_thread = Thread(target=run_web_server, daemon=True)
    server_thread.start()

    control_thread = Thread(target=telegram_control_panel_listener, daemon=True)
    control_thread.start()

    while True:
        try:
            run_bot_loop()
        except Exception as e:
            print(f"[FATAL - RESTARTING run_bot_loop] {e}")
            traceback.print_exc()
            time.sleep(5)
