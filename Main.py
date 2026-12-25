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
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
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
POCKET_SSID_CANDIDATES = os.getenv("POCKET_SSID_CANDIDATES", "").strip()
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

STRICT_ACTIVE = env_bool("STRICT_ACTIVE", DEMO_FRIENDLY)
ACTIVE_MODE = DEMO_FRIENDLY and STRICT_ACTIVE  # strict quality + frequent demo entries

def _env_default(name, strict_value, demo_value):
    if os.getenv(name) is not None:
        return None  # caller uses env_int/env_float normally
    return demo_value if DEMO_FRIENDLY else strict_value

def active_default(strict_value, demo_value, active_value):
    if ACTIVE_MODE:
        return active_value
    return demo_value if DEMO_FRIENDLY else strict_value

DEFAULT_STAKE_NGN = env_float("STAKE_NGN", env_float("STAKE", 16000.0))
DEFAULT_NGN_PER_USD = env_float("NGN_PER_USD", 1600.0)
# Safer, stricter defaults: stop bleeding on 1m noise, flat chop, and single-tick entries.
DEFAULT_CONFIDENCE = max(0, min(100, env_int("MIN_CONFIDENCE", active_default(92, 86, 84))))
DEFAULT_MIN_AGREEMENT = max(1, min(2, env_int("MIN_AGREEMENT", 2)))
MAX_TRADES_DAY = max(1, env_int("MAX_TRADES_DAY", active_default(2, 10, 12)))
MAX_LOSSES_DAY = max(1, env_int("MAX_LOSSES_DAY", active_default(1, 3, 3)))
LOSS_COOLDOWN_MINUTES = max(0, env_int("LOSS_COOLDOWN_MINUTES", active_default(60, 15, 15)))
SCAN_SECONDS = max(3, env_int("SCAN_SECONDS", 5 if ACTIVE_MODE else 10))
CONNECT_RETRY_SECONDS = max(10, env_int("CONNECT_RETRY_SECONDS", 30))
PORT = env_int("PORT", 10000)

# Pocket Option supported candle periods; 5m trend anchor + 1m confirmation.
# Increase candle count so 15m higher-timeframe bias actually has enough bars!
TIMEFRAMES = (60, 300)
CANDLE_COUNT = max(100, env_int("CANDLE_COUNT", 120))
MARKET_REFRESH_SECONDS = 300
LOSS_BLACKLIST_DAYS = max(1, env_int("LOSS_BLACKLIST_DAYS", 7))
REPEAT_LOSS_BLACKLIST_DAYS = max(7, env_int("REPEAT_LOSS_BLACKLIST_DAYS", 30))
NOT_FOUND_BLACKLIST_HOURS = max(1, env_int("NOT_FOUND_BLACKLIST_HOURS", 24))
MAX_CONSECUTIVE_FAILURES = max(1, env_int("MAX_CONSECUTIVE_FAILURES", 3))
MAX_VOLATILITY_PCT = env_float("MAX_VOLATILITY_PCT", _env_default("MAX_VOLATILITY_PCT", 0.08, 0.18))
MAX_LAST_CANDLE_SPIKE = env_float("MAX_LAST_CANDLE_SPIKE", 1.5)
MAX_CHOP_FLIPS = max(1, env_int("MAX_CHOP_FLIPS", active_default(4, 5, 5)))  # direction flips in recent candles
FOCUS_PAIRS_MAX = max(1, env_int("FOCUS_PAIRS_MAX", 1))
FOCUS_REFRESH_MIN_SECONDS = max(30, env_int("FOCUS_REFRESH_MIN_SECONDS", 120 if ACTIVE_MODE else 300))
FOCUS_REFRESH_MAX_SECONDS = max(FOCUS_REFRESH_MIN_SECONDS, env_int("FOCUS_REFRESH_MAX_SECONDS", 240 if ACTIVE_MODE else 600))
DISCOVERY_BATCH_SIZE = max(FOCUS_PAIRS_MAX, env_int("DISCOVERY_BATCH_SIZE", 12 if ACTIVE_MODE else 12))
MAX_PAIR_MISSES = max(1, env_int("MAX_PAIR_MISSES", 2 if ACTIVE_MODE else 2))
DEFAULT_TG_VERBOSE = env_bool("TG_VERBOSE", False)
KNOWLEDGE_FILE = os.getenv("KNOWLEDGE_FILE", "bot_knowledge.json")

# Stricter/smarter risk controls: daily drawdown is in ACCOUNT currency (USD on Pocket Option!).
_default_stake_account = (
    round(DEFAULT_STAKE_NGN / max(DEFAULT_NGN_PER_USD, 1.0), 2)
    if BROKER == "POCKET_OPTION"
    else DEFAULT_STAKE_NGN
)
MAX_DAILY_DRAWDOWN = env_float("MAX_DAILY_DRAWDOWN", round(_default_stake_account * 2.0, 2))
MAX_CONSECUTIVE_LOSSES = max(1, env_int("MAX_CONSECUTIVE_LOSSES", _env_default("MAX_CONSECUTIVE_LOSSES", 1, 2)))
SIGNAL_CONFIRMATIONS_REQUIRED = max(1, env_int("SIGNAL_CONFIRMATIONS", active_default(2, 2, 2)))
MIN_EMA_GAP_PCT = max(0.0, env_float("MIN_EMA_GAP_PCT", active_default(0.012, 0.010, 0.008)))  # minimum EMA8/EMA21 separation
AVOID_OTC = env_bool("AVOID_OTC", False)
OTC_EXTRA_QUALITY = max(0, env_int("OTC_EXTRA_QUALITY", 4))
OTC_MIN_PAYOUT_PCT = max(0, env_int("OTC_MIN_PAYOUT_PCT", 85))
ENTRY_WINDOW_SECONDS = max(0, min(60, env_int("ENTRY_WINDOW_SECONDS", 20)))  # 0 = disabled; else enter in first N sec of bar
MAX_CANDLE_STALENESS_MULT = max(1.5, env_float("MAX_CANDLE_STALENESS_MULT", 2.5))
ALLOW_STRONG_MODE = env_bool("ALLOW_STRONG_MODE", False)  # disabled: avoids buying RSI 72-80 extremes
MAX_PAIR_LOSSES_BEFORE_BLOCK = max(1, env_int("MAX_PAIR_LOSSES_BEFORE_BLOCK", 2))
DEMO_LOSS_COOLDOWN_HOURS = max(0.25, env_float("DEMO_LOSS_COOLDOWN_HOURS", 2.0))
ADAPTIVE_LEARNING = env_bool("ADAPTIVE_LEARNING", DEMO_FRIENDLY)
ADAPTIVE_MIN_SAMPLES = max(4, env_int("ADAPTIVE_MIN_SAMPLES", 6))

# Multi-gate "all checks must pass" filters (stricter / higher quality)
MIN_PAYOUT_PCT = max(0, env_int("MIN_PAYOUT_PCT", active_default(82, 82, 82)))  # skip low-payout trades (need ~55%+ WR at 82%)
MIN_DIRECTIONAL_CANDLES = max(1, min(5, env_int("MIN_DIRECTIONAL_CANDLES", 3)))  # recent pressure
MIN_BODY_TO_RANGE_PCT = max(0.0, min(1.0, env_float("MIN_BODY_TO_RANGE_PCT", 0.30)))
MAX_OPPOSITE_WICK_RATIO = max(0.5, env_float("MAX_OPPOSITE_WICK_RATIO", 1.0))
MIN_SIGNAL_SCORE = max(0, min(100, env_int("MIN_SIGNAL_SCORE", active_default(90, 84, 80))))  # hard floor independent of /confidence
DEFAULT_STRICT_QUALITY = max(0, min(100, env_int("STRICT_QUALITY_MIN", active_default(88, 84, 82))))
PAIR_PAYOUTS = {}  # symbol -> payout percent (best-effort, runtime)

STRATEGY_PLAYBOOK = [
    {
        "name": "Multi-timeframe trend confluence",
        "type": "trend_continuation",
        "when": "5m/2m/1m agree on direction (EMA8/EMA21).",
        "action": "Trade continuation only when EMA gap and candle body confirm.",
        "avoid": "No trade when timeframes disagree or EMA gap is flat.",
    },
    {
        "name": "Trend pullback continuation",
        "type": "pullback_resume",
        "when": "5m trend is clear; 1m pulls back toward EMA then resumes.",
        "action": "Allow entry after pullback resumes in trend direction (strict quality still required).",
        "avoid": "No late entry after an overextended candle.",
    },
    {
        "name": "Breakout momentum",
        "type": "breakout_momentum",
        "when": "Price breaks recent range with strong body and no big opposite wick.",
        "action": "Take only clean breakout candles; reject false/weak breaks.",
        "avoid": "No trade in tight chop or spike-only candles.",
    },
    {
        "name": "Strong trend momentum",
        "type": "trend_momentum",
        "when": "5m EMA stack + MACD force strong trend; RSI outside pristine zone but still with trend.",
        "action": "Secondary setup only: needs 15m bias match, 1m confirmation, quality floor.",
        "avoid": "No chase after overextended candle; auto-disabled if it keeps losing.",
    },
    {
        "name": "Mean reversion (range only)",
        "type": "mean_reversion",
        "when": "Market is ranging (not trending) and RSI is stretched.",
        "action": "Conservative reversion only when quality is high and risk is controlled.",
        "avoid": "Never fade a strong 5m trend.",
    },
    {
        "name": "No-trade risk rules",
        "type": "risk",
        "when": "News/unknown volatility, bad payout, low liquidity, or repeated pair losses.",
        "action": "Skip trade, rotate pair, cooldown/blacklist, preserve capital.",
        "avoid": "Never martingale; never revenge-trade after loss.",
    },
]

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
    if not (POCKET_SSID or POCKET_SSID_CANDIDATES or POCKET_PO_SESSION or (POCKET_EMAIL and POCKET_PASSWORD)) and not POCKET_TRY_DEMO:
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
    "strict_quality_min": DEFAULT_STRICT_QUALITY,
    "min_payout_pct": MIN_PAYOUT_PCT,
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
    "last_scan": "Starting scanner",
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
symbol_stats = {}  # symbol -> {"wins":0,"losses":0,"rejects":0,"last_reason":"","misses":0,"consecutive_losses":0,"rating":50,"recent":[]}
trade_journal = []  # last settled trades: {"time","symbol","direction","score","agreement","payout","rsi","gap","pnl","won"}
lesson_stats = {}  # "bucket_name:value" -> {"wins":N,"losses":N}
adaptive_state = {"score_delta": 0, "sample_size": 0, "win_rate": None, "updated_at": ""}
strategy_loss_streak = {}  # strategy -> consecutive losses since last win
focus_pairs = []  # current watched pairs
focus_meta = {}  # symbol -> {"score":0,"agreement":0,"reason":"","updated":ts}
last_focus_refresh = 0.0
next_focus_shift_at = 0.0
signal_confirmation_cache = {}  # symbol -> {"direction": str, "count": int, "candle_start": int, "interval": int}


def set_stage(stage):
    with state_lock:
        state["connection_stage"] = stage
    log.info("%s connection stage: %s", broker_label(), stage)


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
    global pair_blacklist, failure_memory, symbol_stats, trade_journal, lesson_stats, adaptive_state
    try:
        if not os.path.exists(KNOWLEDGE_FILE):
            return
        with open(KNOWLEDGE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        pair_blacklist = data.get("pair_blacklist", {}) or {}
        failure_memory = data.get("failure_memory", []) or []
        symbol_stats = data.get("symbol_stats", {}) or {}
        trade_journal = data.get("trade_journal", []) or []
        lesson_stats = data.get("lesson_stats", {}) or {}
        adaptive_state = data.get("adaptive_state", {}) or {
            "score_delta": 0, "sample_size": 0, "win_rate": None, "updated_at": ""
        }

        for st in symbol_stats.values():
            if isinstance(st, dict):
                st.setdefault("rating", 50)
                st.setdefault("recent", [])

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
            "Loaded knowledge: %d blacklisted pairs, %d symbol stats, %d journal entries, %d lessons, %d failure notes",
            len(pair_blacklist),
            len(symbol_stats),
            len(trade_journal),
            len(lesson_stats),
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
            "trade_journal": trade_journal[-120:],
            "lesson_stats": lesson_stats,
            "adaptive_state": adaptive_state,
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
        {
            "wins": 0, "losses": 0, "rejects": 0, "last_reason": "",
            "misses": 0, "consecutive_losses": 0, "win_streak": 0,
            "rating": 50, "recent": [], "last_win_ts": 0, "last_loss_ts": 0,
        },
    )
    stats.setdefault("rating", 50)
    stats.setdefault("recent", [])
    if result in stats:
        stats[result] = int(stats.get(result, 0)) + 1
    if result == "losses":
        stats["consecutive_losses"] = int(stats.get("consecutive_losses", 0)) + 1
        stats["win_streak"] = 0
        stats["rating"] = max(0, int(stats.get("rating", 50)) - 12)
        stats["last_loss_ts"] = time.time()
        stats["recent"] = (list(stats.get("recent", [])) + ["L"])[-10:]
    elif result == "wins":
        stats["consecutive_losses"] = 0
        stats["win_streak"] = int(stats.get("win_streak", 0)) + 1
        stats["rating"] = min(100, int(stats.get("rating", 50)) + 6)
        stats["last_win_ts"] = time.time()
        stats["recent"] = (list(stats.get("recent", [])) + ["W"])[-10:]
    elif result == "rejects":
        stats["rating"] = max(0, int(stats.get("rating", 50)) - 2)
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


def record_trade_lesson(symbol, signal, pnl, won, payout=None):
    """Learn from a settled trade: journal + condition buckets + adaptive score gate."""
    global adaptive_state, strategy_loss_streak
    try:
        sig = signal or {}
        direction = str(sig.get("direction", "?")).upper()
        score = int(sig.get("score", 0) or 0)
        agree = int(sig.get("agreement", 0) or 0)
        rsi = sig.get("rsi")
        gap = sig.get("ema_gap_pct")
        payout_val = payout if payout is not None else PAIR_PAYOUTS.get(symbol)
        hour = datetime.now(timezone.utc).hour

        score_b = "90+" if score >= 90 else ("85-89" if score >= 85 else "<85")
        payout_b = (
            "95+" if payout_val is not None and payout_val >= 95
            else ("85-94" if payout_val is not None and payout_val >= 85
                  else ("<85" if payout_val is not None else "unknown"))
        )
        strategy = str(sig.get("strategy", "trend_continuation") or "trend_continuation")
        buckets = {
            "direction": direction,
            "strategy": strategy,
            "score": score_b,
            "agreement": str(agree),
            "payout": payout_b,
            "hour_utc": f"{hour:02d}",
        }

        trade_journal.append({
            "time": datetime.now(timezone.utc).isoformat(),
            "symbol": symbol,
            "direction": direction,
            "strategy": strategy,
            "score": score,
            "agreement": agree,
            "payout": round(float(payout_val), 1) if payout_val is not None else None,
            "rsi": rsi,
            "gap": gap,
            "trend_stack": sig.get("trend_stack"),
            "macd_aligned": sig.get("macd_aligned"),
            "htf_bias": sig.get("htf_bias"),
            "pnl": round(float(pnl), 4),
            "won": bool(won),
            "buckets": buckets,
        })
        del trade_journal[:-120]

        for name, value in buckets.items():
            key = f"{name}:{value}"
            entry = lesson_stats.setdefault(key, {"wins": 0, "losses": 0})
            entry["wins" if won else "losses"] = int(entry.get("wins" if won else "losses", 0)) + 1

        # Strategy streak guard: 2 consecutive losses of the same strategy -> 30 min cool-down.
        prev_state = adaptive_state if isinstance(adaptive_state, dict) else {}
        cooldowns = dict(prev_state.get("strategy_cooldowns", {}) or {})
        if won:
            strategy_loss_streak[strategy] = 0
        else:
            strategy_loss_streak[strategy] = int(strategy_loss_streak.get(strategy, 0)) + 1
            if strategy_loss_streak[strategy] >= 2:
                cooldowns[strategy] = time.time() + 30 * 60
                strategy_loss_streak[strategy] = 0
                log.info("Strategy %s cooling down for 30 min after 2 consecutive losses", strategy)
        now_ts = time.time()
        cooldowns = {k: v for k, v in cooldowns.items() if float(v) > now_ts}

        # Adaptive gate adjustment from the most recent settled trades.
        recent = trade_journal[-20:]
        if len(recent) >= ADAPTIVE_MIN_SAMPLES:
            wr = sum(1 for t in recent if t.get("won")) / len(recent)
            if wr < 0.35:
                delta = -6
            elif wr < 0.50:
                delta = -3
            elif wr >= 0.75:
                delta = 2
            else:
                delta = 0
            adaptive_state = {
                "score_delta": delta,
                "sample_size": len(recent),
                "win_rate": round(wr, 3),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "strategy_cooldowns": cooldowns,
            }
        else:
            new_state = dict(prev_state)
            new_state["strategy_cooldowns"] = cooldowns
            adaptive_state = new_state
    except Exception:
        log.exception("Failed to record trade lesson")


def playbook_summary():
    lines = [f"Strategy playbook ({len(STRATEGY_PLAYBOOK)}):"]
    for s in STRATEGY_PLAYBOOK:
        lines.append(f"- {s['name']} [{s['type']}]: {s['action']}")
    lines.append("Rule: never martingale; no guaranteed wins; risk control first.")
    return "\n".join(lines)


def learn_summary():
    """Compact Telegram summary of what the bot has learned from settled trades."""
    lines = []
    ad = adaptive_state or {}
    if trade_journal:
        total = len(trade_journal)
        wins = sum(1 for t in trade_journal if t.get("won"))
        lines = [f"Learned from {total} trades | win rate {100.0 * wins / total:.1f}%"]
        if ad.get("win_rate") is not None:
            delta_val = int(ad.get("score_delta", 0) or 0)
            lines.append(
                f"Adaptive score gate: {delta_val:+d} ({'stricter' if delta_val < 0 else ('looser' if delta_val > 0 else 'neutral')}) "
                f"| last {ad.get('sample_size', 0)} trades, {100.0 * float(ad['win_rate']):.0f}% wins"
            )
        for group in ("strategy", "direction", "payout", "score", "agreement", "hour_utc"):
            rows = []
            for key, val in lesson_stats.items():
                if not key.startswith(group + ":"):
                    continue
                n = int(val.get("wins", 0)) + int(val.get("losses", 0))
                if n >= 2:
                    rows.append((100.0 * val.get("wins", 0) / n, n, key.split(":", 1)[1]))
            if rows:
                rows.sort(reverse=True)
                text = ", ".join(f"{v}={wr:.0f}%({n})" for wr, n, v in rows[:5])
                lines.append(f"{group}: {text}")
        strat_lines = []
        for sname in ("trend_continuation", "pullback_resume", "breakout_momentum", "trend_momentum"):
            w, l, wr = strategy_performance(sname)
            cooling, _ = strategy_cooling(sname)
            status = "COOLING" if cooling else "active"
            strat_lines.append(f"- {sname}: {w}W/{l}L ({100.0 * wr:.0f}%) [{status}]")
        lines.append("Strategies:")
        lines.extend(strat_lines)
        good = sorted(
            [(int(s.get("rating", 50)), sym) for sym, s in symbol_stats.items() if s.get("wins", 0) + s.get("losses", 0) >= 2],
            reverse=True,
        )
        if good:
            lines.append("Best pairs: " + ", ".join(f"{sym}={r}" for r, sym in good[:4]))
            lines.append("Worst pairs: " + ", ".join(f"{sym}={r}" for r, sym in good[-4:]))
    else:
        lines = ["No settled trades learned from yet."]

    lines.append("")
    lines.append(playbook_summary())
    return "\n".join(lines)


def journal_summary(limit=10):
    if not trade_journal:
        return "Trade journal is empty."
    lines = [f"Last {min(limit, len(trade_journal))} settled trades:"]
    for t in trade_journal[-limit:]:
        lines.append(
            f"- {t.get('time','')[:16]} {t.get('symbol','')} {t.get('direction','?')} "
            f"score={t.get('score','?')} agree={t.get('agreement','?')} "
            f"payout={t.get('payout')}% P/L={t.get('pnl',0):.2f} "
            f"{'WIN' if t.get('won') else 'LOSS'}"
        )
    return "\n".join(lines)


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
        f"Strict quality floor: {state['strict_quality_min']}/100 (active mode: {ACTIVE_MODE})\n"
        f"Min payout: {state.get('min_payout_pct', MIN_PAYOUT_PCT)}%\n"
        f"Min agreement: {min_agreement}/2 (5m + 1m)\n"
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
        f"Learned trades: {len(trade_journal)} | adaptive delta: {int((adaptive_state or {}).get('score_delta', 0) or 0):+d} (negative = stricter)\n"
        f"Active trade: {state['active_trade']}\n"
        f"Supported symbols: {len(supported_symbols)}\n"
        f"Last signal: {state['last_signal']}\n"
        f"Last scan: {state.get('last_scan', '') or 'None'}\n"
        f"Last error: {state['last_error'] or 'None'}"
    )


def parse_amount(value):
    return float(re.sub(r"[$%,,\sNnAaIiRr]", "", value.strip()))


def handle_command(text):
    global trade_journal, lesson_stats, adaptive_state, strategy_loss_streak
    parts = text.strip().split()
    if not parts:
        return "Commands: /status /stats /stake /rate /maxtrades /maxlosses /maxdd /maxconloss /cooldown /confidence /strict /activity /volatility /agreement /confirm /emagap /avoidotc /focus /notify /autotrade /signal /knowledge /learn /strategies /playbook /journal /forget /blacklist /clearblacklist /pause /resume"

    command = parts[0].split("@", 1)[0].lower()
    args = parts[1:]

    if command in {"/start", "/help"}:
        return (
            "Commands:\n"
            "/status\n/stats\n/signal\n/focus\n/knowledge\n/learn\n/strategies\n/playbook\n/journal\n/forget [all]\n/blacklist\n/clearblacklist\n"
            "/stake <ngn_amount>\n"
            "/rate <ngn_per_usd>\n"
            "/maxtrades <n>\n"
            "/maxlosses <n>\n"
            "/maxdd <amount>\n"
            "/maxconloss <n>\n"
            "/cooldown <minutes>\n"
            "/confidence <0-100>\n"
            "/strict <quality 0-100>\n"
            "/activity <active|balanced|sniper>\n"
            "/volatility <percent>\n"
            "/agreement <1-2>\n"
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
            with state_lock:
                last_scan = state.get("last_scan", "")
            return f"No focus pairs selected yet. {last_scan}".strip()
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
                    f"- {sym}: rating={st.get('rating',50)} losses={st.get('losses',0)} wins={st.get('wins',0)} "
                    f"rejects={st.get('rejects',0)} consec_losses={st.get('consecutive_losses',0)} recent={''.join(st.get('recent',[]))}"
                )
        if trade_journal:
            wins = sum(1 for t in trade_journal if t.get("won"))
            lines.append(f"Learned: {wins}/{len(trade_journal)} wins ({100.0 * wins / len(trade_journal):.1f}%). Use /learn for details.")
        return "\n".join(lines)[:3900]

    if command == "/learn":
        return learn_summary()

    if command == "/playbook":
        return playbook_summary()

    if command == "/strategies":
        lines = ["Strategy engine status (5m anchor + 1m confirmation + 15m bias):"]
        for sname in ("trend_continuation", "pullback_resume", "breakout_momentum", "trend_momentum"):
            w, l, wr = strategy_performance(sname)
            cooling, why = strategy_cooling(sname)
            status = f"COOLING ({why})" if cooling else "active"
            lines.append(f"- {sname}: {w}W/{l}L ({100.0 * wr:.0f}%) [{status}]")
        lines.append("Weak strategies auto-disable after 8+ trades below 32% win rate.")
        lines.append("Confluence: 5m trend stack + RSI zone/slope + strong close + MACD + 15m trend + 1m confirm.")
        return "\n".join(lines)

    if command == "/journal":
        try:
            limit = max(1, min(30, int(args[0]))) if args else 10
        except (TypeError, ValueError):
            limit = 10
        return journal_summary(limit)

    if command == "/forget":
        if args and args[0].lower() == "all":
            trade_journal = []
            lesson_stats = {}
            adaptive_state = {"score_delta": 0, "sample_size": 0, "win_rate": None, "updated_at": "", "strategy_cooldowns": {}}
            strategy_loss_streak.clear()
            symbol_stats.clear()
            pair_blacklist.clear()
            failure_memory.clear()
            save_knowledge()
            return "All learned stats, pair ratings, blacklist and failure memory cleared."
        trade_journal = []
        lesson_stats = {}
        adaptive_state = {"score_delta": 0, "sample_size": 0, "win_rate": None, "updated_at": "", "strategy_cooldowns": {}}
        strategy_loss_streak.clear()
        for st in symbol_stats.values():
            st["rating"] = 50
        save_knowledge()
        return "Learned trade lessons and adaptive gate reset (blacklist and pair records kept)."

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

    if command == "/strict":
        if not args:
            with state_lock:
                return f"Strict quality floor: {state['strict_quality_min']}/100"
        try:
            value = int(parse_amount(args[0]))
            if not 0 <= value <= 100:
                return "Strict quality must be 0-100."
            with state_lock:
                state["strict_quality_min"] = value
            return f"Strict quality floor set to {value}/100"
        except ValueError:
            return "Usage: /strict <0-100>"

    if command == "/activity":
        presets = {
            "active":   {"confidence": 78, "strict_quality_min": 72, "min_agreement": 2, "signal_confirmations_required": 1, "min_ema_gap_pct": 0.004, "min_payout_pct": 80},
            "balanced": {"confidence": 84, "strict_quality_min": 82, "min_agreement": 2, "signal_confirmations_required": 2, "min_ema_gap_pct": 0.008, "min_payout_pct": 80},
            "sniper":   {"confidence": 88, "strict_quality_min": 88, "min_agreement": 2, "signal_confirmations_required": 2, "min_ema_gap_pct": 0.010, "min_payout_pct": 85},
        }
        name = (args[0].lower() if args else "active")
        if name not in presets:
            return "Usage: /activity <active|balanced|sniper>"
        with state_lock:
            state.update(presets[name])
        return (
            f"Activity preset '{name}' applied: score>={presets[name]['confidence']}, "
            f"quality>={presets[name]['strict_quality_min']}, agree={presets[name]['min_agreement']}/2, "
            f"confirm={presets[name]['signal_confirmations_required']}, "
            f"ema_gap>={presets[name]['min_ema_gap_pct']}%, payout>={presets[name]['min_payout_pct']}%."
        )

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
                return f"Min agreement: {state['min_agreement']}/2 (5m + 1m)"
        try:
            value = int(parse_amount(args[0]))
            if value not in (1, 2):
                return "Agreement must be 1 or 2 (5m trend + 1m confirmation)."
            with state_lock:
                state["min_agreement"] = value
            return f"Min agreement set to {value}/2."
        except ValueError:
            return "Usage: /agreement <1-2>"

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
                    f"last_scan={state.get('last_scan', '')[:300]}\n"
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

            # Build account session candidates (SSID / ci_session / email+password) or guest try-demo.
            raw_candidates = [c.strip() for c in POCKET_SSID_CANDIDATES.split("||") if c.strip()]
            for extra in (POCKET_SSID, POCKET_PO_SESSION):
                if extra and extra not in raw_candidates:
                    raw_candidates.append(extra)
            if not raw_candidates and POCKET_EMAIL and POCKET_PASSWORD:
                if pocket_option_login is None:
                    raise RuntimeError("POCKET_EMAIL login needs the BinaryOptionsToolsV2 login helper")
                log.info("Logging into Pocket Option demo using POCKET_EMAIL")
                backend = (
                    POCKET_LOGIN_BACKEND
                    if POCKET_LOGIN_BACKEND in {"auto", "playwright", "capsolver", "2captcha", "nocaptchaai"}
                    else "auto"
                )
                raw_candidates.append(
                    pocket_option_login(
                        POCKET_EMAIL,
                        POCKET_PASSWORD,
                        demo=True,
                        backend=backend,
                        api_key=os.getenv("POCKET_CAPTCHA_API_KEY") or None,
                    )
                )

            normalized = []
            for rc in raw_candidates:
                nc = normalize_pocket_ssid(rc)
                if nc and nc not in normalized:
                    normalized.append(nc)

            use_guest_demo = not normalized and POCKET_TRY_DEMO
            set_stage("Creating Pocket Option client")

            candidate = None
            symbols = set()
            demo = None
            last_err = None
            attempts = [None] if use_guest_demo else normalized

            for idx, ssid in enumerate(attempts):
                attempt_client = None
                try:
                    if use_guest_demo:
                        log.info("Starting Pocket Option free guest demo session (no SSID required)")
                        try:
                            attempt_client = PocketOption.try_demo(POCKET_GUEST_TOKEN or None)
                        except Exception as guest_exc:
                            log.warning("Guest token failed (%s); starting a fresh guest demo session", guest_exc)
                            attempt_client = PocketOption.try_demo()
                    else:
                        log.info("Trying Pocket Option account session %d/%d", idx + 1, len(attempts))
                        attempt_client = PocketOption(ssid=ssid)

                    set_stage("Waiting for Pocket Option assets/payouts")
                    try:
                        attempt_client.wait_for_assets(timeout=30)
                    except Exception as e:
                        log.warning("wait_for_assets warning: %s", e)

                    attempt_symbols = set()
                    for _ in range(8):
                        try:
                            payouts = run_with_timeout(attempt_client.payouts, 15, timeout=10)
                            if isinstance(payouts, dict) and payouts:
                                attempt_symbols = {s for s in (normalize_symbol(k) for k in payouts.keys()) if s}
                            if not attempt_symbols and hasattr(attempt_client, "active_assets"):
                                assets = attempt_client.active_assets()
                                if isinstance(assets, list):
                                    for a in assets:
                                        if not isinstance(a, dict):
                                            continue
                                        for key in ("symbol", "name", "asset", "active_id"):
                                            s = normalize_symbol(a.get(key))
                                            if s:
                                                attempt_symbols.add(s)
                                                break
                            if attempt_symbols:
                                break
                        except Exception as e:
                            last_err = e
                        time.sleep(1)

                    if not attempt_symbols:
                        raise RuntimeError(f"Could not load Pocket Option symbols/payouts. Last error: {last_err}")

                    attempt_demo = None
                    try:
                        attempt_demo = bool(attempt_client.is_demo())
                    except Exception:
                        pass
                    if POCKET_DEMO_ONLY and attempt_demo is False:
                        raise RuntimeError("Pocket Option account is LIVE but POCKET_DEMO_ONLY=true. Refusing to trade.")

                    candidate = attempt_client
                    symbols = attempt_symbols
                    demo = attempt_demo
                    log.info("Pocket Option session %d/%d succeeded", idx + 1, len(attempts))
                    break
                except Exception as e:
                    last_err = e
                    log.warning("Pocket Option session attempt %d/%d failed: %s", idx + 1, len(attempts), e)
                    if attempt_client is not None:
                        try:
                            attempt_client.shutdown()
                        except Exception:
                            pass

            if candidate is None:
                raise RuntimeError(f"All Pocket Option session attempts failed. Last error: {last_err}")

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
    """SMA-seeded EMA (eliminates short-window seeding crossover bias)."""
    if len(values) < period or period <= 0:
        return None
    alpha = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def calculate_rsi(values, period=14):
    """Wilder's smoothed RSI (standard formula, far less noisy than SMA RSI)."""
    if len(values) < period + 1:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    avg_gain = sum(max(x, 0.0) for x in changes[:period]) / period
    avg_loss = sum(max(-x, 0.0) for x in changes[:period]) / period
    for ch in changes[period:]:
        gain = max(ch, 0.0)
        loss = max(-ch, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def ema_series(values, period):
    """Return SMA-seeded EMA series aligned to values[period-1:]."""
    if not values or len(values) < period or period <= 0:
        return []
    alpha = 2.0 / (period + 1.0)
    seed = sum(float(v) for v in values[:period]) / period
    out = [seed]
    for value in values[period:]:
        out.append(alpha * float(value) + (1.0 - alpha) * out[-1])
    return out


def macd_histogram(closes):
    """Return (macd, signal, histogram) using properly aligned EMA12 & EMA26."""
    if len(closes) < 35:
        return None
    e12 = ema_series(closes, 12)
    e26 = ema_series(closes, 26)
    # Align tail lengths: e12 has len-11 items, e26 has len-25 items.
    offset = len(e12) - len(e26)
    macd_line = [a - b for a, b in zip(e12[offset:], e26)]
    signal_line = ema_series(macd_line, 9)
    if not macd_line or not signal_line:
        return None
    return macd_line[-1], signal_line[-1], macd_line[-1] - signal_line[-1]


def aggregate_candles(candles, base_interval, target_interval):
    """Aggregate closed base candles into higher-timeframe OHLC buckets."""
    if not candles or target_interval <= base_interval:
        return list(candles or [])
    buckets = {}
    for c in candles:
        try:
            t = int(c.get("from", c.get("at", 0)))
            o = float(c["open"]); cl = float(c["close"])
            hi = float(c.get("max", c.get("high", max(o, cl))))
            lo = float(c.get("min", c.get("low", min(o, cl))))
        except (TypeError, ValueError, KeyError):
            continue
        if t <= 0:
            continue
        b = (t // target_interval) * target_interval
        cur = buckets.get(b)
        if cur is None:
            buckets[b] = {"from": b, "at": b, "open": o, "close": cl, "max": hi, "min": lo}
        else:
            cur["close"] = cl
            cur["max"] = max(cur["max"], hi)
            cur["min"] = min(cur["min"], lo)
    return [buckets[k] for k in sorted(buckets)]


def higher_tf_bias(five_min_candles):
    """15m trend bias built from 5m candles. Returns 'call', 'put' or None."""
    try:
        now = time.time()
        base = closed_candles(five_min_candles, 300)
        m15 = [c for c in aggregate_candles(base, 300, 900) if c["from"] + 900 <= now]
        if len(m15) < 20:
            return None
        closes = [float(c["close"]) for c in m15]
        fast = ema(closes, 8)
        slow = ema(closes, 21)
        if fast is None or slow is None:
            return None
        gap = abs(fast - slow) / max(abs(closes[-1]), 1e-12) * 100.0
        if gap < 0.004:
            return None
        return "call" if fast > slow else "put"
    except Exception:
        return None


def strategy_performance(strategy):
    """Return (wins, losses, win_rate) learned for a strategy name."""
    entry = lesson_stats.get(f"strategy:{strategy}", {}) if isinstance(lesson_stats, dict) else {}
    wins = int(entry.get("wins", 0) or 0)
    losses = int(entry.get("losses", 0) or 0)
    total = wins + losses
    return wins, losses, (wins / total if total else 0.0)


def strategy_cooling(strategy):
    """Auto-disable a strategy that keeps losing (recent streak or long-term win rate)."""
    cooldowns = (adaptive_state or {}).get("strategy_cooldowns", {}) if isinstance(adaptive_state, dict) else {}
    until = float(cooldowns.get(strategy, 0) or 0) if isinstance(cooldowns, dict) else 0.0
    if until > time.time():
        mins = max(1, int((until - time.time()) / 60))
        return True, f"strategy {strategy} cooling after consecutive losses (~{mins}m left)"
    wins, losses, wr = strategy_performance(strategy)
    total = wins + losses
    if total >= 8 and wr < 0.32:
        return True, f"strategy {strategy} cooling down ({wins}W/{losses}L)"
    return False, ""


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


def is_unstable_market(opens, closes, highs, lows, strict_chop=True):
    """Chart-safety gate: blocks volatile/spiky/choppy/flat/noisy markets.

    strict_chop=True applies chop/noise/flat vetoes to the 5m trend anchor;
    lower-timeframe confirmation only checks volatility and candle spikes.
    """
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

    if not strict_chop:
        return False, ""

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


def score_candles(candles, interval, higher_direction=None, strict_entry=True, strong_mode=False):
    """Score a timeframe. strict_entry applies the full entry vetoes to the 5m anchor;
    lower timeframes only confirm trend direction (no chop veto on 1m).
    strong_mode is a fallback anchor for powerful trends (EMA stack + MACD + wider RSI)
    used only when the pristine momentum-zone setup is unavailable."""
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

    unstable, reason = is_unstable_market(opens, closes, highs, lows, strict_chop=strict_entry)
    if unstable:
        return {"unstable": True, "reason": reason}

    # Reject stale candle feeds (e.g. cached/frozen history)
    last_ts = int(candles[-1].get("from", candles[-1].get("at", 0)))
    if last_ts > 0 and (time.time() - (last_ts + interval)) > interval * MAX_CANDLE_STALENESS_MULT:
        return {"unstable": True, "reason": "stale candle feed"}

    fast = ema(closes, 8)
    slow = ema(closes, 21)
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

    candle_range = max(highs[-1] - lows[-1], 1e-12)
    body_strength = abs(closes[-1] - opens[-1]) / candle_range
    recent = list(zip(opens[-4:], closes[-4:]))
    support = sum(1 for o, c in recent if (c >= o if direction == "call" else c <= o))

    # Smarter confluence features (trend stack, MACD, RSI slope, close location).
    ema50 = ema(closes[-60:], 50) if len(closes) >= 50 else None
    if ema50 is not None:
        trend_stack = (fast > slow > ema50) if direction == "call" else (fast < slow < ema50)
    else:
        trend_stack = None
    macd_hist = None
    try:
        m = macd_histogram(closes)
        if m:
            macd_hist = m[2]
    except Exception:
        macd_hist = None
    macd_aligned = None if macd_hist is None else ((macd_hist > 0) if direction == "call" else (macd_hist < 0))
    rsi_prev = calculate_rsi(closes[:-2], 14)
    rsi_slope = None if rsi_prev is None else (current_rsi - rsi_prev)
    close_location = ((closes[-1] - lows[-1]) / candle_range) if direction == "call" else ((highs[-1] - closes[-1]) / candle_range)

    if strict_entry:
        # RSI momentum gate (strict, 5m anchor). strong_mode widens the zone but
        # demands trend-stack + MACD confluence.
        if strong_mode:
            if trend_stack is not True and macd_aligned is not True:
                return None
            if direction == "call" and 50 <= current_rsi <= 80:
                score += 12
            elif direction == "put" and 20 <= current_rsi <= 50:
                score += 12
            else:
                return None
            min_body = max(0.25, MIN_BODY_TO_RANGE_PCT * 0.9)
            min_loc = 0.50
            slope_veto = 2.0
            ext_mult = 2.6
        else:
            if direction == "call" and 50 <= current_rsi <= 68:
                score += 15
            elif direction == "put" and 32 <= current_rsi <= 50:
                score += 15
            else:
                return None  # RSI overbought/oversold or weak momentum
            min_body = MIN_BODY_TO_RANGE_PCT
            min_loc = 0.35
            slope_veto = 4.0
            ext_mult = 2.8

        candle_matches = (
            (direction == "call" and closes[-1] > opens[-1])
            or (direction == "put" and closes[-1] < opens[-1])
        )
        if not candle_matches:
            return None
        if body_strength < min_body:
            return None
        score += int(15 * min(body_strength, 1.0))

        # Smart confluence vetoes: close must be in the strong half of the candle,
        # and RSI momentum must not be strongly fading against the trend.
        if close_location < min_loc:
            return None
        if rsi_slope is not None:
            if direction == "call" and rsi_slope < -slope_veto:
                return None
            if direction == "put" and rsi_slope > slope_veto:
                return None
            if (direction == "call" and rsi_slope > 0) or (direction == "put" and rsi_slope < 0):
                score += 3
        if trend_stack is True:
            score += 5
        if macd_aligned is True:
            score += 4
        if close_location >= 0.65:
            score += 3

        # "Invert sales / pressure" gate: recent candles must support direction.
        if support < MIN_DIRECTIONAL_CANDLES:
            return None

        # Reject if latest candle goes strongly against direction (wick/reversal pressure).
        if direction == "call":
            upper_wick = highs[-1] - max(closes[-1], opens[-1])
            lower_wick = min(closes[-1], opens[-1]) - lows[-1]
            if upper_wick > abs(closes[-1] - opens[-1]) * MAX_OPPOSITE_WICK_RATIO:
                return None
            if upper_wick > lower_wick * 1.8:
                return None
        else:
            lower_wick = min(closes[-1], opens[-1]) - lows[-1]
            upper_wick = highs[-1] - max(closes[-1], opens[-1])
            if lower_wick > abs(closes[-1] - opens[-1]) * MAX_OPPOSITE_WICK_RATIO:
                return None
            if lower_wick > upper_wick * 1.8:
                return None

        # Don't enter after an overextended move (late ape-in protection).
        last_move_pct = abs(closes[-1] - opens[-1]) / max(abs(closes[-1]), 1e-12) * 100.0
        avg_body_pct = (sum(abs(c - o) for o, c in zip(opens[-10:], closes[-10:])) / 10) / max(abs(closes[-1]), 1e-12) * 100.0
        if avg_body_pct > 0 and last_move_pct > avg_body_pct * ext_mult:
            return {"unstable": True, "reason": "overextended candle (late entry risk)"}
    else:
        # 1m confirmation: EMA trend + RSI leaning the right way + price above/below EMA.
        if direction == "call":
            if current_rsi < 48 or closes[-1] <= slow:
                return {"unstable": True, "reason": "1m confirmation weak"}
        else:
            if current_rsi > 52 or closes[-1] >= slow:
                return {"unstable": True, "reason": "1m confirmation weak"}
        score += 10

    if higher_direction:
        if direction == higher_direction:
            score += 10
        else:
            return None  # reject trades against 5m direction

    return {
        "direction": direction,
        "score": max(0, min(90 if strong_mode else 100, score)),
        "interval": interval,
        "candle_start": int(candles[-1].get("from", candles[-1].get("at", 0))),
        "rsi": round(current_rsi, 1),
        "ema_gap_pct": round(ema_gap_pct, 4),
        "support_candles": support,
        "body_strength": round(body_strength, 3),
        "trend_stack": trend_stack,
        "macd_aligned": macd_aligned,
        "rsi_slope": round(rsi_slope, 2) if rsi_slope is not None else None,
        "close_location": round(close_location, 3),
        "strategy_hint": "trend_momentum" if strong_mode else None,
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
            payouts = run_with_timeout(api.payouts, 15, timeout=10) if hasattr(api, "payouts") else {}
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
        # get_candles_advanced() is a fast single HTTP history call (~0.5s per timeframe).
        # candles_many() is a cached snapshot fallback; candles() opens a live tick feed
        # and can stall when scanning many pairs, so it is a last resort.
        attempts = [
            ("get_candles_advanced", (symbol, interval, CANDLE_COUNT * interval, int(time.time())), {}),
            ("candles_many", ([symbol], interval), {"count": CANDLE_COUNT, "timeout": 12}),
            ("candles", (symbol, interval, CANDLE_COUNT), {}),
        ]
        for name, args, kwargs in attempts:
            fn = getattr(api, name, None)
            if fn is None:
                continue
            try:
                raw = run_with_timeout(fn, 18, *args, **kwargs)
                candles = _normalize_candles(raw)
                if not candles and isinstance(raw, dict):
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


def gate_scan_chart(symbol, five_min, one_min):
    """Gate 1/3: chart + trend quality. 5m must be clean and 1m must confirm."""
    if not five_min or five_min.get("unstable"):
        return False, f"5m chart unsafe: {(five_min or {}).get('reason','no setup')}"
    if not one_min or one_min.get("unstable"):
        return False, f"1m confirmation: {(one_min or {}).get('reason','no setup')}"
    return True, "chart ok"


def gate_market_safety(symbol):
    """Gate 2: market/pair safety (blacklist, bad history, payout). ANY fail => NO TRADE."""
    if is_blacklisted(symbol):
        return False, "pair blacklisted"
    blocked, why = is_pair_blocked_by_history(symbol)
    if blocked:
        return False, why
    rating = int(symbol_stats.get(symbol, {}).get("rating", 50))
    if rating <= 15:
        return False, f"pair rating too low ({rating}/100)"
    with state_lock:
        min_payout = int(state.get("min_payout_pct", MIN_PAYOUT_PCT))
    is_otc = "OTC" in symbol.upper()
    if is_otc:
        min_payout = max(min_payout, OTC_MIN_PAYOUT_PCT)
    payout = PAIR_PAYOUTS.get(symbol)
    if payout is not None and payout < min_payout:
        return False, f"low payout {payout:.0f}% < {min_payout}%" + (" (OTC stricter)" if is_otc else "")
    return True, "market ok"


def compute_quality_score(symbol, signal):
    """Composite strictness score (0-100) from all signal quality factors.

    Caps bonus inflation so mediocre setups cannot leapfrog the strict floor.
    """
    if not signal:
        return 0.0
    base = float(signal.get("score", 0) or 0)
    q = base
    agree = int(signal.get("agreement", 0) or 0)
    q += (agree - 2) * 4
    q += min(4, max(-4, int(signal.get("support_candles", 0) or 0) - 3))
    q += float(signal.get("body_strength", 0) or 0) * 4
    gap = float(signal.get("ema_gap_pct", 0) or 0)
    q += 3 if gap >= 0.010 else (1 if gap >= 0.004 else -3)
    rsi = signal.get("rsi")
    if rsi is not None:
        try:
            rsi = float(rsi)
            if 40 <= rsi <= 70:
                q += 2
            elif rsi < 25 or rsi > 80:
                q -= 4
        except (TypeError, ValueError):
            pass
    payout = PAIR_PAYOUTS.get(symbol)
    if payout is not None:
        q += 4 if payout >= 90 else (2 if payout >= 80 else (-4 if payout < 75 else 0))
    rating = int(symbol_stats.get(symbol, {}).get("rating", 50))
    q -= max(0, 50 - rating) * 0.15

    # Smarter confluence adjustments (strategy, trend stack, MACD, RSI slope, 15m bias).
    strategy = signal.get("strategy", "trend_continuation")
    q += {"breakout_momentum": 3.0, "pullback_resume": 3.0, "trend_momentum": 2.0}.get(strategy, 1.0)
    if signal.get("trend_stack") is True:
        q += 3.0
    elif signal.get("trend_stack") is False:
        q -= 2.0
    if signal.get("macd_aligned") is True:
        q += 3.0
    elif signal.get("macd_aligned") is False:
        q -= 3.0
    slope = signal.get("rsi_slope")
    if slope is not None:
        try:
            slope = float(slope)
            if (signal.get("direction") == "call" and slope > 0) or (signal.get("direction") == "put" and slope < 0):
                q += 2.0
            elif abs(slope) > 3:
                q -= 2.0
        except (TypeError, ValueError):
            pass
    if signal.get("htf_bias") and signal.get("htf_bias") != "none":
        q += 3.0
    loc = signal.get("close_location")
    if loc is not None:
        try:
            if float(loc) >= 0.60:
                q += 2.0
        except (TypeError, ValueError):
            pass

    # Learned edge: penalize conditions that historically lose; reward those that win.
    if ADAPTIVE_LEARNING:
        for bname, bval in (
            ("strategy", strategy),
            ("direction", str(signal.get("direction", "?")).upper()),
        ):
            stat = lesson_stats.get(f"{bname}:{bval}", {}) if isinstance(lesson_stats, dict) else {}
            w = int(stat.get("wins", 0) or 0)
            l = int(stat.get("losses", 0) or 0)
            n = w + l
            if n >= 4:
                wr = w / n
                if wr < 0.35:
                    q -= 4.0
                elif wr >= 0.65:
                    q += 2.0
    # Prevent bonus stacking from inflating a weak base score into a passing setup.
    q = min(q, base + 8.0)
    return round(max(0.0, min(100.0, q)), 1)


def gate_signal_quality(symbol, signal):
    """Gate 3: signal quality/entry timing. ANY fail => NO TRADE."""
    with state_lock:
        min_agreement = int(state["min_agreement"])
        min_score = int(state["confidence"])
        strict_quality_min = int(state["strict_quality_min"])
        consecutive_losses = int(state.get("consecutive_losses", 0) or 0)
        losses_today = int(state.get("losses_today", 0) or 0)
    delta = 0
    if ADAPTIVE_LEARNING and int((adaptive_state or {}).get("sample_size", 0) or 0) >= ADAPTIVE_MIN_SAMPLES:
        delta = int((adaptive_state or {}).get("score_delta", 0) or 0)
    # delta<0 means recent results are poor -> raise the bar (stricter), never loosen it.
    hard_floor = max(70, min(99, min_score - delta))
    # Post-loss brake: after a loss demand more conviction; after multiple daily losses, more still.
    if consecutive_losses >= 1:
        hard_floor = min(99, hard_floor + 4)
    if losses_today >= 2:
        hard_floor = min(99, hard_floor + 2)
    if not signal:
        return False, "no signal"
    if signal.get("agreement", 0) < min_agreement:
        return False, f"weak agreement {signal.get('agreement',0)}/{min_agreement}"
    if signal.get("score", 0) < hard_floor:
        return False, f"score {signal.get('score',0)} < {hard_floor}"
    # Confirmation gate (anti-late/anti-noise); after a loss require 2-candle confirmation.
    ok, count, required = confirm_signal(symbol, signal, required_override=(2 if consecutive_losses >= 1 else None))
    if not ok:
        return False, f"waiting confirmation {count}/{required}"
    quality = compute_quality_score(symbol, signal)
    required_quality = strict_quality_min + (OTC_EXTRA_QUALITY if "OTC" in symbol.upper() else 0)
    if quality < required_quality:
        return False, f"quality {quality:.1f} < {required_quality}" + (" (OTC)" if "OTC" in symbol.upper() else "")
    return True, f"signal ok (quality {quality:.1f})"


def in_entry_window(now_ts=None):
    """True when within the first ENTRY_WINDOW_SECONDS of a new 1m candle."""
    if ENTRY_WINDOW_SECONDS <= 0 or ENTRY_WINDOW_SECONDS >= 60:
        return True
    ts = time.time() if now_ts is None else now_ts
    return (ts % 60.0) <= ENTRY_WINDOW_SECONDS


def make_signal(symbol):
    candle_sets = {interval: get_candles(symbol, interval) for interval in TIMEFRAMES}

    five_min = score_candles(candle_sets[300], 300, strict_entry=True)
    if five_min is None and ALLOW_STRONG_MODE:
        # Optional fallback anchor (disabled by default to avoid buying RSI extremes).
        five_min = score_candles(candle_sets[300], 300, strict_entry=True, strong_mode=True)
    one_min = score_candles(candle_sets[60], 60, higher_direction=(five_min or {}).get("direction"), strict_entry=False)

    chart_ok, chart_reason = gate_scan_chart(symbol, five_min, one_min)
    if not chart_ok:
        signal_confirmation_cache.pop(symbol, None)
        return {"_reject": chart_reason}

    # Always anchor the signal on 5m (interval=300) so noisy 1m can't hijack expiry to 60s!
    anchor_dir = five_min["direction"]
    agrees = sum(
        1 for r in (one_min, five_min)
        if r and not r.get("unstable") and r["direction"] == anchor_dir
    )
    if agrees < 2:
        signal_confirmation_cache.pop(symbol, None)
        return {"_reject": f"1m disagrees with 5m {anchor_dir}"}

    best = dict(five_min)
    best["agreement"] = agrees
    best["score"] = min(100, int(five_min["score"]) + 5)
    best["chart_reason"] = chart_reason

    # Higher-timeframe (15m built from 5m candles) trend filter.
    bias = higher_tf_bias(candle_sets[300])
    best["htf_bias"] = bias or "none"
    if bias and bias != anchor_dir:
        signal_confirmation_cache.pop(symbol, None)
        return {"_reject": f"15m trend opposes 5m {anchor_dir}"}
    if bias == anchor_dir:
        best["score"] = min(100, best["score"] + 4)

    # Classify the setup using 1m structure (smarter strategy selection).
    strategy = "trend_continuation"
    try:
        c1 = closed_candles(candle_sets[60], 60)
        if len(c1) >= 25:
            cl1 = [float(c["close"]) for c in c1]
            hi1 = [float(c.get("max", c.get("high"))) for c in c1]
            lo1 = [float(c.get("min", c.get("low"))) for c in c1]
            op1 = [float(c["open"]) for c in c1]
            e8 = ema(cl1, 8)
            e21 = ema(cl1, 21)
            latest = c1[-1]
            body = abs(cl1[-1] - op1[-1]) / max(hi1[-1] - lo1[-1], 1e-12)
            avg_body1 = sum(abs(c - o) for o, c in zip(op1[-10:], cl1[-10:])) / 10.0
            not_spike = avg_body1 <= 0 or abs(cl1[-1] - op1[-1]) <= avg_body1 * 2.0
            rsi1 = calculate_rsi(cl1, 14)
            if anchor_dir == "call":
                if e21 is not None and min(lo1[-3:]) <= e21 * 1.0025 and cl1[-1] > e21 and cl1[-1] > op1[-1] and (rsi1 is None or 40 <= rsi1 <= 62):
                    strategy = "pullback_resume"
                elif len(c1) >= 22 and cl1[-1] > max(hi1[-21:-1]) and body >= 0.50 and not_spike:
                    strategy = "breakout_momentum"
            else:
                if e21 is not None and max(hi1[-3:]) >= e21 * 0.9975 and cl1[-1] < e21 and cl1[-1] < op1[-1] and (rsi1 is None or 38 <= rsi1 <= 60):
                    strategy = "pullback_resume"
                elif len(c1) >= 22 and cl1[-1] < min(lo1[-21:-1]) and body >= 0.50 and not_spike:
                    strategy = "breakout_momentum"
    except Exception:
        strategy = "trend_continuation"
    if best.get("strategy_hint") == "trend_momentum":
        strategy = "trend_momentum"
    if strategy == "breakout_momentum":
        best["score"] = min(100, best["score"] + 4)
    elif strategy == "pullback_resume":
        best["score"] = min(100, best["score"] + 3)
    elif strategy == "trend_momentum":
        best["score"] = min(92, best["score"])
    best["strategy"] = strategy

    cooling, why = strategy_cooling(strategy)
    if cooling:
        signal_confirmation_cache.pop(symbol, None)
        return {"_reject": why}
    return best


def confirm_signal(symbol, signal, required_override=None):
    """Require same direction on consecutive scans/candles before placing a trade."""
    with state_lock:
        required = int(state["signal_confirmations_required"])
    if required_override is not None:
        required = max(required, int(required_override))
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
            return None, "NO signal/chart: missing candle data", 0
        if signal.get("_reject"):
            signal_confirmation_cache.pop(symbol, None)
            return None, f"NO signal/chart: {signal['_reject']}", 0

        ok, why = gate_signal_quality(symbol, signal)
        reason = (
            f"{signal['direction'].upper()} [{signal.get('strategy','trend_continuation')}] score={signal['score']} "
            f"agree={signal.get('agreement',0)}/2 rsi={signal.get('rsi')} gap={signal.get('ema_gap_pct')}"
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
    # Prioritize high-payout, high-rating pairs before spending candle API calls.
    def _quick_score(sym):
        pay = PAIR_PAYOUTS.get(sym) or 0
        rating = int(symbol_stats.get(sym, {}).get("rating", 50))
        return pay * 0.5 + rating * 0.5 + random.uniform(0, 12)

    candidates.sort(key=_quick_score, reverse=True)
    candidates = candidates[:DISCOVERY_BATCH_SIZE]

    ranked = []
    # Re-evaluate current focus pairs first (for refill/initial case).
    for symbol in list(focus_pairs) + candidates:
        try:
            signal, reason, score = evaluate_pair(symbol)
        except Exception as exc:
            signal, reason, score = None, f"scan error: {str(exc)[:100]}", -1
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
        rating = int(stats.get("rating", 50))
        penalty = (
            int(stats.get("losses", 0)) * 10
            + int(stats.get("rejects", 0)) * 3
            + int(stats.get("consecutive_losses", 0)) * 12
            + max(0, 50 - rating) // 2
        )
        bonus = max(0, rating - 50) // 3
        unique.append((sym, score - penalty + bonus, agree, score, reason))

    unique.sort(key=lambda x: (x[2], x[1], x[3]), reverse=True)
    new_focus = [sym for sym, *_ in unique[:FOCUS_PAIRS_MAX]]
    if not new_focus and open_pairs:
        # Always keep one valid pair in focus so the scanner stays active.
        new_focus = [sorted(open_pairs)[0]]

    passed = [f"{sym} ({reason[:80]})" for sym, score, agree, _, reason in unique if score >= 0 and "PASS" in reason]
    sample_reasons = [reason[:110] for *_, reason in unique[:3]]
    with state_lock:
        state["last_scan"] = (
            f"Checked {len(ranked)} pairs | best: {', '.join(sample_reasons) or 'none'}"
            + (f" | PASSED: {', '.join(passed[:2])}" if passed else "")
        )[:300]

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

    # Enter near the start of a new bar to avoid sloppy mid-candle fills.
    if not in_entry_window():
        log.info("Skipping %s entry: outside candle-open window (%ds)", symbol, ENTRY_WINDOW_SECONDS)
        with state_lock:
            state["active_trade"] = False
        return

    # Align expiry with 5m anchor: 5m for trend setups, 3m for confirmed pullbacks/breakouts.
    if signal.get("strategy") in ("pullback_resume", "breakout_momentum"):
        expiry_minutes = 3
    else:
        expiry_minutes = max(3, int(signal["interval"]) // 60)
    if expiry_minutes not in (1, 2, 3, 5):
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
        f"strategy={signal.get('strategy','trend_continuation')} "
        f"score={signal['score']}/100, agreement={signal.get('agreement', 0)}/2, "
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
                record_trade_lesson(symbol, signal, pnl, False, PAIR_PAYOUTS.get(symbol))
                prior_losses = int(symbol_stats.get(symbol, {}).get("losses", 1))
                if DEMO_FRIENDLY and prior_losses <= 1 and os.getenv("LOSS_BLACKLIST_DAYS") is None:
                    # Demo learning: short cooldown on first loss so the bot keeps gathering data.
                    blacklist_pair(
                        symbol,
                        int(DEMO_LOSS_COOLDOWN_HOURS * 60),
                        f"Loss P/L {pnl:.2f}; short demo cooldown",
                    )
                    ban_txt = f"{DEMO_LOSS_COOLDOWN_HOURS:g}h"
                else:
                    days = REPEAT_LOSS_BLACKLIST_DAYS if prior_losses >= 2 else LOSS_BLACKLIST_DAYS
                    blacklist_pair(symbol, days * 24 * 60, f"Loss P/L {pnl:.2f}")
                    ban_txt = f"{days} days"
                failure_memory.append({
                    "time": datetime.now(timezone.utc).isoformat(),
                    "symbol": symbol,
                    "reason": f"Settled loss P/L {pnl:.2f}; blacklisted {ban_txt}",
                })
                loss_note = f" (pair blacklisted {ban_txt})"
                pause_reason = ""
                if losses >= max_losses:
                    pause_reason = f"Daily loss limit reached ({losses}/{max_losses})"
                elif consecutive_losses >= max_consecutive_losses:
                    pause_reason = f"Consecutive loss limit reached ({consecutive_losses}/{max_consecutive_losses})"
                elif max_daily_drawdown > 0 and pnl_today <= -abs(max_daily_drawdown):
                    pause_reason = f"Daily drawdown limit reached ({pnl_today:.2f})"
            elif pnl == 0:
                # Draw / tie (or unparseable result): NEVER record a draw as a WIN!
                losses = state["losses_today"]
                max_losses = state["max_losses_day"]
                loss_note = " (draw/flat — not counted as win)"
                pause_reason = ""
            else:
                state["consecutive_losses"] = 0
                losses = state["losses_today"]
                max_losses = state["max_losses_day"]
                record_symbol_result(symbol, "wins", f"Win P/L {pnl:.2f}")
                record_trade_lesson(symbol, signal, pnl, True, PAIR_PAYOUTS.get(symbol))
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
                "duration",
                "expiration",
                "expiry",
                "timeframe",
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
                with state_lock:
                    state["last_scan"] = "Waiting for open Pocket Option payout list"
                time.sleep(SCAN_SECONDS)
                continue

            # Keep focus list updated and rotated (1 pair at a time by default).
            try:
                refresh_focus_pairs(open_pairs)
            except Exception as exc:
                log.exception("Focus refresh error")
                with state_lock:
                    state["last_scan"] = f"Focus refresh error: {str(exc)[:200]}"
                if not focus_pairs:
                    focus_pairs[:] = [sorted(open_pairs)[0]]
                time.sleep(SCAN_SECONDS)
                continue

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
                            f"strategy={signal.get('strategy','trend_continuation')} "
                            f"score={signal['score']}/100 "
                            f"agree={signal.get('agreement',0)}/2 "
                            f"timeframe={signal['interval']}s"
                        )
                        with state_lock:
                            state["last_signal"] = message

                        if signal["score"] < threshold:
                            with state_lock:
                                state["last_scan"] = f"{symbol} below score floor ({signal['score']} < {threshold}) | {reason}"[:300]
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
