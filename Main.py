"""
IQ Option live-market SIGNAL bot (read-only; no order placement).

Market prices/candles come from the connected IQ Option feed. The API library
used here is community-maintained and unofficial. It is not guaranteed to work
and its maintainers explicitly warn against using it on a real-money account.

Set IQ_BALANCE=PRACTICE. Practice balance selection does not turn live market
prices into simulated prices; it keeps the account on the broker's practice
balance. This program never calls buy(), sell(), or any order-placement method.
"""

import os
import time
import json
import logging
import threading
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
from iqoptionapi.stable_api import IQ_Option


# ------------------------------ CONFIG -------------------------------------

def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()
IQ_PASSWORD = os.getenv("IQ_PASSWORD", "").strip()
IQ_BALANCE = os.getenv("IQ_BALANCE", "PRACTICE").strip().upper()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

# Comma-separated IQ Option forex symbols. Add/remove symbols to match
# instruments actually available on your IQ Option account.
DEFAULT_PAIRS = (
    "EURUSD,GBPUSD,USDJPY,USDCHF,USDCAD,AUDUSD,NZDUSD,"
    "EURGBP,EURJPY,EURCHF,EURCAD,EURAUD,EURNZD,"
    "GBPJPY,GBPCHF,GBPCAD,GBPAUD,GBPNZD,"
    "AUDJPY,AUDCAD,AUDCHF,AUDNZD,NZDJPY,NZDCAD,NZDCHF,"
    "CADJPY,CADCHF,CHFJPY"
)
PAIRS = [p.strip().upper() for p in os.getenv("IQ_PAIRS", DEFAULT_PAIRS).split(",") if p.strip()]

# Timeframes are seconds. Only use timeframes supported by IQ Option.
TIMEFRAMES = [
    int(x.strip())
    for x in os.getenv("TIMEFRAMES", "60,300,900").split(",")
    if x.strip().isdigit()
]
CANDLE_COUNT = int(os.getenv("CANDLE_COUNT", "120"))
SCAN_INTERVAL_SECONDS = int(os.getenv("SCAN_INTERVAL_SECONDS", "10"))
MIN_CONFIDENCE = float(os.getenv("MIN_CONFIDENCE", "70"))
SIGNAL_COOLDOWN_MINUTES = int(os.getenv("SIGNAL_COOLDOWN_MINUTES", "15"))
MAX_CANDLE_AGE_SECONDS = int(os.getenv("MAX_CANDLE_AGE_SECONDS", "100"))
STATE_FILE = os.getenv("STATE_FILE", "signal_state.json")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Prevent accidental real-money account selection. The bot is signals-only.
if IQ_BALANCE != "PRACTICE":
    raise RuntimeError(
        "For safety this signals-only build requires IQ_BALANCE=PRACTICE. "
        "It reads live broker prices but does not use a real-money balance."
    )

if not 50 <= MIN_CONFIDENCE <= 100:
    raise ValueError("MIN_CONFIDENCE must be between 50 and 100.")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("iq-live-signals")


# ------------------------------ TELEGRAM -----------------------------------

class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id
        self.session = requests.Session()
        self.offset = 0

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, message: str) -> bool:
        if not self.enabled:
            log.warning("Telegram not configured; message not sent.")
            return False
        try:
            response = self.session.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                data={
                    "chat_id": self.chat_id,
                    "text": message,
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            if not payload.get("ok"):
                log.error("Telegram API rejected message: %s", payload)
                return False
            return True
        except Exception:
            log.exception("Telegram send failed")
            return False

    def poll_commands(self) -> List[dict]:
        if not self.enabled:
            return []
        try:
            response = self.session.get(
                f"https://api.telegram.org/bot{self.token}/getUpdates",
                params={"offset": self.offset, "timeout": 1},
                timeout=5,
            )
            response.raise_for_status()
            payload = response.json()
            updates = payload.get("result", [])
            if updates:
                self.offset = updates[-1]["update_id"] + 1
            return updates
        except Exception as exc:
            log.debug("Telegram command polling: %s", exc)
            return []


# ------------------------------ IQ OPTION ----------------------------------

class IQMarket:
    def __init__(self):
        self.api: Optional[IQ_Option] = None
        self.lock = threading.RLock()

    def connect(self) -> None:
        if not IQ_EMAIL or not IQ_PASSWORD:
            raise RuntimeError("Set IQ_EMAIL and IQ_PASSWORD in your host environment.")
        log.info("Connecting to IQ Option market feed...")
        self.api = IQ_Option(IQ_EMAIL, IQ_PASSWORD)
        ok, reason = self.api.connect()
        if not ok:
            self.api = None
            raise ConnectionError(f"IQ Option login failed: {reason}")
        # The broker's PRACTICE balance is selected, but prices are from the
        # broker's live feed. No trades are ever placed by this program.
        try:
            self.api.change_balance("PRACTICE")
        except Exception as exc:
            log.warning("Could not explicitly select PRACTICE balance: %s", exc)
        log.info("Connected. Practice balance selected; live feed requested.")

    def ensure_connected(self) -> None:
        if self.api is None:
            self.connect()
            return
        try:
            if not self.api.check_connect():
                log.warning("IQ Option connection lost; reconnecting.")
                self.connect()
        except Exception:
            self.connect()

    def available_symbols(self) -> set:
        self.ensure_connected()
        try:
            mapping = self.api.get_all_ACTIVES_OPCODE()
            if isinstance(mapping, dict):
                return {str(k).upper() for k in mapping.keys()}
        except Exception:
            log.exception("Could not retrieve IQ Option active-symbol list.")
        return set()

    def start_streams(self) -> None:
        self.ensure_connected()
        for pair in PAIRS:
            for tf in TIMEFRAMES:
                try:
                    self.api.start_candles_stream(pair, tf, CANDLE_COUNT)
                    log.info("Started live candle stream: %s / %ss", pair, tf)
                except Exception as exc:
                    log.warning("Stream unavailable for %s %ss: %s", pair, tf, exc)

    def get_candles(self, pair: str, timeframe: int) -> Optional[pd.DataFrame]:
        self.ensure_connected()
        try:
            # Read the live websocket candle cache, not a generated/test feed.
            raw = self.api.get_realtime_candles(pair, timeframe)
            if not raw or raw is False:
                return None
            rows = []
            values = raw.values() if isinstance(raw, dict) else raw
            for c in values:
                if not isinstance(c, dict):
                    continue
                stamp = c.get("from", c.get("at"))
                if stamp is None:
                    continue
                rows.append({
                    "timestamp": int(stamp),
                    "open": float(c.get("open")),
                    "high": float(c.get("max", c.get("high"))),
                    "low": float(c.get("min", c.get("low"))),
                    "close": float(c.get("close")),
                    "volume": float(c.get("volume", 0) or 0),
                })
            if len(rows) < 60:
                return None
            df = pd.DataFrame(rows).drop_duplicates("timestamp").sort_values("timestamp")
            df = df.replace([np.inf, -np.inf], np.nan).dropna()
            if len(df) < 60:
                return None

            # Use completed candles only. A candle is complete when the next
            # timeframe boundary has passed.
            now = time.time()
            df = df[df["timestamp"] + timeframe <= now]
            if len(df) < 60:
                return None
            last_age = now - (float(df.iloc[-1]["timestamp"]) + timeframe)
            if last_age > MAX_CANDLE_AGE_SECONDS:
                log.warning("Stale feed: %s %ss last closed candle age %.1fs",
                            pair, timeframe, last_age)
                return None
            return df.tail(CANDLE_COUNT).reset_index(drop=True)
        except Exception as exc:
            log.warning("Live candle read failed for %s %ss: %s", pair, timeframe, exc)
            return None


# ------------------------------ ANALYSIS -----------------------------------

def calculate_indicators(df: pd.DataFrame) -> pd.DataFrame:
    x = df.copy()
    close = x["close"]
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    x["rsi"] = 100 - (100 / (1 + rs))
    x["ema9"] = close.ewm(span=9, adjust=False).mean()
    x["ema21"] = close.ewm(span=21, adjust=False).mean()
    x["ema50"] = close.ewm(span=50, adjust=False).mean()
    x["macd"] = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    x["macd_signal"] = x["macd"].ewm(span=9, adjust=False).mean()
    x["atr"] = pd.concat([
        x["high"] - x["low"],
        (x["high"] - close.shift()).abs(),
        (x["low"] - close.shift()).abs(),
    ], axis=1).max(axis=1).rolling(14).mean()
    x["atr_pct"] = x["atr"] / close.replace(0, np.nan) * 100
    return x.dropna()


def analyse(df: pd.DataFrame) -> Optional[dict]:
    x = calculate_indicators(df)
    if len(x) < 55:
        return None

    # Avoid extreme volatility and near-flat candles.
    last = x.iloc[-1]
    prev = x.iloc[-2]
    if not np.isfinite(last["atr_pct"]) or last["atr_pct"] <= 0:
        return None
    if last["atr_pct"] > 0.35:
        return None

    up = 0
    down = 0
    reasons_up, reasons_down = [], []

    if last["ema9"] > last["ema21"] > last["ema50"]:
        up += 25
        reasons_up.append("EMA 9/21/50 bullish alignment")
    elif last["ema9"] < last["ema21"] < last["ema50"]:
        down += 25
        reasons_down.append("EMA 9/21/50 bearish alignment")

    if last["close"] > last["ema21"]:
        up += 10
        reasons_up.append("price above EMA21")
    elif last["close"] < last["ema21"]:
        down += 10
        reasons_down.append("price below EMA21")

    if last["macd"] > last["macd_signal"] and last["macd"] > prev["macd"]:
        up += 20
        reasons_up.append("MACD bullish momentum")
    elif last["macd"] < last["macd_signal"] and last["macd"] < prev["macd"]:
        down += 20
        reasons_down.append("MACD bearish momentum")

    if 50 < last["rsi"] < 68:
        up += 15
        reasons_up.append(f"RSI supportive ({last['rsi']:.1f})")
    elif 32 < last["rsi"] < 50:
        down += 15
        reasons_down.append(f"RSI supportive ({last['rsi']:.1f})")

    body = last["close"] - last["open"]
    candle_range = max(last["high"] - last["low"], 1e-12)
    body_ratio = abs(body) / candle_range
    if body > 0 and body_ratio >= 0.45:
        up += 15
        reasons_up.append("strong bullish candle close")
    elif body < 0 and body_ratio >= 0.45:
        down += 15
        reasons_down.append("strong bearish candle close")

    # A directional score is a rule-based confluence score, NOT a statistically
    # calibrated probability or guaranteed win percentage.
    if up >= down:
        direction, score, reasons = "CALL", up, reasons_up
        opposing = down
    else:
        direction, score, reasons = "PUT", down, reasons_down
        opposing = up

    # Require a meaningful separation from the opposite direction.
    if score < MIN_CONFIDENCE or score - opposing < 20:
        return None

    return {
        "direction": direction,
        "score": float(min(score, 95)),
        "reasons": reasons,
        "rsi": float(last["rsi"]),
        "price": float(last["close"]),
        "candle_timestamp": int(last["timestamp"]),
    }


# ------------------------------ STATE --------------------------------------

def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"sent": {}, "signals": []}


def save_state(state: dict) -> None:
    temp = STATE_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(temp, STATE_FILE)


def signal_key(pair: str, tf: int) -> str:
    return f"{pair}:{tf}"


def should_send(state: dict, pair: str, tf: int, candle_ts: int) -> bool:
    key = signal_key(pair, tf)
    old = state["sent"].get(key, {})
    if old.get("candle_timestamp") == candle_ts:
        return False
    last_sent = float(old.get("sent_at", 0))
    return time.time() - last_sent >= SIGNAL_COOLDOWN_MINUTES * 60


def format_signal(pair: str, tf: int, result: dict) -> str:
    expiry_minutes = max(1, round(tf / 60))
    entry_time = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    why = "\n".join(f"• {r}" for r in result["reasons"])
    return (
        "📡 IQ OPTION LIVE-MARKET SIGNAL\n\n"
        f"Pair: {pair}\n"
        f"Direction: {result['direction']}\n"
        f"Timeframe: {tf}s\n"
        f"Suggested observation expiry: {expiry_minutes} minute(s)\n"
        f"Signal generated: {entry_time}\n"
        f"Confluence score: {result['score']:.0f}% (rule-based, not a win probability)\n"
        f"Reference price: {result['price']:.6f}\n"
        f"RSI: {result['rsi']:.1f}\n\n"
        f"Reasons:\n{why}\n\n"
        "Feed: IQ Option live candle stream\n"
        "Mode: signals only — no trade was placed.\n"
        "Confirm the quote is still current before considering any trade."
    )


# ------------------------------ BOT LOOP -----------------------------------

def handle_commands(tg: Telegram, state: dict, market: IQMarket) -> None:
    for update in tg.poll_commands():
        msg = update.get("message") or update.get("edited_message") or {}
        chat = msg.get("chat", {})
        text = (msg.get("text") or "").strip()
        if not text:
            continue
        # Only respond in the configured chat to avoid exposing status elsewhere.
        if str(chat.get("id")) != str(TELEGRAM_CHAT_ID):
            continue
        cmd = text.split()[0].lower().split("@")[0]
        if cmd in ("/start", "/help"):
            tg.send(
                "IQ live-market signal bot is running.\n"
                "/status — connection and scanner status\n"
                "/pairs — configured pairs\n"
                "Automatic signals are sent only when the rule-based score "
                f"is at least {MIN_CONFIDENCE:.0f}%."
            )
        elif cmd == "/status":
            connected = False
            try:
                connected = bool(market.api and market.api.check_connect())
            except Exception:
                pass
            tg.send(
                f"Market connection: {'CONNECTED' if connected else 'DISCONNECTED'}\n"
                f"Pairs: {len(PAIRS)}\nTimeframes: {TIMEFRAMES}\n"
                f"Threshold: {MIN_CONFIDENCE:.0f}%\nMode: signals only"
            )
        elif cmd == "/pairs":
            tg.send("Configured pairs:\n" + ", ".join(PAIRS))


def main() -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
    if not PAIRS or not TIMEFRAMES:
        raise RuntimeError("Configure at least one pair and timeframe.")

    telegram = Telegram(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
    market = IQMarket()
    state = load_state()

    telegram.send(
        "✅ IQ live-market signal scanner starting.\n"
        f"Pairs: {len(PAIRS)} | Timeframes: {TIMEFRAMES}\n"
        f"Automatic threshold: {MIN_CONFIDENCE:.0f}%\n"
        "Signals only. No orders will be placed."
    )

    backoff = 5
    while True:
        try:
            market.ensure_connected()
            if not getattr(market, "_streams_started", False):
                market.start_streams()
                market._streams_started = True

            handle_commands(telegram, state, market)

            for pair in PAIRS:
                for tf in TIMEFRAMES:
                    df = market.get_candles(pair, tf)
                    if df is None:
                        continue
                    result = analyse(df)
                    if result is None:
                        continue

                    candle_ts = result["candle_timestamp"]
                    if not should_send(state, pair, tf, candle_ts):
                        continue

                    message = format_signal(pair, tf, result)
                    if telegram.send(message):
                        key = signal_key(pair, tf)
                        state["sent"][key] = {
                            "candle_timestamp": candle_ts,
                            "sent_at": time.time(),
                        }
                        state["signals"].append({
                            "pair": pair,
                            "timeframe": tf,
                            "direction": result["direction"],
                            "score": result["score"],
                            "price": result["price"],
                            "timestamp": time.time(),
                            "candle_timestamp": candle_ts,
                        })
                        state["signals"] = state["signals"][-2000:]
                        save_state(state)
                        log.info("Signal sent: %s %s %ss score %.0f",
                                 pair, result["direction"], tf, result["score"])

            backoff = 5
            time.sleep(max(3, SCAN_INTERVAL_SECONDS))

        except KeyboardInterrupt:
            log.info("Shutdown requested.")
            break
        except Exception:
            log.exception("Main scanner loop error")
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)

    try:
        if market.api:
            market.api.close()
    except Exception:
        pass

import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Trading bot is running!")

    def log_message(self, format, *args):
        pass

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Health server started on port {port}")
if __name__ == "__main__":
    start_health_server()
    main()
