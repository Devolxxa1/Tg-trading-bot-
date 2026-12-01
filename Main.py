"""
IQ Option live market signal bot.
Signals-only by default. Demo order placement requires explicit AUTO_TRADE_DEMO=1
and a PRACTICE balance confirmation. This unofficial API is unstable; use at your own risk.
"""
import os, time, json, logging, threading, math
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
import pandas as pd
from iqoptionapi.stable_api import IQ_Option

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("iq_signal_bot")

# ---- Environment/config ----
IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()
IQ_PASSWORD = os.getenv("IQ_PASSWORD", "")
BALANCE_MODE = os.getenv("IQ_BALANCE", "PRACTICE").strip().upper()
AUTO_TRADE_DEMO = os.getenv("AUTO_TRADE_DEMO", "0").strip().lower() in ("1", "true", "yes")
MIN_SCORE = float(os.getenv("MIN_CONFIDENCE", "70"))
PREPARE_SECONDS = max(0, int(os.getenv("PREPARE_SECONDS", "60")))
STAKE = float(os.getenv("STAKE_AMOUNT", "1"))
MAX_OPEN_TRADES = max(1, int(os.getenv("MAX_OPEN_TRADES", "1")))
EXPIRY_MINUTES = max(1, int(os.getenv("EXPIRY_MINUTES", "1")))
SCAN_INTERVAL = max(10, int(os.getenv("SCAN_INTERVAL_SECONDS", "20")))
PAIRS = [p.strip().upper() for p in os.getenv(
    "IQ_PAIRS", "EURUSD,GBPUSD,USDJPY,EURJPY,GBPJPY,AUDUSD"
).split(",") if p.strip()]
TIMEFRAMES = [int(x.strip()) for x in os.getenv("TIMEFRAMES", "60,300,900").split(",") if x.strip()]
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DATA_FILE = os.getenv("SIGNAL_LOG_FILE", "signals.jsonl")
PORT = int(os.getenv("PORT", "10000"))

# This bot only supports demo auto-execution. Refuse any real balance mode.
if AUTO_TRADE_DEMO and BALANCE_MODE != "PRACTICE":
    raise RuntimeError("Safety lock: AUTO_TRADE_DEMO requires IQ_BALANCE=PRACTICE.")

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/health"):
            self.send_response(404); self.end_headers(); return
        payload = {"status": "ok", "service": "iq-signal-bot", "auto_demo": AUTO_TRADE_DEMO}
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
    log.info("Health endpoint listening on 0.0.0.0:%s", PORT)
    return server

def telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram variables not configured; message not sent.")
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=15)
        r.raise_for_status()
        return True
    except Exception as exc:
        log.exception("Telegram send failed: %s", exc)
        return False

def record_event(event):
    event["utc"] = datetime.now(timezone.utc).isoformat()
    try:
        with open(DATA_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        log.exception("Could not write signal log")

def connect_iq():
    if not IQ_EMAIL or not IQ_PASSWORD:
        raise RuntimeError("Set IQ_EMAIL and IQ_PASSWORD in Render environment.")
    api = IQ_Option(IQ_EMAIL, IQ_PASSWORD)
    ok, reason = api.connect()
    if not ok:
        raise RuntimeError(f"IQ Option connection failed: {reason}")
    api.change_balance("PRACTICE")
    log.info("Connected; selected PRACTICE balance (demo).")
    return api

def candles_to_df(rows):
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    # Normalize expected OHLC columns and drop malformed rows.
    needed = {"open", "close", "high", "low"}
    if not needed.issubset(df.columns):
        return pd.DataFrame()
    for c in needed:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=list(needed)).reset_index(drop=True)

def calc_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, float("nan"))
    return 100 - (100 / (1 + rs))

def analyze(df):
    """
    A transparent confluence score, NOT a calibrated probability or win-rate estimate.
    Returns direction, score, reasons; None for insufficient/unclear data.
    """
    if len(df) < 60:
        return None
    close = df["close"]
    ema9 = close.ewm(span=9, adjust=False).mean()
    ema21 = close.ewm(span=21, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    rsi = calc_rsi(close).iloc[-1]
    last = df.iloc[-1]
    prev = df.iloc[-2]
    if pd.isna(rsi):
        return None
    votes = {"call": 0, "put": 0}
    reasons = {"call": [], "put": []}
    # Trend structure
    if ema9.iloc[-1] > ema21.iloc[-1] > ema50.iloc[-1]:
        votes["call"] += 2; reasons["call"].append("EMA trend bullish")
    elif ema9.iloc[-1] < ema21.iloc[-1] < ema50.iloc[-1]:
        votes["put"] += 2; reasons["put"].append("EMA trend bearish")
    # Momentum
    if 52 <= rsi <= 68:
        votes["call"] += 1; reasons["call"].append(f"RSI momentum ({rsi:.1f})")
    elif 32 <= rsi <= 48:
        votes["put"] += 1; reasons["put"].append(f"RSI momentum ({rsi:.1f})")
    # Candle direction / body
    if last["close"] > last["open"] and last["close"] > prev["close"]:
        votes["call"] += 1; reasons["call"].append("positive candle follow-through")
    if last["close"] < last["open"] and last["close"] < prev["close"]:
        votes["put"] += 1; reasons["put"].append("negative candle follow-through")
    # Price relative to EMA21
    if last["close"] > ema21.iloc[-1]:
        votes["call"] += 1; reasons["call"].append("price above EMA21")
    elif last["close"] < ema21.iloc[-1]:
        votes["put"] += 1; reasons["put"].append("price below EMA21")
    # Score is a rule-based score from votes, not probability.
    direction = max(votes, key=votes.get)
    other = "put" if direction == "call" else "call"
    if votes[direction] < 3 or votes[direction] <= votes[other]:
        return None
    score = min(90, 50 + votes[direction] * 10 - votes[other] * 5)
    return direction, score, reasons[direction]

def fetch_candles(api, pair, tf, count=80):
    # API method returns historical candles; availability/latency can vary.
    try:
        rows = api.get_candles(pair, tf, count, time.time())
        return candles_to_df(rows)
    except Exception:
        log.exception("Candle fetch failed: %s tf=%s", pair, tf)
        return pd.DataFrame()

def final_recheck(api, pair, tf, direction):
    df = fetch_candles(api, pair, tf, 80)
    result = analyze(df)
    if not result:
        return False, "No qualifying setup on final recheck."
    d, score, reasons = result
    return (d == direction and score >= MIN_SCORE), f"Recheck {d.upper()} {score:.0f}/100; " + "; ".join(reasons)

def place_demo(api, pair, direction, stake, expiry):
    if not AUTO_TRADE_DEMO:
        return False, "Demo auto-execution disabled."
    if BALANCE_MODE != "PRACTICE":
        return False, "Safety lock: balance is not PRACTICE."
    try:
        # Community API's binary buy call. Duration is in minutes.
        result = api.buy(float(stake), pair, direction, int(expiry))
        if isinstance(result, tuple):
            success, order_id = result
        else:
            success, order_id = bool(result), result
        if success:
            return True, str(order_id)
        return False, "Broker rejected order/returned false."
    except Exception as exc:
        log.exception("Demo order failed")
        return False, str(exc)

def scan_loop(api):
    pending = {}   # key -> scheduled signal details
    recent = {}    # key -> cooldown timestamp
    demo_slots = []  # local timer-based slots; broker order outcomes are not polled
    while True:
        now = time.time()
        demo_slots = [expiry for expiry in demo_slots if expiry > now]
        # Execute due preparation signals, but recheck immediately before order.
        for key, item in list(pending.items()):
            if now < item["execute_at"]:
                continue
            del pending[key]
            if now - item["created"] > PREPARE_SECONDS + 30:
                telegram(f"⛔ CANCELLED — stale signal {item['pair']} {item['direction'].upper()}.")
                record_event({"event": "cancel_stale", **item})
                continue
            valid, detail = final_recheck(api, item["pair"], item["tf"], item["direction"])
            if not valid:
                telegram(f"⛔ DEMO ENTRY CANCELLED\n{item['pair']} {item['direction'].upper()}\n{detail}")
                record_event({"event": "cancel_recheck", "detail": detail, **item})
                continue
            if AUTO_TRADE_DEMO:
                if len(demo_slots) >= MAX_OPEN_TRADES:
                    telegram(f"⏭️ DEMO ORDER SKIPPED — trade slot limit reached ({MAX_OPEN_TRADES}).")
                    record_event({"event": "demo_order_skipped_slot_limit", **item})
                    continue
                ok, result = place_demo(api, item["pair"], item["direction"], STAKE, EXPIRY_MINUTES)
                if ok:
                    demo_slots.append(time.time() + EXPIRY_MINUTES * 60 + 10)
                msg = ("✅ DEMO ORDER PLACED" if ok else "⚠️ DEMO ORDER FAILED")
                telegram(f"{msg}\n{item['pair']} {item['direction'].upper()}\nStake: {STAKE}\nExpiry: {EXPIRY_MINUTES} min\nOrder: {result}\n{detail}")
                record_event({"event": "demo_order" if ok else "demo_order_failed", "order": str(result), **item})
            else:
                telegram(f"🔔 ENTRY CHECK PASSED — SIGNAL ONLY\n{item['pair']} {item['direction'].upper()}\n{detail}")
                record_event({"event": "entry_confirmed_signal_only", **item})
        # Scan market list. In demo-auto mode, serialize signals to reduce concurrent entries.
        if AUTO_TRADE_DEMO and (pending or len(demo_slots) >= MAX_OPEN_TRADES):
            time.sleep(SCAN_INTERVAL)
            continue
        for pair in PAIRS:
            for tf in TIMEFRAMES:
                key = f"{pair}:{tf}"
                if key in pending:
                    continue
                if now - recent.get(key, 0) < max(60, tf):
                    continue
                df = fetch_candles(api, pair, tf, 80)
                result = analyze(df)
                if not result:
                    continue
                direction, score, reasons = result
                if score < MIN_SCORE:
                    continue
                created = time.time()
                item = {
                    "pair": pair, "tf": tf, "direction": direction,
                    "score": score, "reasons": reasons, "created": created,
                    "execute_at": created + PREPARE_SECONDS
                }
                pending[key] = item
                recent[key] = created
                tf_label = f"{tf//60}m" if tf >= 60 else f"{tf}s"
                prep_label = f"{PREPARE_SECONDS}s"
                telegram(
                    f"🟡 PREPARE — {direction.upper()} ({'CALL' if direction=='call' else 'PUT'})\n"
                    f"Pair: {pair}\nTimeframe: {tf_label}\nRule score: {score:.0f}/100 (not win probability)\n"
                    f"Prepare window: {prep_label}\nExpiry after entry: {EXPIRY_MINUTES} minute(s)\n"
                    f"Reasons: {', '.join(reasons)}\n"
                    f"{'DEMO AUTO-TRADE ON' if AUTO_TRADE_DEMO else 'AUTO-TRADE OFF'}\n"
                    f"Signal may be cancelled after recheck."
                )
                record_event({"event": "prepare_signal", **item})
                log.info("Queued %s %s tf=%s score=%.0f", pair, direction, tf, score)
                time.sleep(0.25) # avoid hammering the connection
        time.sleep(SCAN_INTERVAL)

def main():
    start_health_server()
    if not PAIRS or not TIMEFRAMES:
        raise RuntimeError("Set IQ_PAIRS and TIMEFRAMES with at least one pair/timeframe.")
    if not 0 <= MIN_SCORE <= 100:
        raise RuntimeError("MIN_CONFIDENCE must be between 0 and 100.")
    if AUTO_TRADE_DEMO and STAKE <= 0:
        raise RuntimeError("STAKE_AMOUNT must be greater than zero for demo auto-trading.")
    telegram("🤖 IQ Option signal bot starting. Demo-only execution safety is active.")
    while True:
        api = None
        try:
            api = connect_iq()
            scan_loop(api)
        except KeyboardInterrupt:
            log.info("Shutdown requested.")
            break
        except Exception:
            log.exception("Bot loop crashed; retrying in 30 seconds.")
            telegram("⚠️ Bot connection/scanner error. It will retry in 30 seconds.")
            time.sleep(30)
        finally:
            try:
                if api:
                    api.close()
            except Exception:
                pass

if __name__ == "__main__":
    main()
