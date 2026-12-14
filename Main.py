import logging
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from iqoptionapi.stable_api import IQ_Option


# ---------------- Configuration ----------------

def env_bool(name, default=False):
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {
        "1", "true", "yes", "on"
    }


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


IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()
IQ_PASSWORD = os.getenv("IQ_PASSWORD", "")
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

BALANCE_MODE = os.getenv("IQ_BALANCE", "PRACTICE").strip().upper()
AUTO_TRADE = env_bool("AUTO_TRADE", False)
AUTO_TRADE_REAL = env_bool("AUTO_TRADE_REAL", False)

DEFAULT_STAKE = env_float("STAKE", 1.0)
MIN_CONFIDENCE = max(0, min(100, env_int("MIN_CONFIDENCE", 50)))
MAX_TRADES_DAY = max(1, env_int("MAX_TRADES_DAY", 5))
MAX_LOSSES_DAY = max(1, env_int("MAX_LOSSES_DAY", 2))
SCAN_SECONDS = max(5, env_int("SCAN_SECONDS", 10))
PORT = env_int("PORT", 10000)

TIMEFRAMES = (60, 120, 300)
CANDLE_COUNT = 80
MARKET_REFRESH_SECONDS = 300

if BALANCE_MODE not in {"PRACTICE", "REAL"}:
    raise ValueError("IQ_BALANCE must be PRACTICE or REAL")
if BALANCE_MODE == "REAL" and not AUTO_TRADE_REAL:
    raise ValueError("Real mode requires AUTO_TRADE_REAL=true")
if DEFAULT_STAKE <= 0:
    raise ValueError("STAKE must be positive")
if not IQ_EMAIL or not IQ_PASSWORD:
    raise RuntimeError("Set IQ_EMAIL and IQ_PASSWORD as environment secrets")
if not TG_TOKEN or not TG_CHAT_ID:
    raise RuntimeError(
        "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID as environment secrets"
    )


# ---------------- Logging and shared state ----------------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("iqbot")

state_lock = threading.RLock()
state = {
    "connected": False,
    "paused": False,
    "stake": DEFAULT_STAKE,
    "confidence": MIN_CONFIDENCE,
    "balance_mode": BALANCE_MODE,
    "auto_trade": AUTO_TRADE,
    "active_trade": False,
    "last_signal": "No signal scanned yet",
    "last_error": "",
    "trades_today": 0,
    "losses_today": 0,
    "pnl_today": 0.0,
    "day": datetime.now(timezone.utc).date().isoformat(),
}

seen_entries = set()
api = None
supported_symbols = set()


def reset_daily_stats_if_needed():
    today = datetime.now(timezone.utc).date().isoformat()
    with state_lock:
        if state["day"] != today:
            state["day"] = today
            state["trades_today"] = 0
            state["losses_today"] = 0
            state["pnl_today"] = 0.0


# ---------------- Telegram ----------------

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
        return (
            f"Connected: {state['connected']}\n"
            f"Mode: {state['balance_mode']}\n"
            f"Auto-trade enabled: {state['auto_trade']}\n"
            f"Paused: {state['paused']}\n"
            f"Stake: {state['stake']}\n"
            f"Minimum score: {state['confidence']}/100\n"
            f"Trades today: {state['trades_today']}/{MAX_TRADES_DAY}\n"
            f"Losses today: {state['losses_today']}/{MAX_LOSSES_DAY}\n"
            f"Today's reported P/L: {state['pnl_today']:.2f}\n"
            f"Active trade: {state['active_trade']}\n"
            f"Supported symbols: {len(supported_symbols)}\n"
            f"Last signal: {state['last_signal']}"
        )


def parse_number_argument(value):
    cleaned = re.sub(r"[$%,]", "", value.strip())
    return float(cleaned)


def handle_telegram_command(text):
    parts = text.strip().split()
    if not parts:
        return "Commands: /status /stats /stake /confidence /signal /pause /resume"

    command = parts[0].split("@", 1)[0].lower()
    args = parts[1:]

    if command in {"/start", "/help"}:
        return (
            "Commands:\n"
            "/status — bot status\n"
            "/stats — daily counts and P/L\n"
            "/stake — show stake\n"
            "/stake <amount> — set stake (2, $2, or 2$)\n"
            "/stake reset — restore default stake\n"
            "/confidence — show minimum score\n"
            "/confidence <0-100> — set minimum score (60 or 60%)\n"
            "/signal — last scanned signal\n"
            "/pause — pause new trades\n"
            "/resume — resume scanning/trading"
        )

    if command == "/status":
        return status_text()

    if command == "/stats":
        reset_daily_stats_if_needed()
        with state_lock:
            return (
                f"UTC day: {state['day']}\n"
                f"Trades: {state['trades_today']}/{MAX_TRADES_DAY}\n"
                f"Losses: {state['losses_today']}/{MAX_LOSSES_DAY}\n"
                f"Reported P/L: {state['pnl_today']:.2f}"
            )

    if command == "/signal":
        with state_lock:
            return state["last_signal"]

    if command == "/stake":
        if not args:
            with state_lock:
                return f"Stake: {state['stake']}"
        if args[0].lower() == "reset":
            with state_lock:
                state["stake"] = DEFAULT_STAKE
                return f"Stake reset to {DEFAULT_STAKE}"
        try:
            amount = parse_number_argument(args[0])
            if not math.isfinite(amount) or amount <= 0:
                return "Stake must be a positive finite number."
            with state_lock:
                state["stake"] = amount
            return f"Stake set to {amount}"
        except ValueError:
            return "Usage: /stake <positive amount>"

    if command == "/confidence":
        if not args:
            with state_lock:
                return f"Minimum strategy score: {state['confidence']}/100"
        try:
            value = parse_number_argument(args[0])
            if not math.isfinite(value) or not value.is_integer():
                return "Confidence must be a whole number from 0 to 100."
            value = int(value)
            if not 0 <= value <= 100:
                return "Confidence must be between 0 and 100."
            with state_lock:
                state["confidence"] = value
            return f"Minimum strategy score set to {value}/100"
        except ValueError:
            return "Usage: /confidence <0-100>"

    if command == "/pause":
        with state_lock:
            state["paused"] = True
        return "Paused: no new trades will be placed."

    if command == "/resume":
        with state_lock:
            state["paused"] = False
        return "Resumed. Auto-trading still follows the configured settings."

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

                telegram_send(handle_telegram_command(message.get("text", "")))

        except Exception:
            log.exception("Telegram polling failed")
            time.sleep(5)


# ---------------- Render health endpoint ----------------

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        reset_daily_stats_if_needed()

        if self.path not in {"/", "/health", "/stats"}:
            self.send_error(404)
            return

        with state_lock:
            if self.path == "/health":
                body = "OK\n"
            else:
                body = (
                    f"connected={state['connected']}\n"
                    f"mode={state['balance_mode']}\n"
                    f"supported_symbols={len(supported_symbols)}\n"
                    f"trades_today={state['trades_today']}\n"
                    f"losses_today={state['losses_today']}\n"
                    f"pnl_today={state['pnl_today']:.2f}\n"
                    f"active_trade={state['active_trade']}\n"
                    f"last_error={state['last_error'][:300]}\n"
                )

        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        return


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Health server listening on 0.0.0.0:%s", PORT)


# ---------------- Strategy scoring ----------------

def ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def rsi(values, period=14):
    if len(values) < period + 1:
        return None

    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    recent = changes[-period:]
    gains = sum(max(change, 0.0) for change in recent) / period
    losses = sum(max(-change, 0.0) for change in recent) / period

    if losses == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + gains / losses))


def candle_value(candle, *keys):
    for key in keys:
        value = candle.get(key)
        if value is not None:
            return float(value)
    raise KeyError(f"Missing candle field: {keys}")


def only_closed_candles(candles, interval):
    now = time.time()
    closed = []

    for candle in candles or []:
        try:
            start = candle.get("from", candle.get("at"))
            if start is None:
                continue
            start = int(start)
            if start + interval <= now:
                closed.append(candle)
        except (TypeError, ValueError, AttributeError):
            continue

    return sorted(
        closed,
        key=lambda item: int(item.get("from", item.get("at", 0))),
    )


def score_candles(candles, interval, higher_timeframe_direction=None):
    candles = only_closed_candles(candles, interval)
    if len(candles) < 30:
        return None

    try:
        opens = [candle_value(candle, "open") for candle in candles]
        closes = [candle_value(candle, "close") for candle in candles]
        highs = [candle_value(candle, "max", "high") for candle in candles]
        lows = [candle_value(candle, "min", "low") for candle in candles]
    except (KeyError, TypeError, ValueError):
        return None

    fast = ema(closes[-40:], 8)
    slow = ema(closes[-60:], 21)
    current_rsi = rsi(closes, 14)
    if fast is None or slow is None or current_rsi is None:
        return None

    direction = "call" if fast > slow else "put"
    score = 25

    if (direction == "call" and closes[-1] > slow) or (
        direction == "put" and closes[-1] < slow
    ):
        score += 20

    if (direction == "call" and closes[-1] > closes[-4]) or (
        direction == "put" and closes[-1] < closes[-4]
    ):
        score += 20

    if direction == "call" and 50 <= current_rsi <= 70:
        score += 15
    elif direction == "put" and 30 <= current_rsi <= 50:
        score += 15

    candle_range = max(highs[-1] - lows[-1], 1e-12)
    body_strength = abs(closes[-1] - opens[-1]) / candle_range
    candle_matches = (
        (direction == "call" and closes[-1] > opens[-1])
        or (direction == "put" and closes[-1] < opens[-1])
    )
    if candle_matches:
        score += int(20 * min(body_strength, 1.0))

    if higher_timeframe_direction:
        score += 10 if direction == higher_timeframe_direction else -15

    score = max(0, min(100, score))
    candle_start = int(candles[-1].get("from", candles[-1].get("at", 0)))

    return {
        "direction": direction,
        "score": score,
        "interval": interval,
        "candle_start": candle_start,
        "rsi": round(current_rsi, 1),
    }


# ---------------- IQ Option API ----------------

def connect_iq():
    global api, supported_symbols

    candidate = IQ_Option(IQ_EMAIL, IQ_PASSWORD)
    result = candidate.connect()
    connected = result[0] if isinstance(result, tuple) else bool(result)

    if not connected:
        raise RuntimeError(f"IQ Option connection failed: {result}")
    if hasattr(candidate, "check_connect") and not candidate.check_connect():
        raise RuntimeError("IQ Option reports disconnected after login")

    candidate.change_balance(BALANCE_MODE)

    # Refresh the library's symbol-to-active-ID map before calling get_candles.
    try:
        candidate.update_ACTIVES_OPCODE()
        active_codes = candidate.get_all_ACTIVES_OPCODE()
    except Exception as exc:
        raise RuntimeError(
            f"Could not refresh IQ Option active-code map: {exc}"
        ) from exc

    if not isinstance(active_codes, dict) or not active_codes:
        raise RuntimeError("IQ Option returned an empty active-code map")

    supported_symbols = {
        str(symbol).strip()
        for symbol in active_codes
        if isinstance(symbol, str) and symbol.strip()
    }

    if not supported_symbols:
        raise RuntimeError("No usable symbols in IQ Option active-code map")

    api = candidate
    with state_lock:
        state["connected"] = True
        state["last_error"] = ""

    log.info(
        "Connected in %s mode; active-code map has %d symbols",
        BALANCE_MODE,
        len(supported_symbols),
    )
    telegram_send(
        f"Bot connected in {BALANCE_MODE} mode. "
        f"Supported symbols: {len(supported_symbols)}."
    )


def get_open_binary_pairs():
    """
    Fetch Binary/Turbo names without calling get_all_open_time(), which also
    requests Digital-market data. Keep only names supported by the API's
    refreshed active-code map.
    """
    if api is None or not supported_symbols:
        log.warning("Cannot scan: API or active-code map is not ready")
        return []

    try:
        data = api.get_all_init_v2()
    except Exception:
        log.exception("Could not fetch Binary/Turbo initialization data")
        return []

    if not isinstance(data, dict):
        log.warning("Binary/Turbo initialization data was empty or invalid")
        return []

    pairs = set()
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

            name = active.get("name")
            if not isinstance(name, str) or not name.strip():
                continue

            # Typical API form: "turbo.EURUSD" or "binary.EURUSD-OTC".
            parts = name.split(".", 1)
            symbol = parts[1].strip() if len(parts) == 2 else name.strip()

            if symbol in supported_symbols:
                pairs.add(symbol)
            else:
                log.debug(
                    "Skipping market symbol not in active-code map: %s",
                    symbol,
                )

    if not pairs:
        log.warning(
            "No open Binary/Turbo symbols matched the active-code map"
        )

    return sorted(pairs)


def get_market_candles(symbol, interval, count=CANDLE_COUNT):
    if symbol not in supported_symbols:
        raise ValueError(f"Symbol is not in active-code map: {symbol}")
    if api is None or not api.check_connect():
        raise ConnectionError("IQ Option connection is not active")

    candles = api.get_candles(symbol, interval, count, time.time())

    if not api.check_connect():
        raise ConnectionError("IQ Option disconnected during candle request")
    if not candles:
        raise RuntimeError(
            f"Empty candle response for {symbol}, interval={interval}"
        )

    return candles


def make_signal(symbol):
    candles_by_interval = {
        interval: get_market_candles(symbol, interval)
        for interval in TIMEFRAMES
    }

    five_minute = score_candles(candles_by_interval[300], 300)
    higher_direction = five_minute["direction"] if five_minute else None

    candidates = []
    for interval in TIMEFRAMES:
        confirmation = higher_direction if interval in (60, 120) else None
        result = score_candles(
            candles_by_interval[interval],
            interval,
            higher_timeframe_direction=confirmation,
        )
        if result:
            candidates.append(result)

    return max(candidates, key=lambda item: item["score"]) if candidates else None


def place_and_settle_trade(symbol, signal):
    reset_daily_stats_if_needed()

    with state_lock:
        if state["paused"] or not state["auto_trade"] or state["active_trade"]:
            return
        if state["trades_today"] >= MAX_TRADES_DAY:
            return
        if state["losses_today"] >= MAX_LOSSES_DAY:
            state["paused"] = True
            telegram_send("Daily loss limit reached; new trades paused.")
            return
        if signal["score"] < state["confidence"]:
            return

        stake = state["stake"]
        state["active_trade"] = True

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

    message = (
        f"Signal: {symbol} {signal['direction'].upper()} "
        f"score={signal['score']}/100, analysis={signal['interval']}s, "
        f"expiry={expiry_minutes}m, RSI={signal['rsi']}"
    )
    log.info(message)
    with state_lock:
        state["last_signal"] = message
    telegram_send(message)

    try:
        accepted, trade_id = api.buy(
            stake, symbol, signal["direction"], expiry_minutes
        )
        if not accepted:
            raise RuntimeError("Broker did not accept the order")

        with state_lock:
            state["trades_today"] += 1

        telegram_send(f"Order accepted for {symbol}; trade ID: {trade_id}")
        pnl = float(api.check_win_v3(trade_id))

        with state_lock:
            state["pnl_today"] += pnl
            if pnl < 0:
                state["losses_today"] += 1
            losses = state["losses_today"]

        telegram_send(
            f"Trade settled: {symbol}; reported P/L={pnl:.2f}. "
            f"Daily losses={losses}/{MAX_LOSSES_DAY}"
        )

    except Exception as exc:
        log.exception("Trade or settlement error")
        with state_lock:
            state["last_error"] = str(exc)[:300]
            state["paused"] = True
        telegram_send(
            "Trade/settlement error. New trades paused to avoid duplicate "
            "orders; inspect Render logs and broker history."
        )
    finally:
        with state_lock:
            state["active_trade"] = False


def scanner_loop():
    last_market_refresh = 0
    pairs = []

    while True:
        try:
            reset_daily_stats_if_needed()

            if api is None or not api.check_connect():
                with state_lock:
                    state["connected"] = False
                log.warning("IQ Option disconnected; reconnecting")
                connect_iq()
                last_market_refresh = 0
                pairs = []

            if time.time() - last_market_refresh >= MARKET_REFRESH_SECONDS:
                refreshed_pairs = get_open_binary_pairs()
                if refreshed_pairs:
                    pairs = refreshed_pairs
                    last_market_refresh = time.time()
                    log.info(
                        "Open, supported Binary/Turbo pairs: %d",
                        len(pairs),
                    )
                else:
                    pairs = []
                    # Retry in about 30 seconds rather than waiting five minutes.
                    last_market_refresh = time.time() - MARKET_REFRESH_SECONDS + 30

            if not pairs:
                log.info("No supported pairs available; retrying")
                time.sleep(SCAN_SECONDS)
                continue

            disconnected = False
            for symbol in pairs:
                with state_lock:
                    if state["paused"]:
                        break

                try:
                    signal = make_signal(symbol)
                    if not signal:
                        continue

                    with state_lock:
                        threshold = state["confidence"]
                        state["last_signal"] = (
                            f"{symbol} {signal['direction'].upper()} "
                            f"score={signal['score']}/100 "
                            f"timeframe={signal['interval']}s"
                        )

                    if signal["score"] >= threshold:
                        place_and_settle_trade(symbol, signal)

                except ConnectionError:
                    log.exception("Connection lost while scanning %s", symbol)
                    with state_lock:
                        state["connected"] = False
                    disconnected = True
                    break
                except Exception:
                    log.exception("Scan failed for %s", symbol)

            if disconnected:
                time.sleep(5)
            else:
                time.sleep(SCAN_SECONDS)

        except Exception as exc:
            log.exception("Scanner loop error")
            with state_lock:
                state["last_error"] = str(exc)[:300]
                state["connected"] = False
            time.sleep(10)


# ---------------- Startup ----------------

def main():
    start_health_server()
    threading.Thread(target=telegram_loop, daemon=True).start()
    connect_iq()

    telegram_send(
        "Bot started. Scanning Binary/Turbo markets on 1m, 2m, and 5m "
        "candles. Auto-trading is controlled by AUTO_TRADE."
    )
    scanner_loop()


if __name__ == "__main__":
    main()
