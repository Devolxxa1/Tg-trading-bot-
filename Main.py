"""
IQ Option Telegram Signal + PRACTICE Demo Auto-Trade Bot
========================================================

What this bot does
------------------
1. Reads LIVE candles from IQ Option (never simulated data).
2. Scores CALL and PUT setups from 0-100 using EMA trend, RSI momentum,
   candle confirmation, 20-bar range position and higher-timeframe alignment.
3. Sends a Telegram PREPARATION signal 60 seconds before the intended entry.
4. Re-fetches candles at entry time and re-checks the setup.
5. Only if the setup still passes MIN_CONFIDENCE (default 70), the direction is
   unchanged, and the broker contract is available, it places an automatic
   trade on the PRACTICE (demo) balance.
6. Records every signal and every closed trade to JSONL files so you can
   measure the REAL win rate by score bucket (/stats in Telegram).

Important honesty note
----------------------
A score of 70/100 is a strategy score, NOT a proven 70% probability of winning.
The /stats command shows the measured win rate so the score can be calibrated
from real outcomes. Broker rejections (asset closed/unavailable) are logged as
"rejected" and are NEVER counted as strategy losses.

Safety
------
- AUTO_TRADE_DEMO=true refuses to start unless IQ_BALANCE=PRACTICE.
- No martingale, no doubling, no real-money fallback.
- Unavailable assets are skipped, not blindly retried.

Render start command:  python Main.py
"""

import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

try:
    from iqoptionapi.stable_api import IQ_Option
except Exception:  # pragma: no cover - handled at connect time
    IQ_Option = None


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def env_bool(name, default):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def env_int(name, default):
    try:
        return int(str(os.getenv(name, default)).strip())
    except ValueError:
        return default


def env_float(name, default):
    try:
        return float(str(os.getenv(name, default)).strip())
    except ValueError:
        return default


IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()
IQ_PASSWORD = os.getenv("IQ_PASSWORD", "")
IQ_BALANCE = os.getenv("IQ_BALANCE", "PRACTICE").strip().upper()
IQ_PRODUCT = os.getenv("IQ_PRODUCT", "binary").strip().lower()  # binary | digital

AUTO_TRADE_DEMO = env_bool("AUTO_TRADE_DEMO", True)
MIN_CONFIDENCE = env_float("MIN_CONFIDENCE", 70.0)
MANUAL_MIN_CONFIDENCE = env_float("MANUAL_MIN_CONFIDENCE", 50.0)
PREPARE_SECONDS = env_int("PREPARE_SECONDS", 60)
STAKE_AMOUNT = env_float("STAKE_AMOUNT", 1.0)
EXPIRY_RAW = os.getenv("EXPIRY_MINUTES", "auto").strip().lower()
MAX_OPEN_TRADES = env_int("MAX_OPEN_TRADES", 3)
COOLDOWN_SECONDS = env_int("COOLDOWN_SECONDS", 300)
SCAN_INTERVAL = env_float("SCAN_INTERVAL_SECONDS", 15.0)
REQUEST_DELAY = env_float("REQUEST_DELAY_SECONDS", 0.25)
MAX_PAIRS = env_int("MAX_PAIRS", 0)  # 0 = no limit when IQ_PAIRS=ALL
INCLUDE_OTC = env_bool("INCLUDE_OTC", False)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

SIGNAL_LOG_FILE = os.getenv("SIGNAL_LOG_FILE", "signals.jsonl")
TRADE_LOG_FILE = os.getenv("TRADE_LOG_FILE", "trades.jsonl")
PORT = env_int("PORT", 10000)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

DEFAULT_PAIRS = [
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD",
    "USDCHF", "EURJPY", "GBPJPY", "EURGBP", "AUDJPY",
]
IQ_PAIRS_RAW = os.getenv("IQ_PAIRS", ",".join(DEFAULT_PAIRS)).strip()
TIMEFRAMES = [
    int(x) for x in os.getenv("TIMEFRAMES", "60,300,900").split(",") if x.strip().isdigit()
]
if not TIMEFRAMES:
    TIMEFRAMES = [60, 300, 900]

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("iqbot")

START_TIME = time.time()
stop_event = threading.Event()
api_lock = threading.RLock()
state_lock = threading.RLock()
file_lock = threading.Lock()

api = None
iq_connected = False
pending_signals = {}   # key -> pending setup
open_trades = {}       # order_id -> trade dict
cooldowns = {}         # key -> epoch until which scanning is paused
trade_records = []     # closed trade records for /stats
telegram_offset = None

_open_cache = {"ts": 0.0, "data": {}}
_pairs_cache = {"ts": 0.0, "pairs": []}
_trend_cache = {}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def fmt_tf(seconds):
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"


def new_trade_id():
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + os.urandom(3).hex()


def append_jsonl(path, payload):
    try:
        with file_lock:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, default=str) + "\n")
    except Exception as exc:
        log.warning("Could not write %s: %s", path, exc)


def load_history():
    if not os.path.exists(TRADE_LOG_FILE):
        return
    try:
        with open(TRADE_LOG_FILE, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("event") == "closed":
                    trade_records.append(row)
        log.info("Loaded %d closed trade records", len(trade_records))
    except Exception as exc:
        log.warning("Could not load trade history: %s", exc)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
def tg_send(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("Telegram (not configured): %s", text.replace("\n", " | "))
        return False
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if response.status_code != 200:
            log.warning("Telegram send failed: %s %s", response.status_code, response.text[:200])
            return False
        return True
    except Exception as exc:
        log.warning("Telegram error: %s", exc)
        return False


def tg_get_updates(offset):
    response = requests.get(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
        params={"timeout": 20, "offset": offset if offset is not None else -1},
        timeout=30,
    )
    if response.status_code != 200:
        return []
    return response.json().get("result", [])


# ---------------------------------------------------------------------------
# IQ Option connection
# ---------------------------------------------------------------------------
def connect_iq():
    """Connect and select the configured balance. Raises on failure."""
    global api, iq_connected
    if IQ_Option is None:
        raise RuntimeError("iqoptionapi is not installed. Check requirements.txt")

    log.info("Connecting to IQ Option...")
    client = IQ_Option(IQ_EMAIL, IQ_PASSWORD)
    check, reason = client.connect()
    if not check:
        raise RuntimeError(f"IQ Option login failed: {reason}")
    client.change_balance(IQ_BALANCE)
    with api_lock:
        api = client
    iq_connected = True
    log.info("IQ Option connected. Balance mode: %s", IQ_BALANCE)


def ensure_connection():
    global iq_connected
    try:
        with api_lock:
            healthy = api is not None and api.check_connect()
        if healthy:
            iq_connected = True
            return True
    except Exception:
        pass
    iq_connected = False
    return False


def reconnect_loop():
    delay = 5
    while not stop_event.is_set():
        if ensure_connection():
            return True
        log.warning("IQ Option disconnected. Reconnecting in %ss...", delay)
        try:
            connect_iq()
            tg_send("🔌 IQ Option reconnected.")
            return True
        except Exception as exc:
            log.error("Reconnect failed: %s", exc)
            stop_event.wait(delay)
            delay = min(delay * 2, 120)
    return False


# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------
def fetch_candles(asset, timeframe, count=120):
    """Return closed candles oldest->newest. Maps IQ's max/min to high/low."""
    with api_lock:
        if api is None:
            raise RuntimeError("Not connected")
        raw = api.get_candles(asset, timeframe, count, time.time())
    if not raw:
        return []

    candles = []
    for row in raw:
        try:
            t = int(row.get("from", row.get("at", 0)))
            open_ = float(row["open"])
            close = float(row["close"])
            high = float(row.get("max", row.get("high", max(open_, close))))
            low = float(row.get("min", row.get("low", min(open_, close))))
        except (KeyError, TypeError, ValueError):
            continue
        candles.append({"t": t, "open": open_, "high": high, "low": low, "close": close})

    candles.sort(key=lambda c: c["t"])
    deduped = []
    seen = set()
    for candle in candles:
        if candle["t"] in seen:
            continue
        seen.add(candle["t"])
        deduped.append(candle)

    now = time.time()
    closed = [c for c in deduped if c["t"] + timeframe <= now + 1]
    return closed


def ema(values, period):
    if len(values) < period:
        return None
    k = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for price in values[period:]:
        result = price * k + result * (1 - k)
    return result


def rsi(values, period=14):
    if len(values) < period + 1:
        return 50.0
    gains, losses = 0.0, 0.0
    for i in range(-period, 0):
        change = values[i] - values[i - 1]
        if change >= 0:
            gains += change
        else:
            losses -= change
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - (100.0 / (1.0 + rs))


def compute_trend(asset, timeframe):
    candles = fetch_candles(asset, timeframe, 80)
    if len(candles) < 55:
        return "flat"
    closes = [c["close"] for c in candles]
    e9, e21, e50 = ema(closes, 9), ema(closes, 21), ema(closes, 50)
    if None in (e9, e21, e50):
        return "flat"
    if e9 > e21 > e50:
        return "bull"
    if e9 < e21 < e50:
        return "bear"
    return "flat"


def trend_cached(asset, timeframe):
    key = (asset, timeframe)
    hit = _trend_cache.get(key)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    trend = compute_trend(asset, timeframe)
    _trend_cache[key] = (time.time(), trend)
    return trend


def analyze(asset, timeframe):
    """Return a setup dict or None. Score is 0-100, direction is call/put."""
    candles = fetch_candles(asset, timeframe, 120)
    if len(candles) < 60:
        return None

    closes = [c["close"] for c in candles]
    e9, e21, e50 = ema(closes, 9), ema(closes, 21), ema(closes, 50)
    if None in (e9, e21, e50):
        return None

    close = closes[-1]
    r = rsi(closes, 14)
    r_prev = rsi(closes[:-3], 14) if len(closes) > 20 else r
    last, prev = candles[-1], candles[-2]

    bull = bear = 0.0
    bull_reasons, bear_reasons = [], []

    # 1) EMA trend stack (30 / 15)
    if e9 > e21 > e50:
        bull += 30
        bull_reasons.append("EMA 9>21>50 bullish stack")
    elif e9 > e21:
        bull += 15
        bull_reasons.append("EMA9 above EMA21")
    if e9 < e21 < e50:
        bear += 30
        bear_reasons.append("EMA 9<21<50 bearish stack")
    elif e9 < e21:
        bear += 15
        bear_reasons.append("EMA9 below EMA21")

    # 2) Price location vs EMA21 (15)
    if close > e21:
        bull += 15
        bull_reasons.append("price above EMA21")
    elif close < e21:
        bear += 15
        bear_reasons.append("price below EMA21")

    # 3) RSI momentum, avoiding exhausted extremes (20 / 10)
    if 52 <= r <= 68 and r > r_prev:
        bull += 20
        bull_reasons.append(f"RSI {r:.1f} rising in bullish zone")
    elif 50 < r < 72:
        bull += 10
        bull_reasons.append(f"RSI {r:.1f} above 50")
    if 32 <= r <= 48 and r < r_prev:
        bear += 20
        bear_reasons.append(f"RSI {r:.1f} falling in bearish zone")
    elif 28 < r < 50:
        bear += 10
        bear_reasons.append(f"RSI {r:.1f} below 50")

    # 4) Candle confirmation + follow-through (10 + 5)
    if last["close"] > last["open"] and last["close"] > prev["close"]:
        bull += 10
        bull_reasons.append("bullish candle confirmation")
        if last["close"] > prev["high"]:
            bull += 5
            bull_reasons.append("close above previous high")
    if last["close"] < last["open"] and last["close"] < prev["close"]:
        bear += 10
        bear_reasons.append("bearish candle confirmation")
        if last["close"] < prev["low"]:
            bear += 5
            bear_reasons.append("close below previous low")

    # 5) Position inside the last 20-bar range (10)
    window = candles[-20:]
    high20 = max(c["high"] for c in window)
    low20 = min(c["low"] for c in window)
    position = (close - low20) / (high20 - low20) if high20 > low20 else 0.5
    if position >= 0.75:
        bull += 10
        bull_reasons.append("price in top of 20-bar range")
    elif position <= 0.25:
        bear += 10
        bear_reasons.append("price in bottom of 20-bar range")

    # 6) Higher-timeframe alignment (10)
    higher_tf = next((tf for tf in (60, 300, 900, 1800, 3600) if tf > timeframe), None)
    if higher_tf:
        trend = trend_cached(asset, higher_tf)
        if trend == "bull":
            bull += 10
            bull_reasons.append(f"{fmt_tf(higher_tf)} trend bullish")
        elif trend == "bear":
            bear += 10
            bear_reasons.append(f"{fmt_tf(higher_tf)} trend bearish")

    if bull > bear:
        direction, score, reasons = "call", bull, bull_reasons
    elif bear > bull:
        direction, score, reasons = "put", bear, bear_reasons
    else:
        return None

    score = round(min(score, 100.0), 1)
    if score < 40:
        return None

    return {
        "asset": asset,
        "timeframe": timeframe,
        "direction": direction,
        "score": score,
        "price": close,
        "rsi": round(r, 1),
        "ema9": e9,
        "ema21": e21,
        "ema50": e50,
        "reasons": reasons,
    }


def pick_expiry(timeframe, score):
    """Dynamic expiry. EXPIRY_MINUTES=auto -> 1/5/15/30 by timeframe."""
    if EXPIRY_RAW not in ("", "auto"):
        try:
            return max(1, int(EXPIRY_RAW))
        except ValueError:
            pass
    if timeframe <= 60:
        return 1
    if timeframe <= 300:
        return 5
    if timeframe <= 900:
        return 15
    return 30


# ---------------------------------------------------------------------------
# Asset discovery and availability
# ---------------------------------------------------------------------------
def get_open_times():
    if time.time() - _open_cache["ts"] < 30 and _open_cache["data"]:
        return _open_cache["data"]
    with api_lock:
        if api is None:
            raise RuntimeError("Not connected")
        data = api.get_all_open_time()
    if isinstance(data, dict):
        _open_cache["data"] = data
        _open_cache["ts"] = time.time()
    return _open_cache["data"]


def discover_pairs():
    try:
        data = get_open_times()
    except Exception as exc:
        log.warning("Pair discovery failed, using default list: %s", exc)
        return list(DEFAULT_PAIRS)

    pairs = set()
    for kind in ("binary", "turbo"):
        for name, node in (data.get(kind) or {}).items():
            if not isinstance(node, dict) or not node.get("open"):
                continue
            if not INCLUDE_OTC and name.endswith("-OTC"):
                continue
            if re.fullmatch(r"[A-Z]{6}(-OTC)?", name):
                pairs.add(name)
    result = sorted(pairs)
    if MAX_PAIRS > 0:
        result = result[:MAX_PAIRS]
    return result or list(DEFAULT_PAIRS)


def get_pairs():
    if IQ_PAIRS_RAW.upper() != "ALL":
        return [p.strip().upper() for p in IQ_PAIRS_RAW.split(",") if p.strip()]
    if time.time() - _pairs_cache["ts"] > 300 or not _pairs_cache["pairs"]:
        _pairs_cache["pairs"] = discover_pairs()
        _pairs_cache["ts"] = time.time()
        log.info("Discovered %d open currency pairs", len(_pairs_cache["pairs"]))
    return _pairs_cache["pairs"]


def is_asset_available(asset):
    """Best-effort pre-check. Unknown -> True and let the broker decide."""
    if IQ_PRODUCT == "digital":
        try:
            with api_lock:
                data = api.get_digital_underlying_list_data()
            items = []
            if isinstance(data, dict):
                items = data.get("underlying_list") or data.get("underlying") or []
            elif isinstance(data, list):
                items = data
            if not items:
                return True
            base = asset.replace("-OTC", "")
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = item.get("underlying") or item.get("active") or item.get("symbol")
                if name in (asset, base):
                    return not bool(item.get("is_suspended", False))
            return True
        except Exception:
            return True

    try:
        data = get_open_times()
    except Exception as exc:
        log.warning("Availability check failed for %s: %s", asset, exc)
        return True
    if not data:
        return True

    found = False
    for kind in ("binary", "turbo"):
        node = (data.get(kind) or {}).get(asset)
        if isinstance(node, dict):
            found = True
            if node.get("open"):
                return True
    if not found:
        return True  # not listed; broker will validate
    return False


# ---------------------------------------------------------------------------
# Order execution and result tracking
# ---------------------------------------------------------------------------
def place_order(asset, direction, stake, expiry_minutes):
    with api_lock:
        if IQ_PRODUCT == "digital":
            return api.buy_digital_spot(asset, stake, direction, expiry_minutes * 60)
        return api.buy(stake, asset, direction, expiry_minutes)


def parse_closed_item(item, stake):
    raw = str(item.get("win") or item.get("result") or "").lower()

    def to_float(value):
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    amount = to_float(item.get("amount")) or stake
    profit = None
    for key in ("profit", "profit_amount"):
        profit = to_float(item.get(key))
        if profit is not None:
            break
    if profit is None:
        win_amount = to_float(item.get("win_amount"))
        if win_amount is not None:
            # win_amount is normally the total returned (stake + winnings).
            profit = win_amount - amount

    if raw in ("win", "won"):
        outcome = "win"
    elif raw in ("loose", "loss", "lost"):
        outcome = "loss"
    elif raw in ("equal", "tie", "stand"):
        outcome = "tie"
    elif profit is not None:
        outcome = "win" if profit > 0 else "loss" if profit < 0 else "tie"
    else:
        return None

    if profit is None:
        profit = round(stake * 0.8, 2) if outcome == "win" else -stake if outcome == "loss" else 0.0
    if outcome == "loss" and profit > 0:
        profit = -abs(profit)
    if outcome == "tie":
        profit = 0.0
    return {"outcome": outcome, "profit": round(float(profit), 2)}


def get_binary_result(order_id, stake):
    with api_lock:
        data = api.get_async_order(order_id)

    candidates = []
    if isinstance(data, dict):
        closed = data.get("option-closed")
        if isinstance(closed, dict):
            candidates = [closed]
        elif isinstance(closed, list):
            candidates = closed
    for item in candidates:
        if str(item.get("id")) == str(order_id):
            parsed = parse_closed_item(item, stake)
            if parsed:
                return parsed
    if len(candidates) == 1:
        parsed = parse_closed_item(candidates[0], stake)
        if parsed:
            return parsed

    try:
        with api_lock:
            info = api.get_betinfo(order_id)
        if isinstance(info, dict):
            node = info.get("result") if isinstance(info.get("result"), dict) else info
            parsed = parse_closed_item(node, stake)
            if parsed:
                return parsed
    except Exception:
        pass
    return None


def get_digital_result(order_id, stake):
    try:
        with api_lock:
            result = api.check_win_digital_v2(order_id)
    except Exception:
        return None
    if isinstance(result, dict):
        return parse_closed_item(result, stake)
    if isinstance(result, (int, float)):
        profit = float(result)
        outcome = "win" if profit > 0 else "loss" if profit < 0 else "tie"
        return {"outcome": outcome, "profit": round(profit, 2)}
    return None


def finalize_trade(trade, result):
    order_id = trade["order_id"]
    with state_lock:
        open_trades.pop(str(order_id), None)

    outcome = result["outcome"] if result else "unknown"
    profit = result["profit"] if result else None

    record = {
        "event": "closed",
        "trade_id": trade["trade_id"],
        "order_id": order_id,
        "asset": trade["asset"],
        "direction": trade["direction"],
        "timeframe": trade["timeframe"],
        "score": trade["score"],
        "stake": trade["stake"],
        "expiry_minutes": trade["expiry_minutes"],
        "opened_at": trade["opened_at"],
        "closed_at": utc_now(),
        "outcome": outcome,
        "profit": profit,
    }
    append_jsonl(TRADE_LOG_FILE, record)
    if outcome in ("win", "loss", "tie"):
        with state_lock:
            trade_records.append(record)

    label = f"{trade['asset']} {trade['direction'].upper()}"
    if outcome == "win":
        tg_send(f"✅ WIN | {label}\nProfit: +${profit:.2f}\nScore was {trade['score']}/100")
    elif outcome == "loss":
        tg_send(f"❌ LOSS | {label}\nResult: -${abs(profit):.2f}\nScore was {trade['score']}/100")
    elif outcome == "tie":
        tg_send(f"➖ TIE | {label}\nStake returned.")
    else:
        tg_send(
            f"⚠️ RESULT UNCONFIRMED | {label}\n"
            "The broker did not return a final result in time. "
            "It is NOT counted as a win or a loss."
        )


def track_trade(trade):
    wait_seconds = trade["expiry_minutes"] * 60 + 8
    if stop_event.wait(wait_seconds):
        return
    deadline = time.time() + 180
    result = None
    while time.time() < deadline and not stop_event.is_set():
        try:
            if IQ_PRODUCT == "digital":
                result = get_digital_result(trade["order_id"], trade["stake"])
            else:
                result = get_binary_result(trade["order_id"], trade["stake"])
        except Exception as exc:
            log.warning("Result poll error for %s: %s", trade["order_id"], exc)
        if result:
            break
        stop_event.wait(5)
    finalize_trade(trade, result)


def execute_trade(setup, expiry_minutes):
    trade_id = new_trade_id()
    try:
        check, order_id = place_order(
            setup["asset"], setup["direction"], STAKE_AMOUNT, expiry_minutes
        )
    except Exception as exc:
        check, order_id = False, str(exc)

    if not check:
        reason = str(order_id)
        log.warning("Order rejected %s %s: %s", setup["asset"], setup["direction"], reason)
        append_jsonl(TRADE_LOG_FILE, {
            "event": "rejected",
            "trade_id": trade_id,
            "time": utc_now(),
            "asset": setup["asset"],
            "direction": setup["direction"],
            "score": setup["score"],
            "reason": reason,
        })
        if "not available" in reason.lower() or "closed" in reason.lower():
            tg_send(
                f"⏭ SKIPPED | {setup['asset']} {setup['direction'].upper()}\n"
                "Broker says this contract is not available right now. "
                "Not counted as a loss and not retried blindly."
            )
        else:
            tg_send(f"⚠️ ORDER FAILED | {setup['asset']}\nBroker: {reason[:300]}")
        return False

    trade = {
        "trade_id": trade_id,
        "order_id": order_id,
        "asset": setup["asset"],
        "direction": setup["direction"],
        "timeframe": setup["timeframe"],
        "score": setup["score"],
        "stake": STAKE_AMOUNT,
        "expiry_minutes": expiry_minutes,
        "opened_at": utc_now(),
    }
    with state_lock:
        open_trades[str(order_id)] = trade
    append_jsonl(TRADE_LOG_FILE, {"event": "opened", **trade})

    tg_send(
        f"🤖 DEMO TRADE PLACED\n"
        f"{setup['asset']} {setup['direction'].upper()}\n"
        f"Stake: ${STAKE_AMOUNT:.2f} | Expiry: {expiry_minutes}m\n"
        f"Score: {setup['score']}/100 | Order: {order_id}\n"
        f"Balance: {IQ_BALANCE} (demo)"
    )
    threading.Thread(target=track_trade, args=(trade,), daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# Signal workflow: prepare -> wait 60s -> recheck -> enter
# ---------------------------------------------------------------------------
def has_active_asset(asset):
    with state_lock:
        if any(p["asset"] == asset for p in pending_signals.values()):
            return True
        if any(t["asset"] == asset for t in open_trades.values()):
            return True
    return False


def create_pending(setup):
    key = f"{setup['asset']}:{setup['timeframe']}"
    expiry = pick_expiry(setup["timeframe"], setup["score"])
    entry_at = time.time() + PREPARE_SECONDS
    pending = {**setup, "key": key, "expiry_minutes": expiry, "entry_at": entry_at}
    with state_lock:
        pending_signals[key] = pending

    append_jsonl(SIGNAL_LOG_FILE, {
        "event": "prepared",
        "time": utc_now(),
        "entry_at": datetime.fromtimestamp(entry_at, timezone.utc).strftime("%H:%M:%S UTC"),
        **setup,
        "expiry_minutes": expiry,
    })

    arrow = "🔼 CALL" if setup["direction"] == "call" else "🔽 PUT"
    entry_clock = datetime.fromtimestamp(entry_at, timezone.utc).strftime("%H:%M:%S UTC")
    tg_send(
        f"📡 PREPARE SIGNAL\n"
        f"{setup['asset']} | {arrow}\n"
        f"Timeframe: {fmt_tf(setup['timeframe'])} | Score: {setup['score']}/100\n"
        f"Entry in {PREPARE_SECONDS}s at {entry_clock}\n"
        f"Planned expiry: {expiry} minute(s)\n"
        f"Why: {', '.join(setup['reasons'])}\n"
        f"A demo trade is placed ONLY if the recheck still passes."
    )


def process_pending():
    now = time.time()
    with state_lock:
        due = [p for p in pending_signals.values() if now >= p["entry_at"]]
    for pending in due:
        key = pending["key"]
        with state_lock:
            pending_signals.pop(key, None)
        cooldowns[key] = time.time() + COOLDOWN_SECONDS

        try:
            fresh = analyze(pending["asset"], pending["timeframe"])
        except Exception as exc:
            log.warning("Recheck failed for %s: %s", key, exc)
            fresh = None

        label = f"{pending['asset']} {pending['direction'].upper()}"
        if not fresh:
            tg_send(f"❎ CANCELLED | {label}\nNot enough fresh data at entry time.")
            continue
        if fresh["direction"] != pending["direction"] or fresh["score"] < MIN_CONFIDENCE:
            tg_send(
                f"❎ CANCELLED | {label}\n"
                f"Recheck: {fresh['direction'].upper()} {fresh['score']}/100 "
                f"(need {MIN_CONFIDENCE:.0f}+ same direction). No trade placed."
            )
            append_jsonl(SIGNAL_LOG_FILE, {
                "event": "cancelled",
                "time": utc_now(),
                "asset": pending["asset"],
                "original_score": pending["score"],
                "recheck_direction": fresh["direction"],
                "recheck_score": fresh["score"],
            })
            continue

        with state_lock:
            at_capacity = len(open_trades) >= MAX_OPEN_TRADES
        if at_capacity:
            tg_send(f"⏭ SKIPPED | {label}\nMax open demo trades reached.")
            continue

        if not is_asset_available(pending["asset"]):
            log.info("Skipping %s: contract not available", pending["asset"])
            append_jsonl(SIGNAL_LOG_FILE, {
                "event": "unavailable",
                "time": utc_now(),
                "asset": pending["asset"],
                "direction": pending["direction"],
                "score": fresh["score"],
            })
            tg_send(
                f"⏭ SKIPPED | {label}\n"
                "Broker contract is closed/unavailable at entry. "
                "No trade placed; not counted as a loss."
            )
            continue

        if AUTO_TRADE_DEMO:
            execute_trade(fresh, pending["expiry_minutes"])
        else:
            tg_send(
                f"🟢 ENTRY NOW (signal-only mode)\n{label}\n"
                f"Score: {fresh['score']}/100 | Expiry: {pending['expiry_minutes']}m"
            )


def scan_once():
    pairs = get_pairs()
    log.info("Scanning %d pairs x %d timeframes", len(pairs), len(TIMEFRAMES))
    for asset in pairs:
        if stop_event.is_set():
            return
        for timeframe in TIMEFRAMES:
            if stop_event.is_set():
                return
            key = f"{asset}:{timeframe}"
            with state_lock:
                if key in pending_signals:
                    continue
            if cooldowns.get(key, 0) > time.time():
                continue
            if has_active_asset(asset):
                continue
            try:
                setup = analyze(asset, timeframe)
            except Exception as exc:
                log.warning("Analysis error %s %s: %s", asset, timeframe, exc)
                stop_event.wait(1)
                continue
            if setup and setup["score"] >= MIN_CONFIDENCE:
                log.info(
                    "Setup %s %s %s score=%s",
                    asset, timeframe, setup["direction"], setup["score"],
                )
                create_pending(setup)
            stop_event.wait(REQUEST_DELAY)


def scanner_loop():
    while not stop_event.is_set():
        try:
            if ensure_connection():
                scan_once()
            else:
                reconnect_loop()
        except Exception as exc:
            log.exception("Scanner loop error: %s", exc)
        stop_event.wait(SCAN_INTERVAL)


# ---------------------------------------------------------------------------
# Stats / learning feedback
# ---------------------------------------------------------------------------
def compute_stats():
    with state_lock:
        records = list(trade_records)
    closed = [r for r in records if r.get("outcome") in ("win", "loss", "tie")]
    wins = sum(1 for r in closed if r["outcome"] == "win")
    losses = sum(1 for r in closed if r["outcome"] == "loss")
    ties = sum(1 for r in closed if r["outcome"] == "tie")
    decided = wins + losses
    profit = sum(float(r.get("profit") or 0) for r in closed)

    buckets = {"<70": [0, 0], "70-79": [0, 0], "80-89": [0, 0], "90-100": [0, 0]}
    for record in closed:
        if record["outcome"] == "tie":
            continue
        score = float(record.get("score") or 0)
        bucket = "<70" if score < 70 else "70-79" if score < 80 else "80-89" if score < 90 else "90-100"
        buckets[bucket][1] += 1
        if record["outcome"] == "win":
            buckets[bucket][0] += 1

    return {
        "closed": len(closed),
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "win_rate": round(100.0 * wins / decided, 1) if decided else None,
        "profit": round(profit, 2),
        "buckets": {
            name: {
                "trades": total,
                "win_rate": round(100.0 * won / total, 1) if total else None,
            }
            for name, (won, total) in buckets.items()
        },
    }


def stats_text():
    stats = compute_stats()
    if not stats["closed"]:
        return (
            "📊 No closed demo trades recorded yet.\n"
            "Scores are heuristic until real outcomes are measured. "
            "Let the bot collect results, then check /stats again."
        )
    lines = [
        "📊 MEASURED DEMO RESULTS",
        f"Closed: {stats['closed']} | W {stats['wins']} / L {stats['losses']} / T {stats['ties']}",
        f"Win rate: {stats['win_rate']}% | Profit: ${stats['profit']:.2f}",
        "By score bucket:",
    ]
    for name, data in stats["buckets"].items():
        rate = "n/a" if data["win_rate"] is None else f"{data['win_rate']}%"
        lines.append(f"  {name}: {data['trades']} trades, {rate} wins")
    lines.append("A high score is not a guaranteed win rate; this table is the calibration.")
    return "\n".join(lines)


def status_text():
    with state_lock:
        pending_count = len(pending_signals)
        open_count = len(open_trades)
    uptime_min = int((time.time() - START_TIME) // 60)
    return (
        f"🤖 BOT STATUS\n"
        f"IQ connected: {iq_connected}\n"
        f"Balance: {IQ_BALANCE} | Product: {IQ_PRODUCT}\n"
        f"Auto demo trade: {AUTO_TRADE_DEMO}\n"
        f"Min score: {MIN_CONFIDENCE:.0f} | Prep: {PREPARE_SECONDS}s\n"
        f"Pairs: {len(get_pairs())} | Timeframes: {','.join(fmt_tf(t) for t in TIMEFRAMES)}\n"
        f"Pending: {pending_count} | Open demo trades: {open_count}\n"
        f"Uptime: {uptime_min} min"
    )


def manual_signal():
    """/signal: best available setup, even around 50. Never auto-trades."""
    tg_send("🔎 Scanning for the best available setup...")
    best = None
    for asset in get_pairs():
        for timeframe in TIMEFRAMES:
            try:
                setup = analyze(asset, timeframe)
            except Exception:
                continue
            if setup and (best is None or setup["score"] > best["score"]):
                best = setup
            stop_event.wait(REQUEST_DELAY)
    if not best:
        tg_send("No readable setup found right now. Try again in a few minutes.")
        return
    arrow = "🔼 CALL" if best["direction"] == "call" else "🔽 PUT"
    warning = "" if best["score"] >= MIN_CONFIDENCE else "\n⚠️ Below auto-trade threshold; information only."
    tg_send(
        f"📌 MANUAL SIGNAL\n{best['asset']} | {arrow}\n"
        f"Timeframe: {fmt_tf(best['timeframe'])} | Score: {best['score']}/100\n"
        f"Suggested expiry: {pick_expiry(best['timeframe'], best['score'])}m\n"
        f"Why: {', '.join(best['reasons'])}{warning}"
    )


def handle_command(text):
    command = text.split()[0].lower().split("@")[0]
    if command in ("/start", "/help"):
        tg_send(
            "Commands:\n"
            "/status - connection and config\n"
            "/stats - measured demo win rate\n"
            "/signal - best setup now (manual, no auto-trade)\n"
            "/help - this message"
        )
    elif command == "/status":
        tg_send(status_text())
    elif command == "/stats":
        tg_send(stats_text())
    elif command == "/signal":
        threading.Thread(target=manual_signal, daemon=True).start()
    else:
        tg_send("Unknown command. Use /help")


def telegram_loop():
    global telegram_offset
    if not TELEGRAM_BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN not set; Telegram commands disabled")
        return
    while not stop_event.is_set():
        try:
            updates = tg_get_updates(telegram_offset)
            for update in updates:
                telegram_offset = update["update_id"] + 1
                message = update.get("message") or update.get("edited_message") or {}
                chat_id = str((message.get("chat") or {}).get("id", ""))
                if TELEGRAM_CHAT_ID and chat_id != str(TELEGRAM_CHAT_ID):
                    continue
                text = (message.get("text") or "").strip()
                if text.startswith("/"):
                    handle_command(text)
        except Exception as exc:
            log.warning("Telegram polling error: %s", exc)
            stop_event.wait(3)


# ---------------------------------------------------------------------------
# Render health server
# ---------------------------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_payload(self, payload, status=200, content_type="application/json"):
        body = payload if isinstance(payload, bytes) else payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/health"):
            with state_lock:
                payload = {
                    "status": "ok",
                    "iq_connected": iq_connected,
                    "balance": IQ_BALANCE,
                    "auto_trade_demo": AUTO_TRADE_DEMO,
                    "pending": len(pending_signals),
                    "open_trades": len(open_trades),
                    "uptime_seconds": int(time.time() - START_TIME),
                }
            self.send_payload(json.dumps(payload))
        elif self.path.startswith("/stats"):
            self.send_payload(json.dumps(compute_stats()))
        else:
            self.send_payload(
                "IQ Option signal bot is running. See /health and /stats\n",
                content_type="text/plain",
            )


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("HEALTH: listening on 0.0.0.0:%d", PORT)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    log.info("CONFIG: AUTO_TRADE_DEMO=%s IQ_BALANCE=%s MIN_CONFIDENCE=%s "
             "PREPARE_SECONDS=%s EXPIRY=%s STAKE=%s PRODUCT=%s",
             AUTO_TRADE_DEMO, IQ_BALANCE, MIN_CONFIDENCE,
             PREPARE_SECONDS, EXPIRY_RAW, STAKE_AMOUNT, IQ_PRODUCT)

    if not IQ_EMAIL or not IQ_PASSWORD:
        raise SystemExit("Missing IQ_EMAIL or IQ_PASSWORD environment variable")
    if IQ_PRODUCT not in ("binary", "digital"):
        raise SystemExit("IQ_PRODUCT must be 'binary' or 'digital'")
    if AUTO_TRADE_DEMO and IQ_BALANCE != "PRACTICE":
        raise SystemExit(
            "SAFETY STOP: AUTO_TRADE_DEMO=true requires IQ_BALANCE=PRACTICE. "
            "Refusing to start so no real-money trade can be placed."
        )

    load_history()
    start_health_server()

    while not stop_event.is_set():
        try:
            connect_iq()
            break
        except Exception as exc:
            log.error("Initial IQ connection failed: %s", exc)
            stop_event.wait(10)

    if stop_event.is_set():
        return

    tg_send(
        f"🚀 Bot started\n"
        f"Balance: {IQ_BALANCE} | Product: {IQ_PRODUCT}\n"
        f"Auto demo trade: {AUTO_TRADE_DEMO} | Min score: {MIN_CONFIDENCE:.0f}\n"
        f"Prep: {PREPARE_SECONDS}s | Expiry: {EXPIRY_RAW}\n"
        f"Pairs: {len(get_pairs())} | TF: {','.join(fmt_tf(t) for t in TIMEFRAMES)}"
    )

    threading.Thread(target=telegram_loop, daemon=True).start()
    threading.Thread(target=scanner_loop, daemon=True).start()

    log.info("Scanner started")
    while not stop_event.is_set():
        try:
            process_pending()
        except Exception as exc:
            log.exception("Pending processor error: %s", exc)
        stop_event.wait(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        stop_event.set()
        log.info("Stopped by user")
