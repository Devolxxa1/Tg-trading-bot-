"""
IQ Option signal + DEMO execution bot.

Safety:
- AUTO_TRADE_DEMO must be explicitly enabled.
- IQ_BALANCE must be PRACTICE; REAL mode is refused.
- Rule score is a technical confluence score, NOT a win probability.
- iqoptionapi is unofficial and may break when IQ Option changes its service.
"""

import os
import time
import json
import logging
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
import pandas as pd
from iqoptionapi.stable_api import IQ_Option


# ---------------- Logging ----------------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("iq_demo_bot")


# ---------------- Environment ----------------

IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()
IQ_PASSWORD = os.getenv("IQ_PASSWORD", "")
BALANCE_MODE = os.getenv("IQ_BALANCE", "PRACTICE").strip().upper()
AUTO_TRADE_DEMO = os.getenv("AUTO_TRADE_DEMO", "0").strip().lower() in ("1", "true", "yes")

MIN_SCORE = float(os.getenv("MIN_CONFIDENCE", "70"))
PREPARE_SECONDS = max(0, int(os.getenv("PREPARE_SECONDS", "60")))
STAKE = float(os.getenv("STAKE_AMOUNT", "1"))
EXPIRY_MINUTES = max(1, int(os.getenv("EXPIRY_MINUTES", "1")))
MAX_OPEN_TRADES = max(1, int(os.getenv("MAX_OPEN_TRADES", "1")))
SCAN_INTERVAL = max(10, int(os.getenv("SCAN_INTERVAL_SECONDS", "20")))

PAIRS = [
    p.strip().upper()
    for p in os.getenv("IQ_PAIRS", "EURUSD,GBPUSD,USDJPY,EURJPY,GBPJPY,AUDUSD").split(",")
    if p.strip()
]
TIMEFRAMES = [
    int(x.strip())
    for x in os.getenv("TIMEFRAMES", "60,300,900").split(",")
    if x.strip()
]

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DATA_FILE = os.getenv("SIGNAL_LOG_FILE", "signals.jsonl")
PORT = int(os.getenv("PORT", "10000"))

if AUTO_TRADE_DEMO and BALANCE_MODE != "PRACTICE":
    raise RuntimeError("Safety lock: AUTO_TRADE_DEMO requires IQ_BALANCE=PRACTICE.")
if AUTO_TRADE_DEMO and STAKE <= 0:
    raise RuntimeError("STAKE_AMOUNT must be greater than zero.")
if not 0 <= MIN_SCORE <= 100:
    raise RuntimeError("MIN_CONFIDENCE must be between 0 and 100.")


# ---------------- Render health endpoint ----------------

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/health"):
            self.send_response(404)
            self.end_headers()
            return
        payload = {
            "status": "ok",
            "service": "iq-option-demo-bot",
            "auto_demo": AUTO_TRADE_DEMO,
            "balance_mode": BALANCE_MODE,
        }
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("HEALTH: listening on 0.0.0.0:%s", PORT)
    return server


# ---------------- Telegram + event log ----------------

def telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("TELEGRAM: token/chat ID missing; message not sent.")
        return False
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message},
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            log.error("TELEGRAM: API returned ok=false: %s", payload)
            return False
        log.info("TELEGRAM: message delivered.")
        return True
    except Exception:
        log.exception("TELEGRAM: send failed.")
        return False


def record_event(event):
    event["utc"] = datetime.now(timezone.utc).isoformat()
    try:
        with open(DATA_FILE, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        log.exception("EVENT LOG: could not write %s", DATA_FILE)


# ---------------- IQ Option connection ----------------

def connect_iq():
    if not IQ_EMAIL or not IQ_PASSWORD:
        raise RuntimeError("Missing IQ_EMAIL or IQ_PASSWORD in Render environment.")

    log.info("IQ: connecting...")
    api = IQ_Option(IQ_EMAIL, IQ_PASSWORD)
    connected, reason = api.connect()
    if not connected:
        raise RuntimeError(f"IQ Option connection failed: {reason}")

    api.change_balance("PRACTICE")
    log.info("IQ: connected; PRACTICE balance selected.")
    return api


# ---------------- Market data + strategy ----------------

def candles_to_df(rows):
    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)

    # IQ Option uses "max" and "min", not "high" and "low".
    if "high" not in df.columns and "max" in df.columns:
        df = df.rename(columns={"max": "high"})

    if "low" not in df.columns and "min" in df.columns:
        df = df.rename(columns={"min": "low"})

    needed = ["open", "close", "high", "low"]

    if not all(col in df.columns for col in needed):
        log.warning(
            "Candle fields still missing. Received: %s",
            list(df.columns)
        )
        return pd.DataFrame()

    for col in needed:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    return df.dropna(subset=needed).reset_index(drop=True)


def calc_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    relative_strength = gain / loss.replace(0, float("nan"))
    return 100 - (100 / (1 + relative_strength))


def analyze(frame):
    """Returns direction, rule score, and reasons; score is not win probability."""
    if len(frame) < 60:
        return None

    close = frame["close"]
    ema9 = close.ewm(span=9, adjust=False).mean()
    ema21 = close.ewm(span=21, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    rsi_value = calc_rsi(close).iloc[-1]
    last = frame.iloc[-1]
    previous = frame.iloc[-2]

    if pd.isna(rsi_value):
        return None

    votes = {"call": 0, "put": 0}
    reasons = {"call": [], "put": []}

    if ema9.iloc[-1] > ema21.iloc[-1] > ema50.iloc[-1]:
        votes["call"] += 2
        reasons["call"].append("EMA trend bullish")
    elif ema9.iloc[-1] < ema21.iloc[-1] < ema50.iloc[-1]:
        votes["put"] += 2
        reasons["put"].append("EMA trend bearish")

    if 52 <= rsi_value <= 68:
        votes["call"] += 1
        reasons["call"].append(f"RSI momentum {rsi_value:.1f}")
    elif 32 <= rsi_value <= 48:
        votes["put"] += 1
        reasons["put"].append(f"RSI momentum {rsi_value:.1f}")

    if last["close"] > last["open"] and last["close"] > previous["close"]:
        votes["call"] += 1
        reasons["call"].append("positive candle follow-through")
    if last["close"] < last["open"] and last["close"] < previous["close"]:
        votes["put"] += 1
        reasons["put"].append("negative candle follow-through")

    if last["close"] > ema21.iloc[-1]:
        votes["call"] += 1
        reasons["call"].append("price above EMA21")
    elif last["close"] < ema21.iloc[-1]:
        votes["put"] += 1
        reasons["put"].append("price below EMA21")

    direction = max(votes, key=votes.get)
    other = "put" if direction == "call" else "call"
    if votes[direction] < 3 or votes[direction] <= votes[other]:
        return None

    score = min(90, 50 + votes[direction] * 10 - votes[other] * 5)
    return direction, score, reasons[direction]


def fetch_candles(api, pair, timeframe, count=80):
    try:
        rows = api.get_candles(pair, timeframe, count, time.time())
        frame = candles_to_df(rows)
        if frame.empty:
            log.warning("DATA: %s %ss returned no usable candles.", pair, timeframe)
        elif len(frame) < 60:
            log.warning("DATA: %s %ss only returned %s candles; need 60.", pair, timeframe, len(frame))
        return frame
    except Exception:
        log.exception("DATA: candle fetch failed for %s timeframe=%s.", pair, timeframe)
        return pd.DataFrame()


def final_recheck(api, pair, timeframe, expected_direction):
    log.info("RECHECK: %s %ss expected=%s", pair, timeframe, expected_direction.upper())
    frame = fetch_candles(api, pair, timeframe, 80)
    result = analyze(frame)
    if not result:
        return False, "No qualifying setup on final recheck."
    direction, score, reasons = result
    detail = f"Recheck {direction.upper()} score={score:.0f}/100; " + "; ".join(reasons)
    return direction == expected_direction and score >= MIN_SCORE, detail


# ---------------- Demo order execution ----------------

def place_demo(api, pair, direction, stake, expiry):
    if not AUTO_TRADE_DEMO:
        return False, "AUTO_TRADE_DEMO is disabled."
    if BALANCE_MODE != "PRACTICE":
        return False, "Safety lock: account mode is not PRACTICE."

    log.warning(
        "ORDER: submitting DEMO order pair=%s direction=%s stake=%s expiry=%sm",
        pair, direction.upper(), stake, expiry
    )
    try:
        result = api.buy(float(stake), pair, direction, int(expiry))
        log.info("ORDER: raw broker response=%r", result)

        if isinstance(result, tuple) and len(result) >= 2:
            success, order_id = result[0], result[1]
        else:
            success, order_id = bool(result), result

        if success:
            return True, str(order_id)
        return False, f"Broker returned unsuccessful response: {result!r}"
    except Exception as exc:
        log.exception("ORDER: IQ Option demo order threw an exception.")
        return False, str(exc)


# ---------------- Scanner loop ----------------

def scan_loop(api):
    pending = {}
    recent = {}
    demo_slots = []
    cycle = 0

    log.info(
        "SCANNER: started | pairs=%s | timeframes=%s | min_score=%s | "
        "prepare=%ss | expiry=%sm | auto_demo=%s | stake=%s",
        ",".join(PAIRS), ",".join(map(str, TIMEFRAMES)), MIN_SCORE,
        PREPARE_SECONDS, EXPIRY_MINUTES, AUTO_TRADE_DEMO, STAKE
    )

    while True:
        cycle += 1
        now = time.time()
        demo_slots = [expiry_at for expiry_at in demo_slots if expiry_at > now]

        # Process any preparation signals whose countdown has elapsed.
        for key, item in list(pending.items()):
            if now < item["execute_at"]:
                continue

            del pending[key]
            log.info("PREPARE: countdown complete for %s %s.", item["pair"], item["direction"].upper())

            if now - item["created"] > PREPARE_SECONDS + 30:
                log.warning("PREPARE: cancelling stale setup %s.", key)
                telegram(f"⛔ CANCELLED — stale setup {item['pair']} {item['direction'].upper()}.")
                record_event({"event": "cancel_stale", **item})
                continue

            valid, detail = final_recheck(api, item["pair"], item["tf"], item["direction"])
            log.info("RECHECK: %s valid=%s detail=%s", key, valid, detail)

            if not valid:
                telegram(f"⛔ DEMO ENTRY CANCELLED\n{item['pair']} {item['direction'].upper()}\n{detail}")
                record_event({"event": "cancel_recheck", "detail": detail, **item})
                continue

            if AUTO_TRADE_DEMO:
                if len(demo_slots) >= MAX_OPEN_TRADES:
                    message = f"Demo trade slot limit reached ({MAX_OPEN_TRADES})."
                    log.warning("ORDER: skipped %s: %s", key, message)
                    telegram(f"⏭️ DEMO ORDER SKIPPED\n{item['pair']}\n{message}")
                    record_event({"event": "demo_order_skipped_slot_limit", **item})
                    continue

                success, order_result = place_demo(
                    api, item["pair"], item["direction"], STAKE, EXPIRY_MINUTES
                )
                if success:
                    demo_slots.append(time.time() + EXPIRY_MINUTES * 60 + 10)
                    log.warning("ORDER: DEMO ORDER ACCEPTED pair=%s order_id=%s", item["pair"], order_result)
                else:
                    log.error("ORDER: DEMO ORDER FAILED pair=%s reason=%s", item["pair"], order_result)

                label = "✅ DEMO ORDER ACCEPTED" if success else "❌ DEMO ORDER FAILED"
                telegram(
                    f"{label}\n{item['pair']} {item['direction'].upper()}\n"
                    f"Stake: {STAKE}\nExpiry: {EXPIRY_MINUTES} minute(s)\n"
                    f"Broker response: {order_result}\n{detail}"
                )
                record_event({
                    "event": "demo_order_accepted" if success else "demo_order_failed",
                    "order": str(order_result),
                    **item,
                })
            else:
                log.info("SIGNAL: entry recheck passed, but auto trading is OFF.")
                telegram(
                    f"🔔 ENTRY CHECK PASSED — SIGNAL ONLY\n"
                    f"{item['pair']} {item['direction'].upper()}\n{detail}"
                )
                record_event({"event": "entry_confirmed_signal_only", **item})

        # Avoid creating multiple pending entries or exceeding local demo slots.
        if AUTO_TRADE_DEMO and (pending or len(demo_slots) >= MAX_OPEN_TRADES):
            log.info(
                "SCANNER: cycle=%s waiting | pending=%s | active_local_demo_slots=%s/%s",
                cycle, len(pending), len(demo_slots), MAX_OPEN_TRADES
            )
            time.sleep(SCAN_INTERVAL)
            continue

        checked = 0
        qualifying = 0

        for pair in PAIRS:
            for timeframe in TIMEFRAMES:
                checked += 1
                key = f"{pair}:{timeframe}"

                if key in pending:
                    continue
                if now - recent.get(key, 0) < max(60, timeframe):
                    continue

                log.info("SCAN: checking %s timeframe=%ss", pair, timeframe)
                frame = fetch_candles(api, pair, timeframe, 80)
                if frame.empty or len(frame) < 60:
                    continue

                result = analyze(frame)
                if not result:
                    log.info("SCAN: %s %ss no qualifying direction.", pair, timeframe)
                    continue

                direction, score, reasons = result
                if score < MIN_SCORE:
                    log.info(
                        "SCAN: %s %ss setup below threshold: %s score=%.0f required=%.0f",
                        pair, timeframe, direction.upper(), score, MIN_SCORE
                    )
                    continue

                qualifying += 1
                created = time.time()
                item = {
                    "pair": pair,
                    "tf": timeframe,
                    "direction": direction,
                    "score": score,
                    "reasons": reasons,
                    "created": created,
                    "execute_at": created + PREPARE_SECONDS,
                }
                pending[key] = item
                recent[key] = created

                timeframe_label = f"{timeframe // 60}m" if timeframe >= 60 else f"{timeframe}s"
                log.warning(
                    "SIGNAL: PREPARE queued | %s | %s | tf=%s | score=%.0f | countdown=%ss",
                    pair, direction.upper(), timeframe_label, score, PREPARE_SECONDS
                )

                sent = telegram(
                    f"🟡 PREPARE — {direction.upper()}\n"
                    f"Pair: {pair}\nTimeframe: {timeframe_label}\n"
                    f"Rule score: {score:.0f}/100 (not win probability)\n"
                    f"Preparation: {PREPARE_SECONDS}s\n"
                    f"Expiry after entry: {EXPIRY_MINUTES} minute(s)\n"
                    f"Reasons: {', '.join(reasons)}\n"
                    f"Demo auto-trading: {'ON' if AUTO_TRADE_DEMO else 'OFF'}\n"
                    f"Signal will be rechecked before entry."
                )
                log.info("SIGNAL: Telegram prepare notification sent=%s for %s.", sent, key)
                record_event({"event": "prepare_signal", **item})

                # In auto mode one pending signal is handled at a time.
                if AUTO_TRADE_DEMO:
                    break
                time.sleep(0.2)

            if AUTO_TRADE_DEMO and pending:
                break

        log.info(
            "SCANNER: cycle=%s complete | checked=%s | qualifying=%s | pending=%s | "
            "active_local_demo_slots=%s",
            cycle, checked, qualifying, len(pending), len(demo_slots)
        )
        time.sleep(SCAN_INTERVAL)


# ---------------- Entrypoint / reconnect ----------------

def main():
    start_health_server()

    if not PAIRS or not TIMEFRAMES:
        raise RuntimeError("IQ_PAIRS and TIMEFRAMES must contain at least one value.")

    log.info(
        "CONFIG: AUTO_TRADE_DEMO=%s IQ_BALANCE=%s MIN_CONFIDENCE=%s "
        "PREPARE_SECONDS=%s EXPIRY_MINUTES=%s STAKE_AMOUNT=%s",
        AUTO_TRADE_DEMO, BALANCE_MODE, MIN_SCORE, PREPARE_SECONDS, EXPIRY_MINUTES, STAKE
    )

    telegram("🤖 IQ Option bot starting. Demo-only execution safety is active.")
    while True:
        api = None
        try:
            api = connect_iq()
            scan_loop(api)
        except KeyboardInterrupt:
            log.info("Shutdown requested.")
            break
        except Exception:
            log.exception("MAIN: bot loop crashed; reconnecting in 30 seconds.")
            telegram("⚠️ Bot/scanner error. It will retry in 30 seconds.")
            time.sleep(30)
        finally:
            try:
                if api:
                    api.close()
            except Exception:
                log.exception("IQ: error while closing connection.")


if __name__ == "__main__":
    main()
