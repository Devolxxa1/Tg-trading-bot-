import json
import logging
import math
import os
import random
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

# IQ Option (legacy)
try:
    import iqoptionapi.constants as OP_code
    from iqoptionapi.stable_api import IQ_Option
except Exception:
    OP_code = None
    IQ_Option = None

# Pocket Option (BinaryOptionsToolsV2)
try:
    from BinaryOptionsToolsV2 import PocketOption
except Exception:
    try:
        from BinaryOptionsToolsV2.pocketoption import PocketOption
    except Exception:
        PocketOption = None

try:
    from BinaryOptionsToolsV2.pocketoption.tools.login import login as pocket_option_login
except Exception:
    pocket_option_login = None


def normalize_pocket_ssid(raw):
    """Convert browser auth / po_session cookie to BinaryOptionsToolsV2 SSID format.

    BinaryOptionsToolsV2 requires: 42["auth",{"session":"...","isDemo":1,"uid":123,...}]
    Newer web browsers emit "sessionToken" instead, which the library rejects.
    """
    text = (raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"^42\[['\"]?auth['\"]?\s*,", '42["auth",', text)

    payload = None
    if text.startswith('42["auth",'):
        try:
            arr = json.loads(text[2:])
            if isinstance(arr, list) and len(arr) >= 2 and isinstance(arr[1], dict):
                payload = dict(arr[1])
        except Exception:
            payload = None
    if payload is None:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                payload = dict(obj)
        except Exception:
            payload = None
    if payload is None:
        # A bare po_session cookie value (hex token)
        if re.fullmatch(r"[A-Za-z0-9_\-]{10,}", text):
            payload = {"session": text, "isDemo": 1, "uid": 0, "platform": 2}
        else:
            return text

    if not payload.get("session"):
        session = payload.get("sessionToken") or payload.get("token") or ""
        if session:
            payload["session"] = session
        payload.pop("sessionToken", None)
        payload.pop("token", None)

    try:
        payload["uid"] = int(payload.get("uid") or 0)
    except (TypeError, ValueError):
        payload["uid"] = 0

    if POCKET_DEMO_ONLY:
        payload["isDemo"] = 1
    payload.setdefault("platform", 2)
    payload.setdefault("isFastHistory", True)
    payload.setdefault("isOptimized", True)
    return '42["auth",' + json.dumps(payload, separators=(",", ":")) + "]"


# ---------- Configuration ----------

def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_float(name, default):
    try:
        value = float(os.getenv(name, str(default)))
        return value if math.isfinite(value) else default
    except (TypeError, ValueError):
        return default


def env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


BROKER = os.getenv("BROKER", "POCKET_OPTION").strip().upper()  # POCKET_OPTION | IQ_OPTION

# IQ Option (legacy)
IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()
IQ_PASSWORD = os.getenv("IQ_PASSWORD", "")
IQ_BALANCE_MODE = os.getenv("IQ_BALANCE", "PRACTICE").strip().upper()

# Pocket Option (demo focus). If no SSID is provided, use free guest "try demo" session.
POCKET_SSID = os.getenv("POCKET_SSID", "").strip()
POCKET_PO_SESSION = os.getenv("POCKET_PO_SESSION", "").strip()
POCKET_EMAIL = os.getenv("POCKET_EMAIL", "").strip()
POCKET_PASSWORD = os.getenv("POCKET_PASSWORD", "")
POCKET_LOGIN_BACKEND = os.getenv("POCKET_LOGIN_BACKEND", "auto").strip().lower()
POCKET_TRY_DEMO = env_bool("POCKET_TRY_DEMO", True)
POCKET_GUEST_TOKEN = os.getenv("POCKET_GUEST_TOKEN", "").strip()

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

BALANCE_MODE = IQ_BALANCE_MODE  # legacy name used in some messages; real mode is broker-specific
AUTO_TRADE_REAL = env_bool("AUTO_TRADE_REAL", False)

# Stake is configured in NGN. For USD accounts we convert using NGN_PER_USD.
POCKET_DEMO_ONLY = env_bool("POCKET_DEMO_ONLY", True)
DEMO_FRIENDLY = (
    BROKER == "POCKET_OPTION" and POCKET_DEMO_ONLY and os.getenv("DEMO_FRIENDLY", "true").strip().lower() in {"1", "true", "yes", "on"}
)
# Auto-trade ON by default only in Pocket Option DEMO; explicit AUTO_TRADE=false still wins.
AUTO_TRADE = env_bool("AUTO_TRADE", DEMO_FRIENDLY)

def _env_default(name, strict_value, demo_value):
    if os.getenv(name) is not None:
        return None  # caller uses env_int/env_float normally
    return demo_value if DEMO_FRIENDLY else strict_value

DEFAULT_STAKE_NGN = env_float("STAKE_NGN", env_float("STAKE", 16000.0))
DEFAULT_NGN_PER_USD = env_float("NGN_PER_USD", 1600.0)
DEFAULT_CONFIDENCE = max(0, min(100, env_int("MIN_CONFIDENCE", _env_default("MIN_CONFIDENCE", 92, 86))))
DEFAULT_MIN_AGREEMENT = max(2, min(3, env_int("MIN_AGREEMENT", _env_default("MIN_AGREEMENT", 3, 2))))
MAX_TRADES_DAY = max(1, env_int("MAX_TRADES_DAY", _env_default("MAX_TRADES_DAY", 2, 12)))
MAX_LOSSES_DAY = max(1, env_int("MAX_LOSSES_DAY", _env_default("MAX_LOSSES_DAY", 1, 4)))
LOSS_COOLDOWN_MINUTES = max(0, env_int("LOSS_COOLDOWN_MINUTES", _env_default("LOSS_COOLDOWN_MINUTES", 60, 5)))
SCAN_SECONDS = max(5, env_int("SCAN_SECONDS", 10))
CONNECT_RETRY_SECONDS = max(10, env_int("CONNECT_RETRY_SECONDS", 30))
PORT = env_int("PORT", 10000)

TIMEFRAMES = (60, 120, 300)
CANDLE_COUNT = 100
MARKET_REFRESH_SECONDS = 300
LOSS_BLACKLIST_DAYS = max(1, env_int("LOSS_BLACKLIST_DAYS", 7))
REPEAT_LOSS_BLACKLIST_DAYS = max(7, env_int("REPEAT_LOSS_BLACKLIST_DAYS", 30))
NOT_FOUND_BLACKLIST_HOURS = max(1, env_int("NOT_FOUND_BLACKLIST_HOURS", 24))
MAX_CONSECUTIVE_FAILURES = max(1, env_int("MAX_CONSECUTIVE_FAILURES", 3))
MAX_VOLATILITY_PCT = env_float("MAX_VOLATILITY_PCT", _env_default("MAX_VOLATILITY_PCT", 0.08, 0.10))
MAX_LAST_CANDLE_SPIKE = env_float("MAX_LAST_CANDLE_SPIKE", 1.5)
MAX_CHOP_FLIPS = max(1, env_int("MAX_CHOP_FLIPS", 4))  # direction flips in recent candles
FOCUS_PAIRS_MAX = max(1, env_int("FOCUS_PAIRS_MAX", 1))
FOCUS_REFRESH_MIN_SECONDS = max(60, env_int("FOCUS_REFRESH_MIN_SECONDS", 300))   # 5 min
FOCUS_REFRESH_MAX_SECONDS = max(FOCUS_REFRESH_MIN_SECONDS, env_int("FOCUS_REFRESH_MAX_SECONDS", 600))  # 10 min
DISCOVERY_BATCH_SIZE = max(FOCUS_PAIRS_MAX, env_int("DISCOVERY_BATCH_SIZE", 12))
MAX_PAIR_MISSES = max(1, env_int("MAX_PAIR_MISSES", 2))
DEFAULT_TG_VERBOSE = env_bool("TG_VERBOSE", False)
KNOWLEDGE_FILE = os.getenv("KNOWLEDGE_FILE", "bot_knowledge.json")

# Stricter/smarter risk controls (demo-friendly defaults only for Pocket Option DEMO unless overridden)
MAX_DAILY_DRAWDOWN = env_float("MAX_DAILY_DRAWDOWN", DEFAULT_STAKE_NGN)  # account currency units
MAX_CONSECUTIVE_LOSSES = max(1, env_int("MAX_CONSECUTIVE_LOSSES", _env_default("MAX_CONSECUTIVE_LOSSES", 1, 3)))
SIGNAL_CONFIRMATIONS_REQUIRED = max(1, env_int("SIGNAL_CONFIRMATIONS", _env_default("SIGNAL_CONFIRMATIONS", 2, 2)))
MIN_EMA_GAP_PCT = max(0.0, env_float("MIN_EMA_GAP_PCT", _env_default("MIN_EMA_GAP_PCT", 0.012, 0.010)))  # minimum EMA8/EMA21 separation
AVOID_OTC = env_bool("AVOID_OTC", False)
MAX_PAIR_LOSSES_BEFORE_BLOCK = max(1, env_int("MAX_PAIR_LOSSES_BEFORE_BLOCK", 2))

# Multi-gate "all checks must pass" filters (stricter / higher quality)
MIN_PAYOUT_PCT = max(0, env_int("MIN_PAYOUT_PCT", _env_default("MIN_PAYOUT_PCT", 75, 80)))  # skip low-payout trades when payout is known
MIN_DIRECTIONAL_CANDLES = max(1, min(5, env_int("MIN_DIRECTIONAL_CANDLES", 3)))  # recent pressure
MIN_BODY_TO_RANGE_PCT = max(0.0, min(1.0, env_float("MIN_BODY_TO_RANGE_PCT", 0.30)))
MAX_OPPOSITE_WICK_RATIO = max(0.5, env_float("MAX_OPPOSITE_WICK_RATIO", 1.1))
MIN_SIGNAL_SCORE = max(0, min(100, env_int("MIN_SIGNAL_SCORE", _env_default("MIN_SIGNAL_SCORE", 90, 82))))  # hard floor independent of /confidence
PAIR_PAYOUTS = {}  # symbol -> payout percent (best-effort, runtime)

if BROKER not in {"POCKET_OPTION", "IQ_OPTION"}:
    raise ValueError("BROKER must be POCKET_OPTION or IQ_OPTION")
if IQ_BALANCE_MODE not in {"PRACTICE", "REAL"}:
    raise ValueError("IQ_BALANCE must be PRACTICE or REAL")
if BROKER == "IQ_OPTION" and IQ_BALANCE_MODE == "REAL" and not AUTO_TRADE_REAL:
    raise ValueError("Real mode requires AUTO_TRADE_REAL=true")
if DEFAULT_STAKE_NGN <= 0:
    raise ValueError("STAKE_NGN/STAKE must be positive")
if DEFAULT_NGN_PER_USD <= 0:
    raise ValueError("NGN_PER_USD must be positive")
if MAX_VOLATILITY_PCT <= 0:
    raise ValueError("MAX_VOLATILITY_PCT must be positive")
if MAX_DAILY_DRAWDOWN < 0:
    raise ValueError("MAX_DAILY_DRAWDOWN must be >= 0")
if BROKER == "IQ_OPTION":
    if not IQ_EMAIL or not IQ_PASSWORD:
        raise RuntimeError("Set IQ_EMAIL and IQ_PASSWORD in Render environment settings")
else:
    if PocketOption is None:
        raise RuntimeError("BinaryOptionsToolsV2 is not installed. Add it to requirements.txt")
    if not (POCKET_SSID or POCKET_PO_SESSION or (POCKET_EMAIL and POCKET_PASSWORD)) and not POCKET_TRY_DEMO:
        raise RuntimeError("Set POCKET_SSID (or POCKET_EMAIL + POCKET_PASSWORD), or enable POCKET_TRY_DEMO=true in Render environment settings")
if not TG_TOKEN or not TG_CHAT_ID:
    raise RuntimeError(
        "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in Render environment settings"
    )


# ---------- Logging and state ----------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("iqbot")

state_lock = threading.RLock()
connection_lock = threading.Lock()

state = {
    "connected": False,
    "connection_stage": "Not started",
    "paused": False,
    "stake_ngn": DEFAULT_STAKE_NGN,
    "ngn_per_usd": DEFAULT_NGN_PER_USD,
    "confidence": DEFAULT_CONFIDENCE,
    "min_agreement": DEFAULT_MIN_AGREEMENT,
    "auto_trade": AUTO_TRADE,
    "max_trades_day": MAX_TRADES_DAY,
    "max_losses_day": MAX_LOSSES_DAY,
    "max_daily_drawdown": MAX_DAILY_DRAWDOWN,
    "max_consecutive_losses": MAX_CONSECUTIVE_LOSSES,
    "signal_confirmations_required": SIGNAL_CONFIRMATIONS_REQUIRED,
    "min_ema_gap_pct": MIN_EMA_GAP_PCT,
    "avoid_otc": AVOID_OTC,
    "loss_cooldown_minutes": LOSS_COOLDOWN_MINUTES,
    "cooldown_until": 0.0,
    "max_volatility_pct": MAX_VOLATILITY_PCT,
    "tg_verbose": DEFAULT_TG_VERBOSE,
    "active_trade": False,
    "last_signal": "No signal scanned yet",
    "last_error": "",
    "trades_today": 0,
    "losses_today": 0,
    "consecutive_losses": 0,
    "pnl_today": 0.0,
    "consecutive_failures": 0,
    "day": datetime.now(timezone.utc).date().isoformat(),
}

api = None
supported_symbols = set()
connection_thread = None
next_connection_attempt = 0.0
seen_entries = set()
pair_blacklist = {}  # symbol -> {"until": ts, "reason": str}
failure_memory = []  # list of {"time": ..., "reason": ..., "symbol": ...}
symbol_stats = {}  # symbol -> {"wins":0,"losses":0,"rejects":0,"last_reason":"","misses":0,"consecutive_losses":0}
focus_pairs = []  # current watched pairs
focus_meta = {}  # symbol -> {"score":0,"agreement":0,"reason":"","updated":ts}
last_focus_refresh = 0.0
next_focus_shift_at = 0.0
signal_confirmation_cache = {}  # symbol -> {"direction": str, "count": int, "candle_start": int, "interval": int}


def set_stage(stage):
    with state_lock:
        state["connection_stage"] = stage
    log.info("IQ Option connection stage: %s", stage)


def reset_daily_stats():
    today = datetime.now(timezone.utc).date().isoformat()
    with state_lock:
        if state["day"] != today:
            state["day"] = today
            state["trades_today"] = 0
            state["losses_today"] = 0
            state["pnl_today"] = 0.0
            state["consecutive_losses"] = 0
            state["cooldown_until"] = 0.0
            # Keep paused only if manually paused; clear daily auto-pause reason.
            err = str(state.get("last_error", "")).lower()
            if err.startswith("daily loss limit") or err.startswith("daily drawdown") or err.startswith("consecutive loss"):
                state["paused"] = False
                state["last_error"] = ""
            save_knowledge()


def broker_stake_amount():
    with state_lock:
        stake_ngn = float(state["stake_ngn"])
        ngn_per_usd = float(state["ngn_per_usd"])
    # Pocket Option demo account is usually USD; convert NGN stake via NGN_PER_USD.
    if BROKER == "POCKET_OPTION":
        usd_amount = stake_ngn / max(ngn_per_usd, 1.0)
        return round(usd_amount, 2), "USD"
    # IQ Option: Real account is NGN (per user setup). Practice is typically USD.
    if IQ_BALANCE_MODE == "REAL":
        return round(stake_ngn, 2), "NGN"
    usd_amount = stake_ngn / max(ngn_per_usd, 1.0)
    # Keep a sane precision for broker API
    return round(usd_amount, 2), "USD"


def run_with_timeout(func, seconds, *args, **kwargs):
    """Run a broker call with a timeout so a stuck websocket call can't freeze the bot."""
    result = {}
    error = {}

    def target():
        try:
            result["value"] = func(*args, **kwargs)
        except Exception as exc:
            error["exc"] = exc

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise TimeoutError(f"{getattr(func, '__name__', 'call')} timed out after {seconds}s")
    if "exc" in error:
        raise error["exc"]
    return result.get("value")


def broker_name():
    return BROKER


def broker_mode_text():
    if BROKER == "POCKET_OPTION":
        return "DEMO" if POCKET_DEMO_ONLY else "LIVE"
    return IQ_BALANCE_MODE


def broker_label():
    if BROKER == "POCKET_OPTION":
        return f"Pocket Option ({broker_mode_text()})"
    return f"IQ Option ({IQ_BALANCE_MODE})"


def po_is_demo():
    if api is None:
        return None
    try:
        return bool(api.is_demo())
    except Exception:
        return None


def can_place_real_trades():
    if BROKER == "POCKET_OPTION":
        # Safety-first: default to demo only.
        if POCKET_DEMO_ONLY:
            return True
        return AUTO_TRADE_REAL
    return (IQ_BALANCE_MODE != "REAL") or AUTO_TRADE_REAL


def load_knowledge():
    global pair_blacklist, failure_memory, symbol_stats
    try:
        if not os.path.exists(KNOWLEDGE_FILE):
            return
        with open(KNOWLEDGE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        pair_blacklist = data.get("pair_blacklist", {}) or {}
        failure_memory = data.get("failure_memory", []) or []
        symbol_stats = data.get("symbol_stats", {}) or {}

        now_ts = time.time()
        pair_blacklist = {
            k: v for k, v in pair_blacklist.items()
            if isinstance(v, dict) and float(v.get("until", 0)) > now_ts
        }

        # Restore same-day daily state so max-loss pause/fail knowledge survives restart.
        daily = data.get("daily_state", {}) or {}
        today = datetime.now(timezone.utc).date().isoformat()
        if daily.get("day") == today:
            with state_lock:
                state["day"] = today
                state["trades_today"] = int(daily.get("trades_today", 0) or 0)
                state["losses_today"] = int(daily.get("losses_today", 0) or 0)
                state["consecutive_losses"] = int(daily.get("consecutive_losses", 0) or 0)
                state["pnl_today"] = float(daily.get("pnl_today", 0.0) or 0.0)
                state["paused"] = bool(daily.get("paused", False))
                state["last_error"] = str(daily.get("last_error", ""))[:300]
                state["cooldown_until"] = float(daily.get("cooldown_until", 0.0) or 0.0)

        log.info(
            "Loaded knowledge: %d blacklisted pairs, %d symbol stats, %d failure notes",
            len(pair_blacklist),
            len(symbol_stats),
            len(failure_memory),
        )
    except Exception:
        log.exception("Failed to load knowledge file")


def save_knowledge():
    try:
        with state_lock:
            daily_state = {
                "day": state["day"],
                "trades_today": state["trades_today"],
                "losses_today": state["losses_today"],
                "consecutive_losses": state["consecutive_losses"],
                "pnl_today": state["pnl_today"],
                "paused": state["paused"],
                "last_error": state["last_error"],
                "cooldown_until": state["cooldown_until"],
            }
        data = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "pair_blacklist": pair_blacklist,
            "failure_memory": failure_memory[-80:],
            "symbol_stats": symbol_stats,
            "daily_state": daily_state,
            "focus_pairs": focus_pairs,
        }
        with open(KNOWLEDGE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        log.exception("Failed to save knowledge file")


def blacklist_pair(symbol, minutes, reason):
    until = time.time() + (minutes * 60)
    pair_blacklist[symbol] = {
        "until": until,
        "reason": reason,
        "until_iso": datetime.fromtimestamp(until, tz=timezone.utc).isoformat(),
    }
    if symbol in focus_pairs:
        focus_pairs.remove(symbol)
    signal_confirmation_cache.pop(symbol, None)
    save_knowledge()


def is_blacklisted(symbol):
    item = pair_blacklist.get(symbol)
    if not item:
        return False
    if float(item.get("until", 0)) <= time.time():
        pair_blacklist.pop(symbol, None)
        save_knowledge()
        return False
    return True


def record_symbol_result(symbol, result, reason=""):
    stats = symbol_stats.setdefault(
        symbol,
        {"wins": 0, "losses": 0, "rejects": 0, "last_reason": "", "misses": 0, "consecutive_losses": 0},
    )
    if result in stats:
        stats[result] = int(stats.get(result, 0)) + 1
    if result == "losses":
        stats["consecutive_losses"] = int(stats.get("consecutive_losses", 0)) + 1
    elif result == "wins":
        stats["consecutive_losses"] = 0
    if reason:
        stats["last_reason"] = reason[:200]
    symbol_stats[symbol] = stats


def is_pair_blocked_by_history(symbol):
    stats = symbol_stats.get(symbol, {})
    losses = int(stats.get("losses", 0))
    wins = int(stats.get("wins", 0))
    rejects = int(stats.get("rejects", 0))
    consec = int(stats.get("consecutive_losses", 0))
    if consec >= MAX_PAIR_LOSSES_BEFORE_BLOCK:
        return True, f"pair cooling off after {consec} consecutive losses"
    if losses >= MAX_PAIR_LOSSES_BEFORE_BLOCK and wins == 0:
        return True, f"pair blocked by history ({losses}L/{wins}W)"
    if losses - wins >= 3:
        return True, f"pair blocked by poor record ({losses}L/{wins}W)"
    if rejects >= 5 and wins == 0:
        return True, f"pair blocked by repeated rejects ({rejects})"
    return False, ""


def record_failure(reason, symbol=""):
    with state_lock:
        state["consecutive_failures"] += 1
        failures = state["consecutive_failures"]
        state["last_error"] = reason[:300]
    failure_memory.append(
        {
            "time": datetime.now(timezone.utc).isoformat(),
            "symbol": symbol,
            "reason": reason[:500],
        }
    )
    save_knowledge()
    return failures


def clear_consecutive_failures():
    with state_lock:
        state["consecutive_failures"] = 0


# ---------- Symbol mapping ----------

def normalize_symbol(name):
    """Return a ticker-like symbol; reject display labels with spaces/punctuation."""
    if not isinstance(name, str) or not name.strip():
        return None

    name = name.strip()
    if "." in name:
        name = name.split(".", 1)[1].strip()

    # Allows tickers such as EURUSD, EURUSD-OTC, US100; rejects display labels.
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return None
    return name


def load_binary_turbo_active_map(candidate):
    log.info("Requesting Binary/Turbo active data with get_all_init_v2()")
    data = candidate.get_all_init_v2()
    if not isinstance(data, dict):
        raise RuntimeError("get_all_init_v2 returned empty or invalid data")

    active_codes = {}
    for product in ("binary", "turbo"):
        product_data = data.get(product)
        if not isinstance(product_data, dict):
            continue

        actives = product_data.get("actives")
        if not isinstance(actives, dict):
            continue

        for raw_id, active in actives.items():
            if not isinstance(active, dict):
                continue

            symbol = normalize_symbol(active.get("name"))
            if not symbol:
                continue

            try:
                active_id = int(active.get("id", raw_id))
            except (TypeError, ValueError):
                continue

            active_codes[symbol] = active_id

    if not active_codes:
        raise RuntimeError(
            "No valid ticker symbols found in Binary/Turbo active data"
        )

    active_map = getattr(OP_code, "ACTIVES", None)
    if not isinstance(active_map, dict):
        raise RuntimeError("iqoptionapi.constants.ACTIVES map is unavailable")

    active_map.update(active_codes)
    log.info("Loaded %d valid Binary/Turbo active codes", len(active_codes))
    return set(active_codes)


# ---------- Telegram ----------

def telegram_send(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        response = requests.post(
            url,
            json={"chat_id": TG_CHAT_ID, "text": str(text)[:3900]},
            timeout=15,
        )
        response.raise_for_status()
    except Exception:
        log.exception("Telegram send failed")


def status_text():
    with state_lock:
        stake_ngn = state["stake_ngn"]
        ngn_per_usd = state["ngn_per_usd"]
        cooldown_until = state["cooldown_until"]
        max_trades = state["max_trades_day"]
        max_losses = state["max_losses_day"]
        max_dd = state["max_daily_drawdown"]
        max_consec_losses = state["max_consecutive_losses"]
        signal_confirms = state["signal_confirmations_required"]
        min_ema_gap = state["min_ema_gap_pct"]
        avoid_otc = state["avoid_otc"]
        cooldown_mins = state["loss_cooldown_minutes"]
        consecutive_failures = state["consecutive_failures"]
        consecutive_losses = state["consecutive_losses"]
        max_vol = state["max_volatility_pct"]
        min_agreement = state["min_agreement"]
        tg_verbose = state["tg_verbose"]
    broker_amount, broker_currency = broker_stake_amount()
    cooldown_left = max(0, int(cooldown_until - time.time()))
    shift_left = max(0, int(next_focus_shift_at - time.time()))
    focus_line = ", ".join(focus_pairs[:FOCUS_PAIRS_MAX]) if focus_pairs else "None"
    demo_txt = ""
    if BROKER == "POCKET_OPTION":
        demo = po_is_demo()
        demo_txt = f" ({'DEMO' if demo is True else ('LIVE' if demo is False else 'UNKNOWN')})"
    return (
        f"Broker: {broker_label()}{demo_txt}\n"
        f"Connected: {state['connected']}\n"
        f"Connection stage: {state['connection_stage']}\n"
        f"Auto-trade enabled: {state['auto_trade']}\n"
        f"Paused: {state['paused']}\n"
        f"Telegram verbose: {tg_verbose}\n"
        f"Stake setting: NGN {stake_ngn:,.2f} (rate {ngn_per_usd:,.2f} NGN/USD)\n"
        f"Order amount sent: {broker_amount:,.2f} {broker_currency}\n"
        f"Minimum score: {state['confidence']}/100\n"
        f"Min agreement: {min_agreement}/3\n"
        f"Signal confirmations: {signal_confirms}\n"
        f"Min EMA gap: {min_ema_gap:.3f}%\n"
        f"Max volatility: {max_vol:.3f}% avg range\n"
        f"Avoid OTC: {avoid_otc}\n"
        f"Focus pairs ({len(focus_pairs)}/{FOCUS_PAIRS_MAX}): {focus_line}\n"
        f"Focus shift window: {FOCUS_REFRESH_MIN_SECONDS//60}-{FOCUS_REFRESH_MAX_SECONDS//60} min (next shift in {shift_left}s)\n"
        f"Trades today: {state['trades_today']}/{max_trades}\n"
        f"Losses today: {state['losses_today']}/{max_losses} (consecutive: {consecutive_losses}/{max_consec_losses})\n"
        f"Daily drawdown limit: {max_dd:,.2f} (P/L today: {state['pnl_today']:.2f})\n"
        f"Loss cooldown: {cooldown_mins} min (left: {cooldown_left}s)\n"
        f"Consecutive failures: {consecutive_failures}/{MAX_CONSECUTIVE_FAILURES}\n"
        f"Blacklisted pairs: {len(pair_blacklist)}\n"
        f"Active trade: {state['active_trade']}\n"
        f"Supported symbols: {len(supported_symbols)}\n"
        f"Last signal: {state['last_signal']}\n"
        f"Last error: {state['last_error'] or 'None'}"
    )


def parse_amount(value):
    return float(re.sub(r"[$%,,\sNnAaIiRr]", "", value.strip()))


def handle_command(text):
    parts = text.strip().split()
    if not parts:
        return "Commands: /status /stats /stake /rate /maxtrades /maxlosses /maxdd /maxconloss /cooldown /confidence /volatility /agreement /confirm /emagap /avoidotc /focus /notify /autotrade /signal /knowledge /blacklist /clearblacklist /pause /resume"

    command = parts[0].split("@", 1)[0].lower()
    args = parts[1:]

    if command in {"/start", "/help"}:
        return (
            "Commands:\n"
            "/status\n/stats\n/signal\n/focus\n/knowledge\n/blacklist\n/clearblacklist\n"
            "/stake <ngn_amount>\n"
            "/rate <ngn_per_usd>\n"
            "/maxtrades <n>\n"
            "/maxlosses <n>\n"
            "/maxdd <amount>\n"
            "/maxconloss <n>\n"
            "/cooldown <minutes>\n"
            "/confidence <0-100>\n"
            "/volatility <percent>\n"
            "/agreement <2-3>\n"
            "/confirm <1-3>\n"
            "/emagap <percent>\n"
            "/avoidotc <on|off>\n"
            "/notify <on|off>\n"
            "/autotrade <on|off>\n"
            "/pause\n/resume"
        )

    if command == "/status":
        return status_text()

    if command == "/stats":
        reset_daily_stats()
        with state_lock:
            return (
                f"UTC day: {state['day']}\n"
                f"Trades: {state['trades_today']}/{state['max_trades_day']}\n"
                f"Losses: {state['losses_today']}/{state['max_losses_day']} (consecutive {state['consecutive_losses']}/{state['max_consecutive_losses']})\n"
                f"P/L: {state['pnl_today']:.2f} (drawdown limit {state['max_daily_drawdown']:.2f})"
            )

    if command == "/signal":
        with state_lock:
            return state["last_signal"]

    if command == "/focus":
        if not focus_pairs:
            return "No focus pairs selected yet."
        shift_left = max(0, int(next_focus_shift_at - time.time()))
        lines = [f"Focus pairs ({len(focus_pairs)}/{FOCUS_PAIRS_MAX}) | next shift in {shift_left}s:"]
        for sym in focus_pairs:
            meta = focus_meta.get(sym, {})
            lines.append(
                f"- {sym}: score={meta.get('score','?')} agree={meta.get('agreement','?')} {meta.get('reason','')}"[:300]
            )
        return "\n".join(lines)

    if command == "/knowledge":
        if not failure_memory and not symbol_stats:
            return "No failure knowledge saved yet."
        lines = ["Recent failure knowledge:"]
        for item in failure_memory[-5:]:
            lines.append(f"- {item.get('time','')}: {item.get('symbol','')} {item.get('reason','')}"[:350])
        bad = sorted(symbol_stats.items(), key=lambda kv: (kv[1].get("losses", 0), kv[1].get("rejects", 0)), reverse=True)[:5]
        if bad:
            lines.append("Top risky pairs:")
            for sym, st in bad:
                lines.append(
                    f"- {sym}: losses={st.get('losses',0)} wins={st.get('wins',0)} rejects={st.get('rejects',0)} consec_losses={st.get('consecutive_losses',0)}"
                )
        return "\n".join(lines)[:3900]

    if command == "/blacklist":
        now_ts = time.time()
        active = [(s, v) for s, v in pair_blacklist.items() if float(v.get("until", 0)) > now_ts]
        if not active:
            return "No active blacklisted pairs."
        lines = [f"Blacklisted pairs ({len(active)}):"]
        for symbol, item in sorted(active)[:20]:
            mins_left = int((float(item.get("until", 0)) - now_ts) / 60)
            lines.append(f"- {symbol}: {mins_left} min left ({item.get('reason','')})"[:300])
        return "\n".join(lines)

    if command == "/clearblacklist":
        pair_blacklist.clear()
        save_knowledge()
        return "Blacklist cleared."

    if command == "/stake":
        if not args:
            with state_lock:
                stake_ngn = state["stake_ngn"]
            broker_amount, broker_currency = broker_stake_amount()
            return (
                f"Stake: NGN {stake_ngn:,.2f}\n"
                f"Broker amount sent: {broker_amount:,.2f} {broker_currency}"
            )
        try:
            amount = parse_amount(args[0])
            if not math.isfinite(amount) or amount <= 0:
                return "Stake must be a positive number (NGN)."
            with state_lock:
                state["stake_ngn"] = amount
            broker_amount, broker_currency = broker_stake_amount()
            return (
                f"Stake set to NGN {amount:,.2f}.\n"
                f"Broker amount sent: {broker_amount:,.2f} {broker_currency}"
            )
        except ValueError:
            return "Usage: /stake <ngn_amount>"

    if command == "/rate":
        if not args:
            with state_lock:
                return f"Rate: {state['ngn_per_usd']:,.2f} NGN per 1 USD"
        try:
            rate = parse_amount(args[0])
            if not math.isfinite(rate) or rate <= 0:
                return "Rate must be a positive number."
            with state_lock:
                state["ngn_per_usd"] = rate
            broker_amount, broker_currency = broker_stake_amount()
            return (
                f"Rate set to {rate:,.2f} NGN/USD.\n"
                f"Broker amount now: {broker_amount:,.2f} {broker_currency}"
            )
        except ValueError:
            return "Usage: /rate <ngn_per_usd>"

    if command == "/maxtrades":
        if not args:
            with state_lock:
                return f"Max trades/day: {state['max_trades_day']}"
        try:
            value = int(parse_amount(args[0]))
            if value < 1 or value > 500:
                return "Max trades must be between 1 and 500."
            with state_lock:
                state["max_trades_day"] = value
            save_knowledge()
            return f"Max trades/day set to {value}."
        except ValueError:
            return "Usage: /maxtrades <number>"

    if command == "/maxlosses":
        if not args:
            with state_lock:
                return f"Max losses/day: {state['max_losses_day']}"
        try:
            value = int(parse_amount(args[0]))
            if value < 1 or value > 500:
                return "Max losses must be between 1 and 500."
            with state_lock:
                state["max_losses_day"] = value
            save_knowledge()
            return f"Max losses/day set to {value}."
        except ValueError:
            return "Usage: /maxlosses <number>"

    if command == "/maxdd":
        if not args:
            with state_lock:
                return f"Max daily drawdown: {state['max_daily_drawdown']:.2f} (account currency)"
        try:
            value = parse_amount(args[0])
            if not math.isfinite(value) or value < 0:
                return "Max daily drawdown must be >= 0."
            with state_lock:
                state["max_daily_drawdown"] = value
            save_knowledge()
            return f"Max daily drawdown set to {value:.2f}."
        except ValueError:
            return "Usage: /maxdd <amount>"

    if command == "/maxconloss":
        if not args:
            with state_lock:
                return f"Max consecutive losses: {state['max_consecutive_losses']}"
        try:
            value = int(parse_amount(args[0]))
            if value < 1 or value > 50:
                return "Max consecutive losses must be between 1 and 50."
            with state_lock:
                state["max_consecutive_losses"] = value
            save_knowledge()
            return f"Max consecutive losses set to {value}."
        except ValueError:
            return "Usage: /maxconloss <number>"

    if command == "/cooldown":
        if not args:
            with state_lock:
                return f"Loss cooldown: {state['loss_cooldown_minutes']} minutes"
        try:
            value = int(parse_amount(args[0]))
            if value < 0 or value > 1440:
                return "Cooldown must be between 0 and 1440 minutes."
            with state_lock:
                state["loss_cooldown_minutes"] = value
            return f"Loss cooldown set to {value} minutes."
        except ValueError:
            return "Usage: /cooldown <minutes>"

    if command == "/confidence":
        if not args:
            with state_lock:
                return f"Minimum score: {state['confidence']}/100"
        try:
            value = parse_amount(args[0])
            if not math.isfinite(value) or not float(value).is_integer():
                return "Confidence must be a whole number from 0 to 100."
            value = int(value)
            if not 0 <= value <= 100:
                return "Confidence must be from 0 to 100."
            with state_lock:
                state["confidence"] = value
            return f"Minimum score set to {value}/100"
        except ValueError:
            return "Usage: /confidence <0-100>"

    if command == "/volatility":
        if not args:
            with state_lock:
                return f"Max volatility: {state['max_volatility_pct']:.3f}% avg candle range"
        try:
            value = parse_amount(args[0])
            if not math.isfinite(value) or value <= 0 or value > 10:
                return "Volatility must be > 0 and <= 10 (percent). Lower = stricter."
            with state_lock:
                state["max_volatility_pct"] = value
            return f"Max volatility set to {value:.3f}%."
        except ValueError:
            return "Usage: /volatility <percent>"

    if command == "/agreement":
        if not args:
            with state_lock:
                return f"Min agreement: {state['min_agreement']}/3"
        try:
            value = int(parse_amount(args[0]))
            if value not in (2, 3):
                return "Agreement must be 2 or 3. Use 3 for stricter/smarter entries."
            with state_lock:
                state["min_agreement"] = value
            return f"Min agreement set to {value}/3."
        except ValueError:
            return "Usage: /agreement <2-3>"

    if command == "/confirm":
        if not args:
            with state_lock:
                return f"Signal confirmations required: {state['signal_confirmations_required']}"
        try:
            value = int(parse_amount(args[0]))
            if value < 1 or value > 3:
                return "Confirmations must be 1 to 3. Use 2+ for stricter entries."
            with state_lock:
                state["signal_confirmations_required"] = value
            return f"Signal confirmations set to {value}."
        except ValueError:
            return "Usage: /confirm <1-3>"

    if command == "/emagap":
        if not args:
            with state_lock:
                return f"Min EMA gap: {state['min_ema_gap_pct']:.3f}%"
        try:
            value = parse_amount(args[0])
            if not math.isfinite(value) or value < 0 or value > 5:
                return "EMA gap must be >= 0 and <= 5 percent."
            with state_lock:
                state["min_ema_gap_pct"] = value
            return f"Min EMA gap set to {value:.3f}%."
        except ValueError:
            return "Usage: /emagap <percent>"

    if command == "/avoidotc":
        if not args:
            with state_lock:
                return f"Avoid OTC: {state['avoid_otc']}"
        value = args[0].lower()
        if value in {"on", "true", "1", "yes"}:
            with state_lock:
                state["avoid_otc"] = True
            return "OTC pairs will be avoided."
        if value in {"off", "false", "0", "no"}:
            with state_lock:
                state["avoid_otc"] = False
            return "OTC pairs allowed (if open)."
        return "Usage: /avoidotc <on|off>"

    if command == "/notify":
        if not args:
            with state_lock:
                return f"Verbose notifications: {state['tg_verbose']}"
        value = args[0].lower()
        if value in {"on", "true", "1", "yes"}:
            with state_lock:
                state["tg_verbose"] = True
            return "Verbose Telegram notifications enabled."
        if value in {"off", "false", "0", "no"}:
            with state_lock:
                state["tg_verbose"] = False
            return "Verbose Telegram notifications disabled (only important trade/status messages)."
        return "Usage: /notify <on|off>"

    if command == "/autotrade":
        if not args:
            with state_lock:
                return f"Auto-trade: {state['auto_trade']}"
        value = args[0].lower()
        if value in {"on", "true", "1", "yes"}:
            with state_lock:
                state["auto_trade"] = True
            return "Auto-trade enabled."
        if value in {"off", "false", "0", "no"}:
            with state_lock:
                state["auto_trade"] = False
            return "Auto-trade disabled."
        return "Usage: /autotrade <on|off>"

    if command == "/pause":
        with state_lock:
            state["paused"] = True
        save_knowledge()
        return "Paused; no new trades will be placed."

    if command == "/resume":
        with state_lock:
            state["paused"] = False
            # Do not clear daily risk counters; only manual resume.
            if str(state.get("last_error", "")).lower().startswith("trade/settlement error"):
                state["last_error"] = ""
        save_knowledge()
        return "Resumed (daily risk limits still apply)."

    return "Unknown command. Send /help."


def telegram_loop():
    offset = None
    url = f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates"

    while True:
        try:
            params = {"timeout": 25}
            if offset is not None:
                params["offset"] = offset

            response = requests.get(url, params=params, timeout=35)
            response.raise_for_status()

            for update in response.json().get("result", []):
                offset = update["update_id"] + 1
                message = update.get("message") or update.get("edited_message")
                if not message:
                    continue

                chat_id = str(message.get("chat", {}).get("id", ""))
                if chat_id != TG_CHAT_ID:
                    log.warning("Ignoring Telegram command from unauthorized chat")
                    continue

                telegram_send(handle_command(message.get("text", "")))

        except Exception:
            log.exception("Telegram polling failed")
            time.sleep(5)
# ---------- Render health endpoint ----------

class HealthHandler(BaseHTTPRequestHandler):
    def _handle(self, send_body=True):
        if self.path not in {"/", "/health", "/stats"}:
            self.send_error(404)
            return

        reset_daily_stats()
        with state_lock:
            if self.path == "/health":
                body = "OK\n"
            else:
                body = (
                    f"connected={state['connected']}\n"
                    f"connection_stage={state['connection_stage']}\n"
                    f"supported_symbols={len(supported_symbols)}\n"
                    f"focus_pairs={','.join(focus_pairs)}\n"
                    f"trades_today={state['trades_today']}\n"
                    f"losses_today={state['losses_today']}\n"
                    f"pnl_today={state['pnl_today']:.2f}\n"
                    f"consecutive_failures={state['consecutive_failures']}\n"
                    f"blacklisted_pairs={len(pair_blacklist)}\n"
                    f"last_error={state['last_error'][:300]}\n"
                )

        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def do_GET(self):
        self._handle(send_body=True)

    def do_HEAD(self):
        self._handle(send_body=False)

    def log_message(self, *_args):
        return


# ---------- Broker connection ----------

def connection_worker():
    global api, supported_symbols, next_connection_attempt

    try:
        api = None
        supported_symbols = set()
        with state_lock:
            state["connected"] = False
            state["last_error"] = ""

        if BROKER == "POCKET_OPTION":
            if PocketOption is None:
                raise RuntimeError("BinaryOptionsToolsV2 is not installed (pip install BinaryOptionsToolsV2)")

            # Choose account session (SSID / po_session / email+password) or guest try-demo.
            has_account = bool(
                POCKET_SSID or POCKET_PO_SESSION or (POCKET_EMAIL and POCKET_PASSWORD)
            )
            use_guest_demo = not has_account and POCKET_TRY_DEMO
            set_stage("Creating Pocket Option client")
            if use_guest_demo:
                log.info("Starting Pocket Option free guest demo session (no SSID required)")
                try:
                    candidate = PocketOption.try_demo(POCKET_GUEST_TOKEN or None)
                except Exception as guest_exc:
                    log.warning("Guest token failed (%s); starting a fresh guest demo session", guest_exc)
                    candidate = PocketOption.try_demo()
            else:
                ssid_raw = POCKET_SSID or POCKET_PO_SESSION
                if not ssid_raw and POCKET_EMAIL and POCKET_PASSWORD:
                    if pocket_option_login is None:
                        raise RuntimeError("POCKET_EMAIL login needs the BinaryOptionsToolsV2 login helper")
                    log.info("Logging into Pocket Option demo using POCKET_EMAIL")
                    backend = (
                        POCKET_LOGIN_BACKEND
                        if POCKET_LOGIN_BACKEND in {"auto", "playwright", "capsolver", "2captcha", "nocaptchaai"}
                        else "auto"
                    )
                    ssid_raw = pocket_option_login(
                        POCKET_EMAIL,
                        POCKET_PASSWORD,
                        demo=True,
                        backend=backend,
                        api_key=os.getenv("POCKET_CAPTCHA_API_KEY") or None,
                    )
                ssid = normalize_pocket_ssid(ssid_raw)
                log.info("Using Pocket Option account session (demo-locked=%s)", POCKET_DEMO_ONLY)
                candidate = PocketOption(ssid=ssid)

            set_stage("Waiting for Pocket Option assets/payouts")
            try:
                candidate.wait_for_assets(timeout=45)
            except Exception as e:
                log.warning("wait_for_assets warning: %s", e)

            symbols = set()
            last_err = None
            for _ in range(15):
                try:
                    payouts = candidate.payouts()
                    if isinstance(payouts, dict) and payouts:
                        symbols = {s for s in (normalize_symbol(k) for k in payouts.keys()) if s}
                    if not symbols and hasattr(candidate, "active_assets"):
                        assets = candidate.active_assets()
                        if isinstance(assets, list):
                            for a in assets:
                                if not isinstance(a, dict):
                                    continue
                                for key in ("symbol", "name", "asset", "active_id"):
                                    s = normalize_symbol(a.get(key))
                                    if s:
                                        symbols.add(s)
                                        break
                    if symbols:
                        break
                except Exception as e:
                    last_err = e
                time.sleep(1)

            if not symbols:
                raise RuntimeError(f"Could not load Pocket Option symbols/payouts. Last error: {last_err}")

            demo = None
            try:
                demo = bool(candidate.is_demo())
            except Exception:
                demo = None
            if POCKET_DEMO_ONLY and demo is False:
                try:
                    candidate.shutdown()
                except Exception:
                    pass
                raise RuntimeError("Pocket Option account is LIVE but POCKET_DEMO_ONLY=true. Refusing to trade.")

            api = candidate
            supported_symbols = symbols
            with state_lock:
                state["connected"] = True
                state["connection_stage"] = "Connected"
                state["last_error"] = ""

            mode_txt = "DEMO" if demo is True else ("LIVE" if demo is False else "UNKNOWN")
            bal_txt = ""
            try:
                bal_txt = f" Balance: {candidate.balance():.2f}."
            except Exception:
                pass
            log.info("Pocket Option ready (%s); %d symbols loaded", mode_txt, len(symbols))
            telegram_send(
                f"Pocket Option connected ({mode_txt}{' guest' if use_guest_demo else ''}). "
                f"Valid symbols: {len(symbols)}.{bal_txt} "
                f"Blacklisted pairs: {len(pair_blacklist)}. "
                f"Auto-trade={'ON' if state['auto_trade'] else 'OFF'}."
            )
            return

        # ---- IQ Option legacy path ----
        if IQ_Option is None:
            raise RuntimeError("iqoptionapi is not installed")

        set_stage("Creating IQ Option client")
        candidate = IQ_Option(IQ_EMAIL, IQ_PASSWORD)

        set_stage("Calling IQ_Option.connect()")
        log.info("Starting IQ Option login; credentials are not logged")
        result = candidate.connect()
        log.info("IQ_Option.connect() returned")

        connected = result[0] if isinstance(result, tuple) else bool(result)
        if not connected:
            raise RuntimeError(f"IQ Option login returned failure: {result}")

        if hasattr(candidate, "check_connect"):
            set_stage("Checking connection after login")
            if not candidate.check_connect():
                raise RuntimeError("IQ Option reports disconnected after login")

        set_stage(f"Selecting {IQ_BALANCE_MODE} balance")
        candidate.change_balance(IQ_BALANCE_MODE)
        log.info("Balance mode selected: %s", IQ_BALANCE_MODE)

        set_stage("Loading Binary/Turbo active-code map")
        symbols = load_binary_turbo_active_map(candidate)

        if hasattr(candidate, "check_connect") and not candidate.check_connect():
            raise RuntimeError("IQ Option disconnected while loading active codes")

        api = candidate
        supported_symbols = symbols
        with state_lock:
            state["connected"] = True
            state["connection_stage"] = "Connected"
            state["last_error"] = ""

        log.info(
            "IQ Option ready in %s mode; %d valid symbols loaded",
            IQ_BALANCE_MODE,
            len(symbols),
        )
        telegram_send(
            f"IQ Option connected in {IQ_BALANCE_MODE} mode. "
            f"Valid symbols: {len(symbols)}. Blacklisted pairs: {len(pair_blacklist)}."
        )

    except Exception as exc:
        log.exception("Broker connection/initialization failed")
        api = None
        supported_symbols = set()
        with state_lock:
            state["connected"] = False
            state["connection_stage"] = "Failed"
            state["last_error"] = str(exc)[:300]
        next_connection_attempt = time.time() + CONNECT_RETRY_SECONDS
        telegram_send(
            f"{broker_label()} setup failed: {str(exc)[:250]}. "
            f"Retrying in {CONNECT_RETRY_SECONDS} seconds."
        )


def start_connection_attempt():
    global connection_thread

    with connection_lock:
        if connection_thread is not None and connection_thread.is_alive():
            return
        if time.time() < next_connection_attempt:
            return

        connection_thread = threading.Thread(
            target=connection_worker,
            name="broker-connection",
            daemon=True,
        )
        connection_thread.start()
        log.info("Started broker connection worker")


# ---------- Strategy ----------

def ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def calculate_rsi(values, period=14):
    if len(values) < period + 1:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    recent = changes[-period:]
    gains = sum(max(x, 0.0) for x in recent) / period
    losses = sum(max(-x, 0.0) for x in recent) / period
    if losses == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + gains / losses))


def closed_candles(candles, interval):
    now = time.time()
    result = []
    for candle in candles or []:
        try:
            start = int(candle.get("from", candle.get("at", 0)))
            if start + interval <= now:
                result.append(candle)
        except (TypeError, ValueError, AttributeError):
            continue
    return sorted(result, key=lambda c: int(c.get("from", c.get("at", 0))))


def is_unstable_market(opens, closes, highs, lows):
    """Chart-safety gate: blocks volatile/choppy/flat/noisy markets."""
    if len(closes) < 20:
        return True, "not enough candles"

    ranges = [max(h - l, 0.0) for h, l in zip(highs, lows)]
    recent_ranges = ranges[-20:]
    avg_range = sum(recent_ranges) / len(recent_ranges)
    last_close = closes[-1]
    if last_close <= 0:
        return True, "invalid price"

    avg_range_pct = (avg_range / last_close) * 100.0
    with state_lock:
        max_vol = float(state["max_volatility_pct"])

    if avg_range_pct > max_vol:
        return True, f"volatile avg range {avg_range_pct:.3f}% > {max_vol:.3f}%"

    last_range = ranges[-1]
    if avg_range > 0 and (last_range / avg_range) > MAX_LAST_CANDLE_SPIKE:
        return True, "last candle spike (rug-pull style move)"

    # Choppy/unstable: too many direction flips in recent candles.
    flips = 0
    prev_dir = None
    for o, c in zip(opens[-12:], closes[-12:]):
        d = "up" if c >= o else "down"
        if prev_dir and d != prev_dir:
            flips += 1
        prev_dir = d
    if flips >= MAX_CHOP_FLIPS:
        return True, f"choppy flips {flips}"

    # Avoid very tiny bodies with big wicks (indecision/noise).
    noisy = 0
    for o, c, h, l in zip(opens[-10:], closes[-10:], highs[-10:], lows[-10:]):
        rng = max(h - l, 1e-12)
        body = abs(c - o)
        if (body / rng) < 0.25:
            noisy += 1
    if noisy >= 6:
        return True, "noisy indecision candles"

    # Avoid weak/sideways move over recent closes.
    move_pct = (abs(closes[-1] - closes[-8]) / last_close) * 100.0
    if move_pct < 0.012:
        return True, "flat/sideways market"

    return False, ""


def score_candles(candles, interval, higher_direction=None):
    candles = closed_candles(candles, interval)
    if len(candles) < 30:
        return None

    try:
        opens = [float(c["open"]) for c in candles]
        closes = [float(c["close"]) for c in candles]
        highs = [float(c.get("max", c.get("high"))) for c in candles]
        lows = [float(c.get("min", c.get("low"))) for c in candles]
    except (KeyError, TypeError, ValueError):
        return None

    unstable, reason = is_unstable_market(opens, closes, highs, lows)
    if unstable:
        return {"unstable": True, "reason": reason}

    fast = ema(closes[-40:], 8)
    slow = ema(closes[-60:], 21)
    current_rsi = calculate_rsi(closes, 14)
    if fast is None or slow is None or current_rsi is None:
        return None

    with state_lock:
        min_ema_gap_pct = float(state["min_ema_gap_pct"])
    ema_gap_pct = abs(fast - slow) / max(abs(closes[-1]), 1e-12) * 100.0
    if ema_gap_pct < min_ema_gap_pct:
        return {"unstable": True, "reason": f"weak trend (EMA gap {ema_gap_pct:.3f}%)"}

    direction = "call" if fast > slow else "put"
    score = 25

    if (direction == "call" and closes[-1] > slow) or (
        direction == "put" and closes[-1] < slow
    ):
        score += 20

    if (direction == "call" and closes[-1] > closes[-4]) or (
        direction == "put" and closes[-1] < closes[-4]
    ):
        score += 15

    # RSI momentum gate (strict)
    if direction == "call" and 52 <= current_rsi <= 68:
        score += 15
    elif direction == "put" and 32 <= current_rsi <= 48:
        score += 15
    else:
        # RSI not in a clean momentum zone
        return None

    candle_range = max(highs[-1] - lows[-1], 1e-12)
    body_strength = abs(closes[-1] - opens[-1]) / candle_range
    candle_matches = (
        (direction == "call" and closes[-1] > opens[-1])
        or (direction == "put" and closes[-1] < opens[-1])
    )
    if not candle_matches:
        return None
    if body_strength < MIN_BODY_TO_RANGE_PCT:
        return None
    score += int(15 * min(body_strength, 1.0))

    # "Invert sales / pressure" gate: recent candles must support direction.
    recent = list(zip(opens[-4:], closes[-4:]))
    support = sum(1 for o, c in recent if (c >= o if direction == "call" else c <= o))
    if support < MIN_DIRECTIONAL_CANDLES:
        return None

    # Reject if latest candle goes strongly against direction (wick/reversal pressure = rug-pull trap)
    if direction == "call":
        upper_wick = highs[-1] - max(closes[-1], opens[-1])
        lower_wick = min(closes[-1], opens[-1]) - lows[-1]
        if upper_wick > abs(closes[-1] - opens[-1]) * MAX_OPPOSITE_WICK_RATIO:
            return None
        # also reject if bearish pressure dominates the candle
        if upper_wick > lower_wick * 1.8:
            return None
    else:
        lower_wick = min(closes[-1], opens[-1]) - lows[-1]
        upper_wick = highs[-1] - max(closes[-1], opens[-1])
        if lower_wick > abs(closes[-1] - opens[-1]) * MAX_OPPOSITE_WICK_RATIO:
            return None
        if lower_wick > upper_wick * 1.8:
            return None

    # Don't enter after an overextended move (late ape-in protection)
    last_move_pct = abs(closes[-1] - opens[-1]) / max(abs(closes[-1]), 1e-12) * 100.0
    avg_body_pct = (sum(abs(c - o) for o, c in zip(opens[-10:], closes[-10:])) / 10) / max(abs(closes[-1]), 1e-12) * 100.0
    if avg_body_pct > 0 and last_move_pct > avg_body_pct * 2.8:
        return {"unstable": True, "reason": "overextended candle (late entry risk)"}

    if higher_direction:
        if direction == higher_direction:
            score += 10
        else:
            return None  # reject trades against 5m direction

    return {
        "direction": direction,
        "score": max(0, min(100, score)),
        "interval": interval,
        "candle_start": int(candles[-1].get("from", candles[-1].get("at", 0))),
        "rsi": round(current_rsi, 1),
        "ema_gap_pct": round(ema_gap_pct, 4),
        "support_candles": support,
        "body_strength": round(body_strength, 3),
    }

# ---------- Market scan and trading ----------

def _normalize_payout_value(val):
    if val is None:
        return None
    if isinstance(val, str):
        val = val.strip().replace("%", "")
    try:
        p = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(p) or p <= 0:
        return None
    # Some APIs return 0.82 for 82%
    if 0 < p <= 1.5:
        p = p * 100
    if 1 <= p <= 120:
        return round(p, 1)
    return None


def get_open_binary_pairs():
    """Return (pairs, payout_map). payout_map[symbol]=payout% when available."""
    if api is None or not supported_symbols:
        return [], {}

    with state_lock:
        avoid_otc = bool(state["avoid_otc"])

    # ---- Pocket Option ----
    if BROKER == "POCKET_OPTION":
        payout_map = {}
        try:
            payouts = api.payouts() if hasattr(api, "payouts") else {}
        except Exception:
            payouts = {}
        if isinstance(payouts, dict):
            for k, v in payouts.items():
                sym = normalize_symbol(k)
                if not sym:
                    continue
                p = _normalize_payout_value(v)
                if p is not None:
                    payout_map[sym] = p

        # If payouts gave us nothing, fall back to supported symbols.
        source = payout_map.keys() if payout_map else supported_symbols
        pairs = []
        for sym in source:
            ns = normalize_symbol(sym)
            if not ns:
                continue
            if ns not in supported_symbols:
                continue
            if avoid_otc and "OTC" in ns.upper():
                continue
            if is_blacklisted(ns):
                continue
            pairs.append(ns)
        return sorted(set(pairs)), payout_map

    # ---- IQ Option ----
    data = api.get_all_init_v2()
    if not isinstance(data, dict):
        return [], {}

    pairs = set()
    payout_map = {}
    enabled_values = (True, 1, "1", "true", "True")

    for product in ("binary", "turbo"):
        product_data = data.get(product)
        if not isinstance(product_data, dict):
            continue
        actives = product_data.get("actives")
        if not isinstance(actives, dict):
            continue

        for active in actives.values():
            if not isinstance(active, dict):
                continue
            if active.get("enabled") not in enabled_values:
                continue
            if active.get("is_suspended") in enabled_values:
                continue

            symbol = normalize_symbol(active.get("name"))
            if not symbol:
                continue
            if avoid_otc and "OTC" in symbol.upper():
                continue
            if symbol in supported_symbols and not is_blacklisted(symbol):
                pairs.add(symbol)
                # Try to read payout/profit percent from active metadata (best-effort).
                payout = None
                for key in ("profit", "payout", "profit_percent", "option_profit"):
                    payout = _normalize_payout_value(active.get(key))
                    if payout is not None:
                        break
                if payout is not None:
                    payout_map[symbol] = payout

    return sorted(pairs), payout_map


def _normalize_candle(c):
    if not isinstance(c, dict):
        return None
    # Common fields across APIs
    try:
        o = float(c.get("open", c.get("o")))
        cl = float(c.get("close", c.get("c")))
        h = float(c.get("high", c.get("max", c.get("h", max(o, cl)))))
        l = float(c.get("low", c.get("min", c.get("l", min(o, cl)))))
    except (TypeError, ValueError):
        return None
    t = c.get("time", c.get("from", c.get("at", c.get("timestamp", 0))))
    try:
        # ms timestamps
        t = int(float(t))
        if t > 10_000_000_000:
            t = t // 1000
    except Exception:
        t = 0
    return {"open": o, "close": cl, "max": h, "min": l, "from": t}


def _normalize_candles(raw):
    out = []
    if isinstance(raw, dict):
        # sometimes {"candles":[...]}
        for k in ("candles", "data", "history", "result"):
            if isinstance(raw.get(k), list):
                raw = raw.get(k)
                break
    if not isinstance(raw, (list, tuple)):
        return out
    for c in raw:
        nc = _normalize_candle(c)
        if nc:
            out.append(nc)
    return out


def get_candles(symbol, interval):
    if symbol not in supported_symbols:
        raise ValueError(f"Symbol not in active-code map: {symbol}")
    if api is None:
        raise ConnectionError("Broker connection is not active")

    if BROKER == "POCKET_OPTION":
        errors = []
        # Primary BinaryOptionsToolsV2 sync API: candles(asset, period, count)
        attempts = [
            ("candles", (symbol, interval, CANDLE_COUNT), {}),
            ("candles_many", ([symbol], interval), {"count": CANDLE_COUNT}),
            ("get_candles", (symbol, interval, CANDLE_COUNT), {}),
        ]
        for name, args, kwargs in attempts:
            fn = getattr(api, name, None)
            if fn is None:
                continue
            try:
                raw = fn(*args, **kwargs)
                candles = _normalize_candles(raw)
                if isinstance(raw, dict):
                    candles = _normalize_candles(raw.get(symbol) or raw)
                if candles:
                    return candles
            except Exception as e:
                errors.append(f"{name}: {e}")
        raise RuntimeError(f"Empty/unsupported candle response for {symbol}, {interval}s. {' | '.join(errors)[:250]}")

    # IQ Option
    if not api.check_connect():
        raise ConnectionError("IQ Option connection is not active")
    candles = api.get_candles(symbol, interval, CANDLE_COUNT, time.time())
    if not candles:
        raise RuntimeError(f"Empty candle response for {symbol}, {interval}s")
    return candles


def gate_scan_chart(symbol, five_min, one_min, two_min):
    """Gate 1/3: chart + trend quality. ANY fail => NO TRADE."""
    if not five_min or five_min.get("unstable"):
        return False, f"5m chart unsafe: {(five_min or {}).get('reason','no signal')}"
    if not one_min or one_min.get("unstable"):
        return False, f"1m chart unsafe: {(one_min or {}).get('reason','no signal')}"
    if not two_min or two_min.get("unstable"):
        return False, f"2m chart unsafe: {(two_min or {}).get('reason','no signal')}"
    return True, "chart ok"


def gate_market_safety(symbol):
    """Gate 2: market/pair safety (blacklist, bad history, payout). ANY fail => NO TRADE."""
    if is_blacklisted(symbol):
        return False, "pair blacklisted"
    blocked, why = is_pair_blocked_by_history(symbol)
    if blocked:
        return False, why
    payout = PAIR_PAYOUTS.get(symbol)
    if payout is not None and payout < MIN_PAYOUT_PCT:
        return False, f"low payout {payout:.0f}% < {MIN_PAYOUT_PCT}%"
    return True, "market ok"


def gate_signal_quality(symbol, signal):
    """Gate 3: signal quality/entry timing. ANY fail => NO TRADE."""
    with state_lock:
        min_agreement = int(state["min_agreement"])
        min_score = int(state["confidence"])
    hard_floor = max(min_score, MIN_SIGNAL_SCORE)
    if not signal:
        return False, "no signal"
    if signal.get("agreement", 0) < min_agreement:
        return False, f"weak agreement {signal.get('agreement',0)}/{min_agreement}"
    if signal.get("score", 0) < hard_floor:
        return False, f"score {signal.get('score',0)} < {hard_floor}"
    # Confirmation gate (anti-late/anti-noise)
    ok, count, required = confirm_signal(symbol, signal)
    if not ok:
        return False, f"waiting confirmation {count}/{required}"
    return True, "signal ok"


def make_signal(symbol):
    candle_sets = {interval: get_candles(symbol, interval) for interval in TIMEFRAMES}

    five_min = score_candles(candle_sets[300], 300)
    one_min = score_candles(candle_sets[60], 60)
    two_min = score_candles(candle_sets[120], 120)

    chart_ok, chart_reason = gate_scan_chart(symbol, five_min, one_min, two_min)
    if not chart_ok:
        # Save reason for /focus visibility
        signal_confirmation_cache.pop(symbol, None)
        return None

    # Require 5m trend alignment and multi-timeframe agreement for higher quality.
    candidates = []
    for result in (one_min, two_min, five_min):
        if not result or result.get("unstable"):
            continue
        if result["direction"] != five_min["direction"]:
            continue
        agrees = sum(
            1 for r in (one_min, two_min, five_min)
            if r and not r.get("unstable") and r["direction"] == result["direction"]
        )
        adjusted = dict(result)
        adjusted["agreement"] = agrees
        adjusted["score"] = min(100, result["score"] + (agrees - 1) * 5)
        candidates.append(adjusted)

    if not candidates:
        signal_confirmation_cache.pop(symbol, None)
        return None

    candidates.sort(key=lambda x: (x["agreement"], x["score"]), reverse=True)
    best = candidates[0]
    best["chart_reason"] = chart_reason
    return best


def confirm_signal(symbol, signal):
    """Require same direction on consecutive scans/candles before placing a trade."""
    with state_lock:
        required = int(state["signal_confirmations_required"])
    if required <= 1 or not signal:
        return True, required, required

    key = (signal["direction"], signal["interval"], signal["candle_start"])
    prev = signal_confirmation_cache.get(symbol)
    if prev and prev.get("key") == key:
        # Same candle seen again; don't increment, don't trade yet.
        count = int(prev.get("count", 1))
    elif prev and prev.get("direction") == signal["direction"] and prev.get("candle_start") != signal["candle_start"]:
        count = int(prev.get("count", 0)) + 1
    else:
        count = 1

    signal_confirmation_cache[symbol] = {
        "key": key,
        "direction": signal["direction"],
        "count": count,
        "candle_start": signal["candle_start"],
        "interval": signal["interval"],
        "updated": time.time(),
    }
    return count >= required, count, required


def evaluate_pair(symbol):
    """Multi-gate evaluation. ANY gate NO => no trade.

    Gates:
      1) Market/pair safety (rug/blacklist/bad history/low payout)
      2) Chart scan (volatility/chop/spike/flat/noise)
      3) Signal quality (direction/agreement/score/confirmation/entry timing)
    """
    try:
        ok, why = gate_market_safety(symbol)
        if not ok:
            signal_confirmation_cache.pop(symbol, None)
            return None, f"NO market-safety: {why}", -2

        signal = make_signal(symbol)
        if not signal:
            # make_signal already cleared confirmation cache when appropriate
            return None, "NO signal/chart: no clean setup", 0

        ok, why = gate_signal_quality(symbol, signal)
        reason = (
            f"{signal['direction'].upper()} score={signal['score']} "
            f"agree={signal.get('agreement',0)}/3 rsi={signal.get('rsi')} gap={signal.get('ema_gap_pct')}"
        )
        payout = PAIR_PAYOUTS.get(symbol)
        if payout is not None:
            reason += f" payout={payout:.0f}%"
        if not ok:
            return None, f"NO signal-gate: {why} | {reason}", 0

        return signal, f"PASS all gates | {reason}", int(signal.get("score", 0))
    except Exception as exc:
        return None, f"scan error: {str(exc)[:80]}", -1


def refresh_focus_pairs(open_pairs, force=False):
    global last_focus_refresh, focus_pairs, next_focus_shift_at

    now = time.time()
    if focus_pairs and now < next_focus_shift_at:
        # Keep only valid pairs while within the 5-10 min focus window.
        focus_pairs[:] = [p for p in focus_pairs if p in open_pairs and not is_blacklisted(p)]
        if focus_pairs:
            return
        # If everything became invalid, fall through to rebuild immediately.

    scheduled_shift = bool(focus_pairs) and not force and now >= next_focus_shift_at

    # On scheduled shift, rotate to a fresh set. On forced refill/initial fill, keep current valid ones.
    if scheduled_shift:
        previous = list(focus_pairs)
        focus_pairs[:] = []
    else:
        previous = []
        focus_pairs[:] = [p for p in focus_pairs if p in open_pairs and not is_blacklisted(p)]

    candidates = [p for p in open_pairs if p not in focus_pairs]
    # On scheduled shift, avoid immediately re-picking the same pairs when possible.
    if scheduled_shift:
        fresh = [p for p in candidates if p not in previous]
        candidates = fresh if len(fresh) >= FOCUS_PAIRS_MAX else candidates
    random.shuffle(candidates)
    candidates = candidates[:DISCOVERY_BATCH_SIZE]

    ranked = []
    # Re-evaluate current focus pairs first (for refill/initial case).
    for symbol in list(focus_pairs):
        signal, reason, score = evaluate_pair(symbol)
        focus_meta[symbol] = {
            "score": score,
            "agreement": (signal or {}).get("agreement", 0),
            "reason": reason,
            "updated": now,
            "signal": signal,
        }
        ranked.append((symbol, score, (signal or {}).get("agreement", 0), reason))

    # Discover/evaluate new candidates.
    for symbol in candidates:
        signal, reason, score = evaluate_pair(symbol)
        focus_meta[symbol] = {
            "score": score,
            "agreement": (signal or {}).get("agreement", 0),
            "reason": reason,
            "updated": now,
            "signal": signal,
        }
        ranked.append((symbol, score, (signal or {}).get("agreement", 0), reason))

    # Deduplicate, prefer higher agreement/score, deprioritize repeated losers.
    seen = set()
    unique = []
    for sym, score, agree, reason in ranked:
        if sym in seen:
            continue
        seen.add(sym)
        stats = symbol_stats.get(sym, {})
        penalty = int(stats.get("losses", 0)) * 10 + int(stats.get("rejects", 0)) * 3 + int(stats.get("consecutive_losses", 0)) * 12
        unique.append((sym, score - penalty, agree, score, reason))

    unique.sort(key=lambda x: (x[2], x[1], x[3]), reverse=True)
    new_focus = [sym for sym, *_ in unique[:FOCUS_PAIRS_MAX]]

    changed = new_focus != focus_pairs
    focus_pairs[:] = new_focus
    last_focus_refresh = now
    next_focus_shift_at = now + random.randint(FOCUS_REFRESH_MIN_SECONDS, FOCUS_REFRESH_MAX_SECONDS)

    if changed or scheduled_shift:
        shift_mins = max(1, int((next_focus_shift_at - now) / 60))
        lines = [f"Focus pairs {'shifted' if scheduled_shift else 'updated'} ({len(focus_pairs)}/{FOCUS_PAIRS_MAX}), next shift ~{shift_mins} min:"]
        for sym in focus_pairs:
            meta = focus_meta.get(sym, {})
            lines.append(f"- {sym}: {meta.get('reason','no data')}"[:300])
        log.info("\n".join(lines))
        with state_lock:
            verbose = state["tg_verbose"]
        if verbose:
            telegram_send("\n".join(lines))
        save_knowledge()


def rotate_bad_focus(symbol, reason):
    if symbol in focus_pairs:
        focus_pairs.remove(symbol)
    focus_meta[symbol] = {"score": 0, "agreement": 0, "reason": reason, "updated": time.time(), "signal": None}
    signal_confirmation_cache.pop(symbol, None)
    log.info("Rotated focus pair %s: %s", symbol, reason)

def _parse_place_result(result):
    """Normalize broker place-order response to (accepted, trade_id_or_reason)."""
    if isinstance(result, dict):
        for id_key in ("id", "trade_id", "deal_id", "order_id", "ticket"):
            if result.get(id_key) is not None:
                if result.get("success") is False or result.get("error"):
                    return False, result.get("error") or result.get("message") or str(result)[:300]
                return True, result.get(id_key)
        if result.get("success") is True:
            return True, result.get("message") or str(result)[:200]
        if result.get("error"):
            return False, result.get("error")
        return False, str(result)[:300]
    if isinstance(result, (tuple, list)):
        if len(result) >= 2:
            first, second = result[0], result[1]
            if isinstance(first, bool):
                return bool(first), second
            if first is not None and not isinstance(first, bool):
                if isinstance(second, str) and ("error" in second.lower() or "fail" in second.lower()):
                    return False, second
                return True, first
        if len(result) == 1:
            if result[0] is None:
                return False, "None"
            return True, result[0]
    if result is None:
        return False, "None"
    if isinstance(result, (int, str)):
        return True, result
    return False, str(result)[:300]


def _extract_pnl(result, stake=0.0, payout=None):
    """Extract numeric P/L from broker settlement result."""
    if result is None:
        return 0.0
    if isinstance(result, (int, float)):
        return float(result)
    if isinstance(result, str):
        s = result.strip().lower()
        if s in {"win", "won"}:
            return stake * (float(payout) / 100.0) if payout else 1.0
        if s in {"loss", "lost", "loose"}:
            return -abs(stake) if stake else -1.0
        if s in {"draw", "equal"}:
            return 0.0
        try:
            return float(s)
        except Exception:
            return 0.0
    if isinstance(result, dict):
        profit = result.get("profit")
        if profit is not None:
            try:
                return float(profit)
            except Exception:
                pass
        status = str(
            result.get("result")
            or result.get("status")
            or ("win" if getattr(result, "is_win", False) else ("loss" if getattr(result, "is_loss", False) else ""))
        ).lower()
        amount = result.get("amount", 0)
        try:
            amount_f = float(amount)
        except Exception:
            amount_f = 0.0
        if status in {"win", "won"}:
            if result.get("win") is not None:
                try:
                    return float(result["win"])
                except Exception:
                    pass
            if amount_f:
                return amount_f
            return stake * (float(payout) / 100.0) if payout else 1.0
        if status in {"loss", "lost", "loose"}:
            return -abs(amount_f) if amount_f else (-abs(stake) if stake else -1.0)
        if status in {"draw", "equal"}:
            return 0.0
    return 0.0


def place_trade(symbol, signal):
    reset_daily_stats()

    with state_lock:
        if state["paused"] or not state["auto_trade"] or state["active_trade"]:
            return
        if state["trades_today"] >= state["max_trades_day"]:
            return
        if state["losses_today"] >= state["max_losses_day"]:
            state["paused"] = True
            state["last_error"] = "Daily loss limit reached"
            failure_memory.append({
                "time": datetime.now(timezone.utc).isoformat(),
                "symbol": symbol,
                "reason": f"Daily max losses reached ({state['losses_today']}/{state['max_losses_day']})",
            })
            save_knowledge()
            telegram_send("Daily loss limit reached; trading paused. Knowledge saved.")
            return
        if state["consecutive_losses"] >= state["max_consecutive_losses"]:
            state["paused"] = True
            state["last_error"] = "Consecutive loss limit reached"
            save_knowledge()
            telegram_send("Consecutive loss limit reached; trading paused.")
            return
        if state["max_daily_drawdown"] > 0 and state["pnl_today"] <= -abs(state["max_daily_drawdown"]):
            state["paused"] = True
            state["last_error"] = f"Daily drawdown limit reached ({state['pnl_today']:.2f})"
            save_knowledge()
            telegram_send(f"Daily drawdown limit reached ({state['pnl_today']:.2f}); trading paused.")
            return
        now_ts = time.time()
        if now_ts < state["cooldown_until"]:
            return
        if signal["score"] < state["confidence"]:
            return
        if not can_place_real_trades():
            state["paused"] = True
            state["last_error"] = "Live trading blocked by safety settings"
            save_knowledge()
            telegram_send("Live trading blocked (safety settings). Demo-only mode is enabled.")
            return
        if BROKER == "POCKET_OPTION" and POCKET_DEMO_ONLY:
            demo = po_is_demo()
            if demo is False:
                state["paused"] = True
                state["last_error"] = "Pocket Option is LIVE but POCKET_DEMO_ONLY=true"
                save_knowledge()
                telegram_send("Blocked: Pocket Option session is LIVE but POCKET_DEMO_ONLY=true.")
                return

        state["active_trade"] = True

    broker_amount, broker_currency = broker_stake_amount()
    with state_lock:
        stake_ngn = state["stake_ngn"]

    expiry_minutes = signal["interval"] // 60
    if expiry_minutes not in (1, 2, 5):
        with state_lock:
            state["active_trade"] = False
        return

    entry_key = (symbol, signal["interval"], signal["candle_start"])
    if entry_key in seen_entries:
        with state_lock:
            state["active_trade"] = False
        return
    seen_entries.add(entry_key)

    payout = PAIR_PAYOUTS.get(symbol)
    payout_txt = f", payout={payout:.0f}%" if payout is not None else ""
    message = (
        f"Signal PASS (all gates): {symbol} {signal['direction'].upper()} "
        f"score={signal['score']}/100, agreement={signal.get('agreement', 0)}/3, "
        f"analysis={signal['interval']}s, expiry={expiry_minutes}m, RSI={signal['rsi']}{payout_txt}\n"
        f"Stake: NGN {stake_ngn:,.2f} -> {broker_amount:,.2f} {broker_currency} | {broker_label()}"
    )
    log.info(message.replace("\n", " | "))
    with state_lock:
        state["last_signal"] = message
    telegram_send(message)

    try:
        if BROKER == "POCKET_OPTION":
            seconds = expiry_minutes * 60
            action = "call" if signal["direction"] == "call" else "put"
            fn = getattr(api, "buy" if action == "call" else "sell", None)
            if fn is None:
                raise RuntimeError(f"Pocket Option client missing {action} method")
            result = run_with_timeout(fn, 30, symbol, float(broker_amount), seconds)
            log.info("Broker place response for %s: %r", symbol, result)
        else:
            result = run_with_timeout(api.buy, 20, broker_amount, symbol, signal["direction"], expiry_minutes)
            log.info("Broker buy response for %s: %r", symbol, result)

            # Fallback: some assets are digital-only on IQ Option.
            if isinstance(result, (tuple, list)) and len(result) >= 2 and not result[0]:
                err_text = str(result[1]).lower() if result[1] is not None else ""
                if "not found" in err_text or "not available" in err_text:
                    log.info("Trying digital buy fallback for %s", symbol)
                    try:
                        if hasattr(api, "buy_digital_spot"):
                            result = run_with_timeout(
                                api.buy_digital_spot,
                                20,
                                symbol,
                                broker_amount,
                                signal["direction"],
                                expiry_minutes,
                            )
                            log.info("Broker digital buy response for %s: %r", symbol, result)
                        else:
                            log.info("Digital buy fallback unavailable: buy_digital_spot not supported")
                    except Exception as dex:
                        log.warning("Digital buy fallback failed for %s: %s", symbol, dex)

        accepted, trade_id = _parse_place_result(result)
        if not accepted or trade_id is None:
            err_text = str(trade_id)
            low = err_text.lower()
            if "not found" in low or "not available" in low or ("asset" in low and "unavailable" in low):
                record_symbol_result(symbol, "rejects", err_text)
                blacklist_pair(symbol, NOT_FOUND_BLACKLIST_HOURS * 60, f"Rejected: {err_text}")
                telegram_send(
                    f"Order rejected for {symbol}; blacklisted {NOT_FOUND_BLACKLIST_HOURS}h. "
                    f"Response: {err_text[:300]}"
                )
                clear_consecutive_failures()
                return

            record_symbol_result(symbol, "rejects", err_text)
            failures = record_failure(f"Order rejected: {result!r}", symbol)
            telegram_send(
                f"Order rejected for {symbol} (not paused). "
                f"Response: {err_text[:300]}"
            )
            if failures >= MAX_CONSECUTIVE_FAILURES:
                telegram_send(
                    f"Bot failed {failures} times in a row. Saving knowledge and restarting."
                )
                os._exit(1)
            return

        clear_consecutive_failures()
        with state_lock:
            state["trades_today"] += 1
            trades_today = state["trades_today"]
        save_knowledge()
        telegram_send(f"Order accepted for {symbol}; trade ID: {trade_id} (trade {trades_today} today)")

        if BROKER == "POCKET_OPTION":
            win_result = run_with_timeout(
                api.check_win,
                max(90, expiry_minutes * 60 + 120),
                trade_id,
                timeout_seconds=expiry_minutes * 60 + 90,
            )
            log.info("Pocket Option check_win result for %s: %r", symbol, win_result)
            pnl = _extract_pnl(win_result, stake=float(broker_amount), payout=PAIR_PAYOUTS.get(symbol))
        else:
            pnl = float(run_with_timeout(api.check_win_v3, 600, trade_id))
        with state_lock:
            state["pnl_today"] += pnl
            if pnl < 0:
                state["losses_today"] += 1
                state["consecutive_losses"] = int(state.get("consecutive_losses", 0)) + 1
                cooldown_minutes = state["loss_cooldown_minutes"]
                state["cooldown_until"] = time.time() + (cooldown_minutes * 60)
                losses = state["losses_today"]
                max_losses = state["max_losses_day"]
                consecutive_losses = state["consecutive_losses"]
                max_consecutive_losses = state["max_consecutive_losses"]
                max_daily_drawdown = float(state["max_daily_drawdown"])
                pnl_today = state["pnl_today"]
                record_symbol_result(symbol, "losses", f"Loss P/L {pnl:.2f}")
                prior_losses = int(symbol_stats.get(symbol, {}).get("losses", 1))
                days = REPEAT_LOSS_BLACKLIST_DAYS if prior_losses >= 2 else LOSS_BLACKLIST_DAYS
                blacklist_pair(symbol, days * 24 * 60, f"Loss P/L {pnl:.2f}")
                failure_memory.append({
                    "time": datetime.now(timezone.utc).isoformat(),
                    "symbol": symbol,
                    "reason": f"Settled loss P/L {pnl:.2f}; blacklisted {days} days",
                })
                loss_note = f" (pair blacklisted {days} days)"
                pause_reason = ""
                if losses >= max_losses:
                    pause_reason = f"Daily loss limit reached ({losses}/{max_losses})"
                elif consecutive_losses >= max_consecutive_losses:
                    pause_reason = f"Consecutive loss limit reached ({consecutive_losses}/{max_consecutive_losses})"
                elif max_daily_drawdown > 0 and pnl_today <= -abs(max_daily_drawdown):
                    pause_reason = f"Daily drawdown limit reached ({pnl_today:.2f})"
            else:
                state["consecutive_losses"] = 0
                losses = state["losses_today"]
                max_losses = state["max_losses_day"]
                record_symbol_result(symbol, "wins", f"Win P/L {pnl:.2f}")
                loss_note = ""
                pause_reason = ""
            save_knowledge()

        telegram_send(
            f"Trade settled: {symbol}; reported P/L={pnl:.2f}. "
            f"Daily losses={losses}/{max_losses}{loss_note}"
        )

        if pause_reason:
            with state_lock:
                state["paused"] = True
                state["last_error"] = pause_reason
            failure_memory.append({
                "time": datetime.now(timezone.utc).isoformat(),
                "symbol": symbol,
                "reason": f"{pause_reason}; bot paused and knowledge saved",
            })
            save_knowledge()
            telegram_send(f"{pause_reason}; trading paused. Knowledge saved for next run.")

    except Exception as exc:
        log.exception("Trade or settlement error")
        err_low = str(exc).lower()
        benign = any(
            token in err_low
            for token in (
                "market is closed",
                "not active",
                "invalid asset",
                "insufficient",
                "minimum amount",
                "payout",
                "reopen",
            )
        )
        if benign:
            record_symbol_result(symbol, "rejects", str(exc)[:250])
            clear_consecutive_failures()
            rotate_bad_focus(symbol, f"order rejected: {str(exc)[:120]}")
            save_knowledge()
            telegram_send(f"Order rejected for {symbol} (bot stays active). {str(exc)[:250]}")
            return
        failures = record_failure(f"Trade/settlement error: {exc}", symbol)
        with state_lock:
            state["paused"] = True
        save_knowledge()
        telegram_send(
            f"Trade/settlement error (paused). {str(exc)[:250]} "
            f"Failures in a row: {failures}/{MAX_CONSECUTIVE_FAILURES}. "
            "Check broker history before /resume."
        )
        if failures >= MAX_CONSECUTIVE_FAILURES:
            telegram_send(
                "3 failures in a row reached. Knowledge saved to bot_knowledge.json. Restarting now."
            )
            os._exit(1)

    finally:
        with state_lock:
            state["active_trade"] = False
        save_knowledge()


def scanner_loop():
    open_pairs = []
    last_market_refresh = 0.0

    while True:
        try:
            reset_daily_stats()

            connected = False
            try:
                if api is None:
                    connected = False
                elif BROKER == "POCKET_OPTION":
                    connected = bool(api.is_connected()) if hasattr(api, "is_connected") else True
                else:
                    connected = bool(api.check_connect())
            except Exception:
                log.exception("Broker connection check failed")

            if not connected:
                with state_lock:
                    state["connected"] = False
                start_connection_attempt()
                open_pairs = []
                time.sleep(SCAN_SECONDS)
                continue

            with state_lock:
                state["connected"] = True

            if time.time() - last_market_refresh >= MARKET_REFRESH_SECONDS:
                try:
                    refreshed, payout_map = get_open_binary_pairs()
                except Exception:
                    log.exception("Could not refresh open Binary/Turbo pairs")
                    refreshed, payout_map = [], {}

                if refreshed:
                    open_pairs = refreshed
                    PAIR_PAYOUTS.clear()
                    PAIR_PAYOUTS.update(payout_map)
                    last_market_refresh = time.time()
                    log.info("Open supported Binary/Turbo pairs: %d (payout data: %d)", len(open_pairs), len(PAIR_PAYOUTS))
                else:
                    open_pairs = []
                    PAIR_PAYOUTS.clear()
                    last_market_refresh = time.time() - MARKET_REFRESH_SECONDS + 30

            if not open_pairs:
                time.sleep(SCAN_SECONDS)
                continue

            # Keep focus list updated and limited (max 6 by default).
            # The same 6 pairs are scanned for a 5-10 minute window, then shifted.
            refresh_focus_pairs(open_pairs)

            best_signal = None
            best_symbol = None
            with state_lock:
                threshold = state["confidence"]
                paused = state["paused"]
                cooldown_active = time.time() < state["cooldown_until"]

            if not paused and not cooldown_active:
                # Scan only focus pairs for speed/quality.
                for symbol in list(focus_pairs):
                    with state_lock:
                        if state["paused"] or time.time() < state["cooldown_until"]:
                            break
                    if symbol not in open_pairs or is_blacklisted(symbol):
                        rotate_bad_focus(symbol, "no longer tradable/blacklisted")
                        continue
                    blocked, why = is_pair_blocked_by_history(symbol)
                    if blocked:
                        rotate_bad_focus(symbol, why)
                        continue
                    try:
                        signal, reason, score = evaluate_pair(symbol)
                        focus_meta[symbol] = {
                            "score": score,
                            "agreement": (signal or {}).get("agreement", 0),
                            "reason": reason,
                            "updated": time.time(),
                            "signal": signal,
                        }

                        stats = symbol_stats.setdefault(
                            symbol,
                            {"wins": 0, "losses": 0, "rejects": 0, "last_reason": "", "misses": 0, "consecutive_losses": 0},
                        )
                        if not signal:
                            # Don't punish pairs that are only "waiting confirmation".
                            if "waiting confirmation" not in reason:
                                stats["misses"] = int(stats.get("misses", 0)) + 1
                            stats["last_reason"] = reason
                            symbol_stats[symbol] = stats
                            if stats["misses"] >= MAX_PAIR_MISSES and "waiting confirmation" not in reason:
                                rotate_bad_focus(symbol, f"no setup ({stats['misses']} misses): {reason}")
                                stats["misses"] = 0
                            continue

                        # Good setup found; reset misses.
                        stats["misses"] = 0
                        stats["last_reason"] = reason
                        symbol_stats[symbol] = stats

                        message = (
                            f"{symbol} {signal['direction'].upper()} "
                            f"score={signal['score']}/100 "
                            f"agree={signal.get('agreement',0)}/3 "
                            f"timeframe={signal['interval']}s"
                        )
                        with state_lock:
                            state["last_signal"] = message

                        if signal["score"] < threshold:
                            continue

                        if (
                            best_signal is None
                            or (signal.get("agreement", 0), signal["score"])
                            > (best_signal.get("agreement", 0), best_signal["score"])
                        ):
                            best_signal = signal
                            best_symbol = symbol

                    except ConnectionError:
                        log.exception("Connection lost while scanning %s", symbol)
                        with state_lock:
                            state["connected"] = False
                        best_signal = None
                        best_symbol = None
                        break
                    except Exception:
                        log.exception("Scan failed for %s", symbol)
                        record_symbol_result(symbol, "rejects", "scan failed")
                        rotate_bad_focus(symbol, "scan failed")

                # If focus got too small, refill on next loop.
                if len(focus_pairs) < FOCUS_PAIRS_MAX:
                    refresh_focus_pairs(open_pairs, force=True)

                if best_signal and best_symbol:
                    place_trade(best_symbol, best_signal)

            time.sleep(SCAN_SECONDS)

        except Exception as exc:
            log.exception("Scanner loop error")
            with state_lock:
                state["last_error"] = str(exc)[:300]
                state["connected"] = False
            time.sleep(10)


# ---------- Startup ----------

def main():
    load_knowledge()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Health server listening on 0.0.0.0:%s", PORT)

    threading.Thread(
        target=telegram_loop,
        name="telegram",
        daemon=True,
    ).start()

    start_connection_attempt()
    scanner_loop()


if __name__ == "__main__":
    main()
