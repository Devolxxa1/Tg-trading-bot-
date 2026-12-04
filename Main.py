"""
Options Trading Bot - IQ Option first, Pocket Option adapter later
=================================================================

Built around a strict options pipeline, not a signal spammer:

    READ -> ANALYSE -> SCORE THRESHOLD -> CONFIRM -> PREPARE -> RECHECK -> EXECUTE
         -> TRACK -> JOURNAL -> LEARN

What changed from the old signal spammer
----------------------------------------
- Strategy rules contribute to a weighted score; MIN_CONFIDENCE is the
  controlling strategy threshold, rather than a second hidden technical gate.
- Binary-family availability is checked before any order; payout is an optional
  additional veto. Unavailable or unknown availability blocks the order.
- A setup must survive two independent scans before you are alerted.
- Only one pending setup at a time, plus a global cooldown between alerts.
- Daily trade/loss limits and a cooldown after a loss. Fixed stake, no martingale.
- One order per confirmed setup. A broker rejection starts a cooldown; it is
  never retried blindly and never counted as a strategy loss.
- Every decision records its rule checklist, and every closed trade records its
  outcome, so /stats can show measured expectancy instead of fake confidence.

Safety
------
- Automatic trading is off real balances by default; explicit AUTO_TRADE_REAL is required.
- No bot-side stake cap is set; the broker may enforce its own limits. No doubling or recovery trades.
- A score is a strategy score, not a guaranteed probability of winning.

Candidate start command: python Main_binary.py (not broker-validated)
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
    import iqoptionapi.constants as IQ_CONSTANTS
except Exception:
    IQ_Option = None
    IQ_CONSTANTS = None


def enable_verified_tls():
    """Restore normal certificate checks in iqoption==6.8.9.1 for HTTP and WS."""
    import ssl
    import certifi
    import iqoptionapi.api as api_module
    import iqoptionapi.global_value as global_value
    from iqoptionapi.ws.client import WebsocketClient

    api_cls = api_module.IQOptionAPI
    if getattr(api_cls, "_verified_tls_enabled", False):
        return
    original_init = api_cls.__init__

    def secure_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.session.verify = certifi.where()

    def secure_start_websocket(self):
        global_value.check_websocket_if_connect = None
        global_value.check_websocket_if_error = False
        global_value.websocket_error_reason = None
        self.websocket_client = WebsocketClient(self)
        ssl_options = {
            "cert_reqs": ssl.CERT_REQUIRED,
            "check_hostname": True,
            "ca_certs": certifi.where(),
        }
        self.websocket_thread = threading.Thread(
            target=self.websocket.run_forever,
            kwargs={"sslopt": ssl_options},
            daemon=True,
        )
        self.websocket_thread.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if global_value.check_websocket_if_error:
                return False, str(global_value.websocket_error_reason or "TLS/WebSocket error")
            if global_value.check_websocket_if_connect == 1:
                return True, None
            if global_value.check_websocket_if_connect == 0:
                return False, "WebSocket closed before connection"
            time.sleep(0.05)
        try:
            self.websocket.close()
        except Exception:
            pass
        return False, "Timed out waiting for verified WebSocket connection"

    api_cls.__init__ = secure_init
    api_cls.start_websocket = secure_start_websocket
    api_cls._verified_tls_enabled = True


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


BROKER = os.getenv("BROKER", "iqoption").strip().lower()
IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()
IQ_PASSWORD = os.getenv("IQ_PASSWORD", "")
IQ_BALANCE = os.getenv("IQ_BALANCE", "PRACTICE").strip().upper()
IQ_PRODUCT = "binary"  # fixed: this build does not offer Blitz or Digital

AUTO_TRADE_REAL = env_bool("AUTO_TRADE_REAL", False)
AUTO_TRADE_DEMO = env_bool("AUTO_TRADE_DEMO", not AUTO_TRADE_REAL)
AUTO_TRADE = AUTO_TRADE_DEMO or AUTO_TRADE_REAL
ACCOUNT_MODE_LABEL = "REAL" if AUTO_TRADE_REAL else ("PRACTICE" if AUTO_TRADE_DEMO else "SIGNAL-ONLY")
MIN_CONFIDENCE = 60.0  # strategy points, 0-100; change via Telegram /confidence
MIN_PAYOUT = env_float("MIN_PAYOUT", 0.80)  # used only when REQUIRE_PAYOUT=true
REQUIRE_PAYOUT = env_bool("REQUIRE_PAYOUT", False)
REQUIRE_ASSET_AVAILABILITY = True  # binary contract must be confirmed open before order
PREPARE_SECONDS = env_int("PREPARE_SECONDS", 60)
# No bot-side stake cap: Telegram /stake accepts any positive finite amount.
# The broker may enforce its own minimum/maximum and reject an amount.
MAX_STAKE_AMOUNT = 0.0
STAKE_AMOUNT = max(0.01, env_float("STAKE_AMOUNT", 1.0))
EXPIRY_RAW = os.getenv("EXPIRY_MINUTES", "auto").strip().lower()

MAX_OPEN_TRADES = env_int("MAX_OPEN_TRADES", 1)
MAX_TRADES_PER_DAY = env_int("MAX_TRADES_PER_DAY", 3)
MAX_LOSSES_PER_DAY = env_int("MAX_LOSSES_PER_DAY", 2)
LOSS_COOLDOWN_SECONDS = env_int("LOSS_COOLDOWN_SECONDS", 900)
TRADE_COOLDOWN_SECONDS = env_int("TRADE_COOLDOWN_SECONDS", 300)
COOLDOWN_SECONDS = env_int("COOLDOWN_SECONDS", 900)

SCAN_INTERVAL = env_float("SCAN_INTERVAL_SECONDS", 20.0)
REQUEST_DELAY = env_float("REQUEST_DELAY_SECONDS", 0.3)
CONFIRM_SCANS = env_int("CONFIRM_SCANS", 2)
CONFIRM_GAP_SECONDS = env_int("CONFIRM_GAP_SECONDS", 45)
MIN_SECONDS_BETWEEN_SIGNALS = env_int("MIN_SECONDS_BETWEEN_SIGNALS", 300)

ADX_MIN = env_float("ADX_MIN", 20.0)
MAX_DISTANCE_ATR = env_float("MAX_DISTANCE_ATR", 1.5)
SESSION_FILTER = env_bool("SESSION_FILTER", True)
SESSION_START_UTC = env_int("SESSION_START_UTC", 6)
SESSION_END_UTC = env_int("SESSION_END_UTC", 20)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

SIGNAL_LOG_FILE = os.getenv("SIGNAL_LOG_FILE", "signals.jsonl")
TRADE_LOG_FILE = os.getenv("TRADE_LOG_FILE", "trades.jsonl")
PORT = env_int("PORT", 10000)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

DEFAULT_PAIRS = ["EURUSD", "GBPUSD", "USDJPY"]
IQ_PAIRS_RAW = os.getenv("IQ_PAIRS", ",".join(DEFAULT_PAIRS)).strip()
TIMEFRAMES = [
    int(x) for x in os.getenv("TIMEFRAMES", "60,300,900,3600").split(",") if x.strip().isdigit()
]
if not TIMEFRAMES:
    TIMEFRAMES = [60, 300, 900, 3600]
# Always keep 1m and 2m scanning enabled, even if the host env lists longer intervals.
TIMEFRAMES = list(dict.fromkeys(TIMEFRAMES))
for required_tf in (60, 120):
    if required_tf not in TIMEFRAMES:
        TIMEFRAMES.append(required_tf)
TIMEFRAMES.sort()
MAX_PAIRS = env_int("MAX_PAIRS", 0)
INCLUDE_OTC = env_bool("INCLUDE_OTC", False)

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("optionsbot")

START_TIME = time.time()
stop_event = threading.Event()
api_lock = threading.RLock()
state_lock = threading.RLock()
file_lock = threading.Lock()

api = None
iq_connected = False
current_stake = STAKE_AMOUNT
current_min_confidence = MIN_CONFIDENCE
pending_signal = None       # only ONE pending setup at a time
open_trades = {}            # order_id -> trade
cooldowns = {}              # key -> epoch
candidates = {}             # key -> confirmation state
trade_records = []          # closed trades
last_signal_at = 0.0
cooldown_until = 0.0
telegram_offset = None
day_stop_notified = ""

_init_cache = {"ts": 0.0, "data": None, "failed_ts": 0.0}
_active_ids_by_symbol = {}
_pairs_cache = {"ts": 0.0, "pairs": []}
_trend_cache = {}
last_scan_info = {"checked": 0, "setups": 0, "no_setup": 0, "valid": 0, "best": "none", "at": "never"}
last_init_summary = {"state": "not_requested"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def today_key():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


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
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("event") == "closed":
                    trade_records.append(row)
        log.info("Loaded %d closed trade records", len(trade_records))
    except Exception as exc:
        log.warning("Could not load history: %s", exc)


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
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": True},
            timeout=15,
        )
        return response.status_code == 200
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
# Broker connection (IQ Option adapter)
# ---------------------------------------------------------------------------
def connect_iq():
    global api, iq_connected
    if IQ_Option is None:
        raise RuntimeError("iqoption package is not installed")
    log.info("Connecting to IQ Option with certificate verification enabled...")
    enable_verified_tls()
    client = IQ_Option(IQ_EMAIL, IQ_PASSWORD)
    check, reason = client.connect()
    if not check:
        raise RuntimeError(f"IQ Option login failed: {reason}")
    client.change_balance(IQ_BALANCE)
    with api_lock:
        api = client
    iq_connected = True
    log.info("IQ Option connected. Balance: %s", IQ_BALANCE)


def ensure_connection():
    global iq_connected
    try:
        with api_lock:
            healthy = api is not None and api.check_connect()
        iq_connected = bool(healthy)
        return iq_connected
    except Exception:
        iq_connected = False
        return False


def reconnect_loop():
    delay = 5
    while not stop_event.is_set():
        if ensure_connection():
            return True
        log.warning("Disconnected. Reconnecting in %ss...", delay)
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
# Market data and indicators
# ---------------------------------------------------------------------------
def fetch_candles(asset, timeframe, count=260):
    """Closed candles oldest->newest. Maps IQ max/min to high/low."""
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
    deduped, seen = [], set()
    for candle in candles:
        if candle["t"] not in seen:
            seen.add(candle["t"])
            deduped.append(candle)
    now = time.time()
    return [c for c in deduped if c["t"] + timeframe <= now + 1]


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
    gains = losses = 0.0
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


def atr(highs, lows, closes, period=14):
    if len(closes) < period + 1:
        return 0.0
    values = []
    for i in range(1, len(closes)):
        values.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))
    return sum(values[-period:]) / period


def adx_style(highs, lows, closes, period=14):
    """Wilder-style ADX. Used as a trend-strength gate, not a signal by itself."""
    if len(closes) < period * 2 + 2:
        return 0.0
    plus_dm, minus_dm, tr = [0.0], [0.0], [0.0]
    for i in range(1, len(closes)):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        tr.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))

    def smooth(values):
        out = [None] * len(values)
        out[period] = sum(values[1:period + 1])
        for i in range(period + 1, len(values)):
            out[i] = out[i - 1] - out[i - 1] / period + values[i]
        return out

    tr_s, plus_s, minus_s = smooth(tr), smooth(plus_dm), smooth(minus_dm)
    dx = [0.0] * len(closes)
    for i in range(period, len(closes)):
        if not tr_s[i]:
            continue
        pdi = 100.0 * plus_s[i] / tr_s[i]
        mdi = 100.0 * minus_s[i] / tr_s[i]
        dx[i] = 100.0 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0

    start = period * 2
    if len(dx) <= start:
        return 0.0
    value = sum(dx[period + 1:start + 1]) / period
    for i in range(start + 1, len(dx)):
        value = (value * (period - 1) + dx[i]) / period
    return value


def candle_trigger(candles, direction):
    last, prev = candles[-1], candles[-2]
    body = abs(last["close"] - last["open"])
    full = max(last["high"] - last["low"], 1e-12)
    upper = last["high"] - max(last["close"], last["open"])
    lower = min(last["close"], last["open"]) - last["low"]

    if direction == "call":
        engulfing = (
            last["close"] > last["open"]
            and prev["close"] < prev["open"]
            and last["close"] >= prev["open"]
            and last["open"] <= prev["close"]
        )
        pin = lower >= 2 * body and last["close"] > last["open"] and lower / full >= 0.5
    else:
        engulfing = (
            last["close"] < last["open"]
            and prev["close"] > prev["open"]
            and last["close"] <= prev["open"]
            and last["open"] >= prev["close"]
        )
        pin = upper >= 2 * body and last["close"] < last["open"] and upper / full >= 0.5
    return engulfing or pin


def compute_trend(asset, timeframe):
    candles = fetch_candles(asset, timeframe, 120)
    if len(candles) < 60:
        return "flat"
    closes = [c["close"] for c in candles]
    e21, e50 = ema(closes, 21), ema(closes, 50)
    if None in (e21, e50):
        return "flat"
    if e21 > e50 and closes[-1] > e50:
        return "bull"
    if e21 < e50 and closes[-1] < e50:
        return "bear"
    return "flat"


def trend_cached(asset, timeframe):
    key = (asset, timeframe)
    hit = _trend_cache.get(key)
    if hit and time.time() - hit[0] < 45:
        return hit[1]
    trend = compute_trend(asset, timeframe)
    _trend_cache[key] = (time.time(), trend)
    return trend


def higher_timeframe(timeframe):
    return next((tf for tf in (60, 300, 900, 3600) if tf > timeframe), 3600)


# ---------------------------------------------------------------------------
# Broker approval checks: availability and payout
# ---------------------------------------------------------------------------
def binary_init_summary(data):
    """Safe, compact visibility into the broker payload without logging it raw."""
    summary = {"root_keys": list(data.keys())[:20], "sections": {}}
    requested = (
        [p.strip().upper() for p in IQ_PAIRS_RAW.split(",") if p.strip()]
        if IQ_PAIRS_RAW.upper() != "ALL" else list(DEFAULT_PAIRS)
    )
    for kind in ("binary", "turbo"):
        section = data.get(kind)
        actives = section.get("actives") if isinstance(section, dict) else None
        actives = actives if isinstance(actives, dict) else {}
        names = [active_name(a) for a in actives.values() if isinstance(a, dict)]
        matching = {}
        for asset in requested:
            records = [a for a in actives.values()
                       if isinstance(a, dict) and active_name(a) == asset]
            matching[asset] = [{
                "broker_name": broker_active_name(a),
                "active_id": next((str(active_id) for active_id, row in actives.items() if row is a), None),
                "enabled": a.get("enabled"),
                "suspended": a.get("is_suspended"),
                "commission": (((a.get("option") or {}).get("profit") or {}).get("commission")),
                "fields": list(a.keys())[:16],
            } for a in records[:3]]
        summary["sections"][kind] = {
            "active_count": len(actives),
            "sample_names": names[:12],
            "requested_matches": matching,
        }
    return summary


def get_binary_init():
    """Binary/turbo init data, avoiding the digital endpoint that can hang."""
    global last_init_summary
    now = time.time()
    if _init_cache["data"] is not None and now - _init_cache["ts"] < 60:
        return _init_cache["data"]
    if now - _init_cache["failed_ts"] < 60:
        return None
    try:
        with api_lock:
            if api is None:
                raise RuntimeError("Not connected")
            data = api.get_all_init_v2()
    except Exception as exc:
        last_init_summary = {"state": "exception", "error": str(exc)[:240]}
        log.warning("Binary init lookup failed: %s", exc)
        _init_cache["failed_ts"] = now
        return None
    if isinstance(data, dict):
        # v2 usually returns the direct payload; tolerate wrapped responses too.
        if isinstance(data.get("result"), dict):
            data = data["result"]
        elif isinstance(data.get("msg"), dict):
            data = data["msg"]
        if not all(isinstance(data.get(kind), dict) for kind in ("binary", "turbo")):
            last_init_summary = {"state": "unexpected_shape", "root_keys": list(data)[:20]}
            log.warning("Binary init payload missing binary/turbo sections; keys=%s", list(data)[:12])
            _init_cache["failed_ts"] = now
            return None
        registered = register_active_aliases(data) or {}
        last_init_summary = {
            "state": "received",
            **binary_init_summary(data),
            "registered_alias_count": len(registered),
            "registered_sample": dict(list(registered.items())[:12]),
        }
        log.info("Binary init received: %s", json.dumps(last_init_summary, separators=(",", ":")))
        _init_cache["data"] = data
        _init_cache["ts"] = now
        return data
    last_init_summary = {"state": "empty_or_timeout", "returned_type": type(data).__name__}
    log.warning("Binary init lookup returned no data (type=%s)", type(data).__name__)
    _init_cache["failed_ts"] = now
    return None


def iter_actives(data, kinds):
    for kind in kinds:
        actives = (data.get(kind) or {}).get("actives") or {}
        if isinstance(actives, dict):
            for active in actives.values():
                if isinstance(active, dict):
                    yield kind, active


def broker_active_name(active):
    """Exact symbol label supplied by IQ Option, without any namespace prefix."""
    return str(active.get("name", "")).split(".")[-1].strip()


def active_name(active):
    """Logical pair alias. New IQ Option initialization labels forex as EURUSD-op."""
    name = broker_active_name(active)
    return name[:-3] if name.lower().endswith("-op") else name


def register_active_aliases(data):
    """Map broker active IDs to exact and logical names for candles and orders."""
    if IQ_CONSTANTS is None or not isinstance(getattr(IQ_CONSTANTS, "ACTIVES", None), dict):
        return
    registered = {}
    for kind in ("binary", "turbo"):
        section = data.get(kind) or {}
        actives = section.get("actives") or {}
        if not isinstance(actives, dict):
            continue
        for active_id, active in actives.items():
            if not isinstance(active, dict):
                continue
            exact = broker_active_name(active)
            logical = active_name(active)
            try:
                numeric_id = int(active_id)
            except (TypeError, ValueError):
                continue
            if not exact or not active.get("enabled") or active.get("is_suspended"):
                continue
            IQ_CONSTANTS.ACTIVES[exact] = numeric_id
            # Use the ID from the actual broker initialization for configured
            # aliases, rather than the library's possibly stale legacy table.
            IQ_CONSTANTS.ACTIVES[logical] = numeric_id
            registered[logical] = {"broker_name": exact, "active_id": numeric_id, "kind": kind}
    _active_ids_by_symbol.update(registered)
    return registered


def is_asset_available(asset):
    """Check the Binary/Turbo family availability; fail closed if init is unknown."""
    data = get_binary_init()
    if not data:
        return False
    for _kind, active in iter_actives(data, ("binary", "turbo")):
        if active_name(active) == asset and active.get("enabled") and not active.get("is_suspended"):
            return True
    return False


def get_payout(asset):
    # Return Binary/Turbo family payout fraction, or None if unknown.
    data = get_binary_init()
    if not data:
        return None
    values = []
    for _kind, active in iter_actives(data, ("binary", "turbo")):
        if active_name(active) != asset:
            continue
        commission = ((active.get("option") or {}).get("profit") or {}).get("commission")
        if isinstance(commission, (int, float)):
            values.append((100.0 - commission) / 100.0)
    return max(values) if values else None


def session_open():
    if not SESSION_FILTER:
        return True
    hour = datetime.now(timezone.utc).hour
    if SESSION_START_UTC <= SESSION_END_UTC:
        return SESSION_START_UTC <= hour < SESSION_END_UTC
    return hour >= SESSION_START_UTC or hour < SESSION_END_UTC


# ---------------------------------------------------------------------------
# Risk limits
# ---------------------------------------------------------------------------
def today_stats():
    today = today_key()
    with state_lock:
        closed_today = [r for r in trade_records if str(r.get("opened_at", "")).startswith(today)]
        open_today = [t for t in open_trades.values() if str(t.get("opened_at", "")).startswith(today)]
    return {
        "trades": len(closed_today) + len(open_today),
        "losses": sum(1 for r in closed_today if r.get("outcome") == "loss"),
        "profit": round(sum(float(r.get("profit") or 0) for r in closed_today), 2),
    }


def risk_status():
    stats = today_stats()
    if MAX_TRADES_PER_DAY > 0 and stats["trades"] >= MAX_TRADES_PER_DAY:
        return False, f"daily trade limit reached ({stats['trades']}/{MAX_TRADES_PER_DAY})"
    if MAX_LOSSES_PER_DAY > 0 and stats["losses"] >= MAX_LOSSES_PER_DAY:
        return False, f"daily loss limit reached ({stats['losses']}/{MAX_LOSSES_PER_DAY})"
    if time.time() < cooldown_until:
        return False, f"cooldown active for {int(cooldown_until - time.time())}s"
    return True, "ok"


def notify_day_stop_once(reason):
    global day_stop_notified
    key = today_key()
    if day_stop_notified != key:
        day_stop_notified = key
        tg_send(f"🛑 TRADING PAUSED FOR TODAY\n{reason}\nNo more entries until tomorrow (UTC).")


# ---------------------------------------------------------------------------
# Analysis: score + hard gate
# ---------------------------------------------------------------------------
def analyze(asset, timeframe, check_broker=True):
    candles = fetch_candles(asset, timeframe, 260)
    if len(candles) < 210:
        return None

    closes = [c["close"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    e9, e21, e50 = ema(closes, 9), ema(closes, 21), ema(closes, 50)
    if None in (e9, e21, e50):
        return None

    close = closes[-1]
    r = rsi(closes, 14)
    r_prev = rsi(closes[:-1], 14) if len(closes) > 20 else r
    atr_value = atr(highs, lows, closes, 14)
    adx_value = adx_style(highs, lows, closes, 14)
    htf = higher_timeframe(timeframe)
    htf_trend = trend_cached(asset, htf)

    if e9 > e21 > e50 and close > e50:
        direction = "call"
    elif e9 < e21 < e50 and close < e50:
        direction = "put"
    else:
        return None

    score = 0
    rules = []

    def rule(rule_id, passed, points, detail, partial_points=0):
        nonlocal score
        rules.append({"id": rule_id, "pass": bool(passed), "detail": detail})
        score += points if passed else partial_points

    stack_ok = (e9 > e21 > e50) if direction == "call" else (e9 < e21 < e50)
    rule("ema_structure", stack_ok, 25, f"EMA9={e9:.5f} EMA21={e21:.5f} EMA50={e50:.5f}")

    htf_ok = (htf_trend == "bull") if direction == "call" else (htf_trend == "bear")
    rule("higher_timeframe", htf_ok, 20, f"{fmt_tf(htf)} trend={htf_trend}")

    adx_points = 15 if adx_value >= 25 else 10 if adx_value >= ADX_MIN else 0
    rule("trend_strength", adx_value >= ADX_MIN, adx_points, f"ADX={adx_value:.1f}")

    if direction == "call":
        rsi_ok = 50 <= r <= 68 and r > r_prev
        rsi_soft = 50 < r < 72
    else:
        rsi_ok = 32 <= r <= 50 and r < r_prev
        rsi_soft = 28 < r < 50
    rule("rsi_momentum", rsi_ok, 15, f"RSI={r:.1f} prev={r_prev:.1f}", partial_points=8 if rsi_soft else 0)

    last = candles[-1]
    if direction == "call":
        pullback = last["low"] <= e21 + 0.25 * atr_value and close > e21
    else:
        pullback = last["high"] >= e21 - 0.25 * atr_value and close < e21
    trigger = candle_trigger(candles, direction)
    rule(
        "pullback_trigger",
        pullback and trigger,
        15,
        f"pullback={pullback} trigger={trigger}",
        partial_points=8 if pullback else 0,
    )

    distance = abs(close - e21)
    not_extended = atr_value > 0 and distance <= MAX_DISTANCE_ATR * atr_value
    rule(
        "not_extended",
        not_extended,
        10 if distance <= atr_value else 5 if not_extended else 0,
        f"distance={distance / atr_value:.2f} ATR" if atr_value else "ATR unavailable",
    )

    score = min(score, 100)
    # MIN_CONFIDENCE is the strategy-score gate. Broker availability is a
    # separate mandatory condition for every binary order.
    valid = score >= current_min_confidence

    payout = get_payout(asset)
    if REQUIRE_PAYOUT:
        if payout is not None:
            payout_ok = payout >= MIN_PAYOUT
            rules.append({"id": "payout", "pass": payout_ok, "detail": f"{payout * 100:.0f}%"})
            valid = valid and payout_ok
        else:
            rules.append({"id": "payout", "pass": False, "detail": "unavailable (required)"})
            valid = False
    else:
        payout_text = f"observed {payout * 100:.0f}%" if payout is not None else "unknown"
        rules.append({"id": "payout", "pass": True, "detail": f"bypassed; {payout_text}"})

    if check_broker:
        available = is_asset_available(asset)
        rules.append({"id": "broker_open", "pass": available, "detail": IQ_PRODUCT})
        valid = valid and available

        sess = session_open()
        rules.append({"id": "session", "pass": sess, "detail": f"UTC hour {datetime.now(timezone.utc).hour}"})
        valid = valid and sess

        risk_ok, risk_reason = risk_status()
        rules.append({"id": "risk_limits", "pass": risk_ok, "detail": risk_reason})
        valid = valid and risk_ok

    return {
        "asset": asset,
        "timeframe": timeframe,
        "direction": direction,
        "score": round(score, 1),
        "valid": bool(valid),
        "price": close,
        "rsi": round(r, 1),
        "adx": round(adx_value, 1),
        "atr": atr_value,
        "payout": payout,
        "rules": rules,
        "reasons": [r["id"] for r in rules if r["pass"]],
        "failed": [f"{r['id']} ({r['detail']})" for r in rules if not r["pass"]],
        "expiry_minutes": pick_expiry(timeframe),
    }


def pick_expiry(timeframe):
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
# Order execution and result tracking
# ---------------------------------------------------------------------------
def place_order(asset, direction, stake, expiry_minutes):
    # The installed IQ Option wrapper routes 1-5 minute expiries through its
    # Turbo option type, and longer expiries through Binary. Both are the
    # Binary-family path in this bot; Blitz and Digital are not used here.
    with api_lock:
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
    candidates_closed = []
    if isinstance(data, dict):
        closed = data.get("option-closed")
        if isinstance(closed, dict):
            candidates_closed = [closed]
        elif isinstance(closed, list):
            candidates_closed = closed
    for item in candidates_closed:
        if str(item.get("id")) == str(order_id):
            parsed = parse_closed_item(item, stake)
            if parsed:
                return parsed
    if len(candidates_closed) == 1:
        parsed = parse_closed_item(candidates_closed[0], stake)
        if parsed:
            return parsed
    try:
        with api_lock:
            info = api.get_betinfo(order_id)
        if isinstance(info, dict):
            node = info.get("result") if isinstance(info.get("result"), dict) else info
            return parse_closed_item(node, stake)
    except Exception:
        pass
    return None


def finalize_trade(trade, result):
    global cooldown_until
    with state_lock:
        open_trades.pop(str(trade["order_id"]), None)

    outcome = result["outcome"] if result else "unknown"
    profit = result["profit"] if result else None
    record = {
        "event": "closed",
        "trade_id": trade["trade_id"],
        "order_id": trade["order_id"],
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
        tg_send(f"✅ WIN | {label}\nProfit: +${profit:.2f}")
    elif outcome == "loss":
        cooldown_until = time.time() + LOSS_COOLDOWN_SECONDS
        tg_send(
            f"❌ LOSS | {label}\nResult: -${abs(profit):.2f}\n"
            f"Cooldown: {LOSS_COOLDOWN_SECONDS // 60} min. No recovery/martingale trades."
        )
    elif outcome == "tie":
        tg_send(f"➖ TIE | {label}\nStake returned.")
    else:
        tg_send(f"⚠️ RESULT UNCONFIRMED | {label}\nNot counted as a win or loss.")


def track_trade(trade):
    if stop_event.wait(trade["expiry_minutes"] * 60 + 8):
        return
    deadline = time.time() + 180
    result = None
    while time.time() < deadline and not stop_event.is_set():
        try:
            result = get_binary_result(trade["order_id"], trade["stake"])
        except Exception as exc:
            log.warning("Result poll error: %s", exc)
        if result:
            break
        stop_event.wait(5)
    finalize_trade(trade, result)


def execute_trade(setup):
    global cooldown_until
    with state_lock:
        stake_amount = current_stake
    trade_id = new_trade_id()
    try:
        check, order_id = place_order(
            setup["asset"], setup["direction"], stake_amount, setup["expiry_minutes"]
        )
    except Exception as exc:
        check, order_id = False, str(exc)

    if not check:
        reason = str(order_id)
        log.warning("Order rejected %s: %s", setup["asset"], reason)
        append_jsonl(TRADE_LOG_FILE, {
            "event": "rejected",
            "trade_id": trade_id,
            "time": utc_now(),
            "asset": setup["asset"],
            "direction": setup["direction"],
            "score": setup["score"],
            "stake": stake_amount,
            "reason": reason,
        })
        cooldowns[f"{setup['asset']}:{setup['timeframe']}"] = time.time() + COOLDOWN_SECONDS
        cooldown_until = time.time() + TRADE_COOLDOWN_SECONDS
        tg_send(
            f"⏭ ORDER NOT PLACED | {setup['asset']} {setup['direction'].upper()}\n"
            f"Broker: {reason[:250]}\nCooldown started; no blind retry. Not a strategy loss."
        )
        return False

    trade = {
        "trade_id": trade_id,
        "order_id": order_id,
        "asset": setup["asset"],
        "direction": setup["direction"],
        "timeframe": setup["timeframe"],
        "score": setup["score"],
        "stake": stake_amount,
        "expiry_minutes": setup["expiry_minutes"],
        "opened_at": utc_now(),
    }
    with state_lock:
        open_trades[str(order_id)] = trade
    append_jsonl(TRADE_LOG_FILE, {"event": "opened", **trade})
    cooldown_until = time.time() + TRADE_COOLDOWN_SECONDS

    tg_send(
        f"🤖 TRADE PLACED | {ACCOUNT_MODE_LABEL}\n"
        f"{setup['asset']} {setup['direction'].upper()} | {fmt_tf(setup['timeframe'])}\n"
        f"Stake: ${stake_amount:.2f} | Expiry: {setup['expiry_minutes']}m\n"
        f"Score: {setup['score']}/100 | Order: {order_id}\n"
        f"Balance: {IQ_BALANCE} ({ACCOUNT_MODE_LABEL})"
    )
    threading.Thread(target=track_trade, args=(trade,), daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# Pipeline: confirm -> prepare -> recheck -> execute
# ---------------------------------------------------------------------------
def has_open_asset(asset):
    with state_lock:
        return any(t["asset"] == asset for t in open_trades.values())


def create_pending(setup):
    global pending_signal, last_signal_at
    entry_at = time.time() + PREPARE_SECONDS
    pending_signal = {**setup, "entry_at": entry_at}
    last_signal_at = time.time()

    append_jsonl(SIGNAL_LOG_FILE, {
        "event": "prepared",
        "time": utc_now(),
        "entry_at": datetime.fromtimestamp(entry_at, timezone.utc).strftime("%H:%M:%S UTC"),
        **setup,
    })

    arrow = "🔼 CALL" if setup["direction"] == "call" else "🔽 PUT"
    payout_text = f"{setup['payout'] * 100:.0f}%" if setup.get("payout") else "n/a"
    tg_send(
        f"📡 A+ SETUP CONFIRMED\n"
        f"{setup['asset']} | {arrow} | {fmt_tf(setup['timeframe'])}\n"
        f"Score: {setup['score']}/100 | Payout: {payout_text}\n"
        f"Entry in {PREPARE_SECONDS}s at "
        f"{datetime.fromtimestamp(entry_at, timezone.utc).strftime('%H:%M:%S UTC')}\n"
        f"Expiry: {setup['expiry_minutes']}m\n"
        f"Passed: {', '.join(setup['reasons'])}\n"
        f"Trade only if the entry recheck still passes."
    )


def process_pending():
    global pending_signal
    with state_lock:
        pending = pending_signal
    if not pending or time.time() < pending["entry_at"]:
        return

    with state_lock:
        pending_signal = None
    key = f"{pending['asset']}:{pending['timeframe']}"
    cooldowns[key] = time.time() + COOLDOWN_SECONDS
    label = f"{pending['asset']} {pending['direction'].upper()}"

    try:
        fresh = analyze(pending["asset"], pending["timeframe"], check_broker=True)
    except Exception as exc:
        log.warning("Entry recheck failed: %s", exc)
        fresh = None

    if not fresh or fresh["direction"] != pending["direction"] or not fresh["valid"]:
        failed = fresh["failed"][:4] if fresh else ["no fresh data"]
        append_jsonl(SIGNAL_LOG_FILE, {
            "event": "cancelled",
            "time": utc_now(),
            "asset": pending["asset"],
            "direction": pending["direction"],
            "score": pending["score"],
            "failed": failed,
        })
        tg_send(f"❎ NO ENTRY | {label}\nRecheck failed: {', '.join(failed)}")
        return

    with state_lock:
        if len(open_trades) >= MAX_OPEN_TRADES:
            tg_send(f"⏭ SKIPPED | {label}\nMax open trades reached.")
            return
    risk_ok, reason = risk_status()
    if not risk_ok:
        notify_day_stop_once(reason)
        return

    if AUTO_TRADE:
        execute_trade(fresh)
    else:
        tg_send(f"🟢 ENTRY NOW (signal-only)\n{label}\nExpiry: {fresh['expiry_minutes']}m")


def scan_once():
    global candidates, last_scan_info
    pairs = get_pairs()
    log.info("Scanning %d pairs x %d timeframes", len(pairs), len(TIMEFRAMES))
    valid_seen = set()
    checked = setup_count = valid_count = 0
    best = None

    for asset in pairs:
        if stop_event.is_set():
            return
        for timeframe in TIMEFRAMES:
            if stop_event.is_set():
                return
            key = f"{asset}:{timeframe}"
            if cooldowns.get(key, 0) > time.time():
                continue
            if has_open_asset(asset):
                continue
            try:
                setup = analyze(asset, timeframe, check_broker=True)
            except Exception as exc:
                log.warning("Analysis error %s %s: %s", asset, timeframe, exc)
                stop_event.wait(1)
                continue

            checked += 1
            if setup:
                setup_count += 1
                if best is None or setup["score"] > best["score"]:
                    best = setup
                if setup["valid"]:
                    valid_count += 1
                    log.info(
                        "VALID %s %s %s score=%.0f payout=%s",
                        asset, fmt_tf(timeframe), setup["direction"],
                        setup["score"], setup.get("payout"),
                    )
                else:
                    log.info(
                        "SETUP %s %s %s score=%.0f blocked=%s",
                        asset, fmt_tf(timeframe), setup["direction"],
                        setup["score"], "; ".join(setup["failed"][:3]) or "score",
                    )
            else:
                log.debug("NO DIRECTION %s %s", asset, fmt_tf(timeframe))

            if setup and setup["valid"]:
                valid_seen.add(key)
                now = time.time()
                state = candidates.get(key)
                if state is None:
                    candidates[key] = {"count": 1, "last_seen": now, "setup": setup}
                    log.info("Candidate %s %s (1/%d)", key, setup["direction"], CONFIRM_SCANS)
                elif now - state["last_seen"] >= CONFIRM_GAP_SECONDS:
                    state["count"] += 1
                    state["last_seen"] = now
                    state["setup"] = setup
                    log.info("Candidate %s confirmed %d/%d", key, state["count"], CONFIRM_SCANS)
                    if state["count"] >= CONFIRM_SCANS:
                        with state_lock:
                            busy = pending_signal is not None
                        if not busy and now - last_signal_at >= MIN_SECONDS_BETWEEN_SIGNALS:
                            create_pending(setup)
                            candidates.pop(key, None)
                        elif busy:
                            log.info("Setup ready but another setup is pending")
            stop_event.wait(REQUEST_DELAY)

    # Drop candidates that stopped qualifying.
    for key in list(candidates):
        if key not in valid_seen:
            candidates.pop(key, None)

    best_text = "none"
    if best:
        best_text = (
            f"{best['asset']} {best['direction']} {best['score']:.0f} "
            f"({', '.join(best['failed'][:2]) or 'valid'})"
        )
    last_scan_info = {
        "checked": checked,
        "setups": setup_count,
        "no_setup": checked - setup_count,
        "valid": valid_count,
        "best": best_text,
        "at": utc_now(),
    }


def scanner_loop():
    while not stop_event.is_set():
        try:
            if ensure_connection():
                scan_once()
            else:
                reconnect_loop()
        except Exception as exc:
            log.exception("Scanner error: %s", exc)
        stop_event.wait(SCAN_INTERVAL)


# ---------------------------------------------------------------------------
# Stats / learning
# ---------------------------------------------------------------------------
def compute_stats():
    with state_lock:
        records = list(trade_records)
    closed = [r for r in records if r.get("outcome") in ("win", "loss", "tie")]
    wins = [r for r in closed if r["outcome"] == "win"]
    losses = [r for r in closed if r["outcome"] == "loss"]
    decided = len(wins) + len(losses)
    gross_win = sum(float(r.get("profit") or 0) for r in wins)
    gross_loss = abs(sum(float(r.get("profit") or 0) for r in losses))
    net = sum(float(r.get("profit") or 0) for r in closed)
    return {
        "closed": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "ties": len(closed) - decided,
        "win_rate": round(100.0 * len(wins) / decided, 1) if decided else None,
        "net_profit": round(net, 2),
        "expectancy": round(net / decided, 3) if decided else None,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
    }


def stats_text():
    stats = compute_stats()
    today = today_stats()
    if not stats["closed"]:
        return (
            "📊 No closed trades recorded yet.\n"
            f"Today: {today['trades']} trades, {today['losses']} losses.\n"
            "Let the strict gate collect evidence before changing anything."
        )
    return (
        f"📊 MEASURED {ACCOUNT_MODE_LABEL} RESULTS\n"
        f"Closed: {stats['closed']} | W {stats['wins']} / L {stats['losses']} / T {stats['ties']}\n"
        f"Win rate: {stats['win_rate']}%\n"
        f"Net: ${stats['net_profit']:.2f} | Expectancy: ${stats['expectancy']}/trade\n"
        f"Profit factor: {stats['profit_factor']}\n"
        f"Today: {today['trades']} trades, {today['losses']} losses, ${today['profit']}\n"
        "Score is not a win probability; these are the real outcomes."
    )


def status_text():
    with state_lock:
        pending = pending_signal is not None
        open_count = len(open_trades)
        stake_snapshot = current_stake
        confidence_snapshot = current_min_confidence
    risk_ok, reason = risk_status()
    return (
        f"🤖 BOT STATUS\n"
        f"Broker: {BROKER} | Product: {IQ_PRODUCT}\n"
        f"IQ connected: {iq_connected} | Balance: {IQ_BALANCE}\n"
        f"Mode: {ACCOUNT_MODE_LABEL} | Auto trade: {AUTO_TRADE} | Min score: {confidence_snapshot:.1f}/100\n"
        f"Stake: ${stake_snapshot:.2f} USD | cap: "
        f"${MAX_STAKE_AMOUNT:.2f} (0=uncapped)\n"
        f"Require payout/asset: {REQUIRE_PAYOUT}/{REQUIRE_ASSET_AVAILABILITY}\n"
        f"Min payout: {MIN_PAYOUT * 100:.0f}% | Prep: {PREPARE_SECONDS}s\n"
        f"Pairs: {len(get_pairs())} | TF: {','.join(fmt_tf(t) for t in TIMEFRAMES)}\n"
        f"Pending: {pending} | Open: {open_count}\n"
        f"Scan: checked={last_scan_info['checked']} setups={last_scan_info['setups']} "
        f"no-direction/data={last_scan_info['no_setup']} valid={last_scan_info['valid']}\n"
        f"Best: {last_scan_info['best']}\n"
        f"Binary init: {'ready' if _init_cache['data'] is not None else 'not verified'}\n"
        f"Risk: {'OK' if risk_ok else reason}\n"
        f"Uptime: {int((time.time() - START_TIME) // 60)} min"
    )


def manual_signal():
    tg_send("🔎 Scanning for the strongest setup...")
    best = None
    for asset in get_pairs():
        for timeframe in TIMEFRAMES:
            try:
                setup = analyze(asset, timeframe, check_broker=False)
            except Exception:
                continue
            if setup and (best is None or setup["score"] > best["score"]):
                best = setup
            stop_event.wait(REQUEST_DELAY)
    if not best:
        tg_send("No readable setup right now.")
        return
    arrow = "🔼 CALL" if best["direction"] == "call" else "🔽 PUT"
    failed = ", ".join(best["failed"][:5]) or "none"
    tg_send(
        f"📌 MANUAL ANALYSIS\n{best['asset']} | {arrow} | {fmt_tf(best['timeframe'])}\n"
        f"Score: {best['score']}/100 | Valid: {best['valid']}\n"
        f"Failed: {failed}\n"
        "Manual only; no auto-trade."
    )


def handle_command(text):
    global current_stake, current_min_confidence
    command = text.split()[0].lower().split("@")[0]
    if command in ("/start", "/help"):
        tg_send(
            "Commands:\n/status - config and risk state\n/stats - measured results\n"
            "/signal - best setup now (manual only)\n"
            "/stake - show current stake\n/stake <USD> - set stake for future trades\n"
            "/confidence - show score threshold\n/confidence <0-100> - set threshold now\n"
            "/stake reset - restore STAKE_AMOUNT\n/help - this message"
        )
    elif command == "/confidence":
        if not TELEGRAM_CHAT_ID:
            tg_send("Confidence changes disabled: set TELEGRAM_CHAT_ID to restrict commands to your chat.")
            return
        args = text.split()[1:]
        if not args:
            with state_lock:
                threshold = current_min_confidence
            tg_send(f"Current minimum strategy score: {threshold:g}/100.")
            return
        if len(args) != 1:
            tg_send("Usage: /confidence or /confidence <0-100>")
            return
        try:
            threshold = float(args[0])
        except ValueError:
            tg_send("Invalid threshold. Use a number from 0 to 100, e.g. /confidence 40")
            return
        if not math.isfinite(threshold) or not 0 <= threshold <= 100:
            tg_send("Threshold must be a finite number from 0 to 100.")
            return
        with state_lock:
            current_min_confidence = threshold
        log.info("Minimum strategy score changed by authorized Telegram command to %.1f", threshold)
        tg_send(f"Minimum strategy score set to {threshold:g}/100. This affects future scans; broker/account risk limits remain.")
    elif command == "/stake":
        if not TELEGRAM_CHAT_ID:
            tg_send("Stake changes disabled: set TELEGRAM_CHAT_ID to restrict commands to your chat.")
            return
        args = text.split()[1:]
        if not args:
            with state_lock:
                stake_snapshot = current_stake
            cap_text = f"maximum ${MAX_STAKE_AMOUNT:.2f}" if MAX_STAKE_AMOUNT > 0 else "no bot-side maximum (broker/account limits still apply)"
            tg_send(f"Current {ACCOUNT_MODE_LABEL} stake: ${stake_snapshot:.2f} USD ({cap_text}).")
            return
        if len(args) != 1:
            tg_send("Usage: /stake or /stake <USD amount> or /stake reset")
            return
        if args[0].lower() == "reset":
            with state_lock:
                current_stake = STAKE_AMOUNT
                stake_snapshot = current_stake
            tg_send(f"Stake reset to ${stake_snapshot:.2f} USD for future trades.")
            return
        try:
            requested = float(args[0].replace("$", ""))
        except ValueError:
            tg_send("Invalid amount. Example: /stake 2")
            return
        if not math.isfinite(requested) or requested <= 0:
            tg_send("Stake must be a positive finite USD amount.")
            return
        if MAX_STAKE_AMOUNT > 0 and requested > MAX_STAKE_AMOUNT:
            tg_send(f"Stake unchanged: maximum is ${MAX_STAKE_AMOUNT:.2f} USD.")
            return
        with state_lock:
            current_stake = requested
        log.info("Stake changed by authorized Telegram command to $%.2f", requested)
        tg_send(f"Stake set to ${requested:.2f} USD for future trades only. Open trades are unchanged.")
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
        log.warning("TELEGRAM_BOT_TOKEN not set; Telegram disabled")
        return
    while not stop_event.is_set():
        try:
            for update in tg_get_updates(telegram_offset):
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
# Health server and entry point
# ---------------------------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_payload(self, payload, status=200, content_type="application/json"):
        body = payload.encode("utf-8")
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
                    "broker": BROKER,
                    "iq_connected": iq_connected,
                    "balance": IQ_BALANCE,
                    "auto_trade_demo": AUTO_TRADE_DEMO,
                    "auto_trade_real": AUTO_TRADE_REAL,
                    "auto_trade": AUTO_TRADE,
                    "pending": pending_signal is not None,
                    "open_trades": len(open_trades),
                    "last_scan": last_scan_info,
                    "binary_init_cached": _init_cache["data"] is not None,
                    "binary_init_failed_at": _init_cache["failed_ts"] or None,
                    "binary_init_summary": last_init_summary,
                    "uptime_seconds": int(time.time() - START_TIME),
                }
            self.send_payload(json.dumps(payload))
        elif self.path.startswith("/stats"):
            self.send_payload(json.dumps(compute_stats()))
        else:
            self.send_payload(
                "Options bot running. See /health and /stats\n",
                content_type="text/plain",
            )


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("HEALTH: listening on 0.0.0.0:%d", PORT)


def get_pairs():
    if IQ_PAIRS_RAW.upper() != "ALL":
        return [p.strip().upper() for p in IQ_PAIRS_RAW.split(",") if p.strip()]
    if time.time() - _pairs_cache["ts"] > 300 or not _pairs_cache["pairs"]:
        try:
            data = get_binary_init() or {}
            pairs = set()
            for _kind, active in iter_actives(data, ("binary", "turbo")):
                name = active_name(active)
                if not re.fullmatch(r"[A-Z]{6}(-OTC)?", name):
                    continue
                if not INCLUDE_OTC and name.endswith("-OTC"):
                    continue
                if active.get("enabled") and not active.get("is_suspended"):
                    pairs.add(name)
            result = sorted(pairs)
            if MAX_PAIRS > 0:
                result = result[:MAX_PAIRS]
            _pairs_cache["pairs"] = result or list(DEFAULT_PAIRS)
        except Exception as exc:
            log.warning("Pair discovery failed: %s", exc)
            _pairs_cache["pairs"] = list(DEFAULT_PAIRS)
        _pairs_cache["ts"] = time.time()
    return _pairs_cache["pairs"]


def main():
    log.info(
        "CONFIG: BROKER=%s PRODUCT=%s BALANCE=%s MODE=%s AUTO_TRADE=%s MIN_SCORE=%s "
        "REQUIRE_PAYOUT=%s REQUIRE_ASSET=%s MIN_PAYOUT=%s PREP=%ss STAKE=%s "
        "STAKE_CAP=%s MAX_TRADES_DAY=%s MAX_LOSSES_DAY=%s",
        BROKER, IQ_PRODUCT, IQ_BALANCE, ACCOUNT_MODE_LABEL, AUTO_TRADE, MIN_CONFIDENCE,
        REQUIRE_PAYOUT, REQUIRE_ASSET_AVAILABILITY, MIN_PAYOUT, PREPARE_SECONDS,
        STAKE_AMOUNT, MAX_STAKE_AMOUNT, MAX_TRADES_PER_DAY, MAX_LOSSES_PER_DAY,
    )

    if BROKER != "iqoption":
        raise SystemExit(
            "Only BROKER=iqoption is implemented in this version. "
            "The broker layer is separated so Pocket Option can be added after IQ Option is stable."
        )
    if IQ_PRODUCT != "binary":
        raise SystemExit("This candidate supports Binary only")
    if not IQ_EMAIL or not IQ_PASSWORD:
        raise SystemExit("Missing IQ_EMAIL or IQ_PASSWORD")
    if AUTO_TRADE_DEMO and AUTO_TRADE_REAL:
        raise SystemExit("Set only one of AUTO_TRADE_DEMO or AUTO_TRADE_REAL to true.")
    if AUTO_TRADE_DEMO and IQ_BALANCE != "PRACTICE":
        raise SystemExit("AUTO_TRADE_DEMO=true requires IQ_BALANCE=PRACTICE.")
    if AUTO_TRADE_REAL and IQ_BALANCE != "REAL":
        raise SystemExit("AUTO_TRADE_REAL=true requires IQ_BALANCE=REAL.")

    load_history()
    start_health_server()

    while not stop_event.is_set():
        try:
            connect_iq()
            break
        except Exception as exc:
            log.error("Initial connection failed: %s", exc)
            stop_event.wait(10)
    if stop_event.is_set():
        return

    tg_send(
        f"🚀 Options bot started | {ACCOUNT_MODE_LABEL}\n"
        f"Balance: {IQ_BALANCE} | Product: {IQ_PRODUCT}\n"
        f"Gate: score {current_min_confidence:g}+ / 100 | Payout required={REQUIRE_PAYOUT} | Asset required={REQUIRE_ASSET_AVAILABILITY}\n"
        f"Stake: ${current_stake:.2f} USD | bot cap: {'none' if MAX_STAKE_AMOUNT == 0 else f'${MAX_STAKE_AMOUNT:.2f}'}\n"
        f"Limits: {MAX_TRADES_PER_DAY} trades/day, stop after {MAX_LOSSES_PER_DAY} losses\n"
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
