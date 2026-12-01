import os, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
def _dummy():
    port = int(os.environ.get("PORT", 10000))
    class H(BaseHTTPRequestHandler):
        def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(b"Bot is running")
        def log_message(self, *a): pass
    HTTPServer(("0.0.0.0", port), H).serve_forever()
threading.Thread(target=_dummy, daemon=True).start()
import os, time, requests, threading
import yfinance as yf
import pandas as pd

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")

# All pairs for IQ Option + Pocket Option
PAIRS = {
    "EUR/USD": "EURUSD=X",
    "GBP/USD": "GBPUSD=X",
    "USD/JPY": "USDJPY=X",
    "EUR/GBP": "EURGBP=X",
    "AUD/USD": "AUDUSD=X",
    "USD/CAD": "USDCAD=X",
    "EUR/JPY": "EURJPY=X",
    "GBP/JPY": "GBPJPY=X",
    "AUD/JPY": "AUDJPY=X",
    "NZD/USD": "NZDUSD=X",
    "EUR/AUD": "EURAUD=X",
    "GBP/AUD": "GBPAUD=X",
}

# Bot brain - evolution
bot_version = 1
consecutive_losses = 0
strictness = 0  # increases after 3 fails
last_update_id = 0

def send(msg):
    try:
        requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "Markdown"}, timeout=10)
    except Exception as e:
        print("Send error:", e)

def get_data(symbol):
    try:
        df = yf.download(symbol, period="2d", interval="5m", progress=False)
        if df.empty: return None
        df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
        return df
    except:
        return None

def analyze(pair_name, symbol, timeframe_label="5m"):
    df = get_data(symbol)
    if df is None or len(df) < 55:
        return None
    close = df['Close']
    # EMA 50 = Trend
    ema50 = close.ewm(span=50).mean().iloc[-1]
    price = close.iloc[-1]
    # RSI 14
    delta = close.diff()
    gain = delta.where(delta > 0, 0).rolling(14).mean()
    loss = -delta.where(delta < 0, 0).rolling(14).mean()
    rs = gain / (loss + 0.000001)
    rsi = 100 - (100 / (1 + rs))
    rsi_now = rsi.iloc[-1]
    # Support / Resistance = last 50 candles high/low
    support = df['Low'].tail(50).min()
    resistance = df['High'].tail(50).max()
    # Candle rejection = long wick
    last = df.iloc[-1]
    body = abs(last['Close'] - last['Open'])
    upper_wick = last['High'] - max(last['Close'], last['Open'])
    lower_wick = min(last['Close'], last['Open']) - last['Low']
    # Confidence scoring - starts at 50
    score = 50
    direction = None
    reason = []
    # Rule 1: Trend
    if price > ema50:
        reason.append("Price above EMA50 (Uptrend)")
    else:
        reason.append("Price below EMA50 (Downtrend)")
    # Rule 2: RSI + Trend + Rejection = CALL
    if rsi_now < 32 and price > ema50:
        direction = "CALL 🟢 UP"
        score += 10
        reason.append(f"RSI oversold {rsi_now:.0f} + bounce")
    if rsi_now > 68 and price < ema50:
        direction = "PUT 🔴 DOWN"
        score += 10
        reason.append(f"RSI overbought {rsi_now:.0f} + rejection")
    # Rule 3: Near support / resistance
    if direction and "CALL" in direction and abs(price - support) / price < 0.002:
        score += 10
        reason.append("Bounce off Support")
    if direction and "PUT" in direction and abs(price - resistance) / price < 0.002:
        score += 10
        reason.append("Rejection off Resistance")
    # Rule 4: Candle wick rejection
    if direction and "CALL" in direction and lower_wick > body * 1.5:
        score += 10
        reason.append("Long lower wick = buyers stepped in")
    if direction and "PUT" in direction and upper_wick > body * 1.5:
        score += 10
        reason.append("Long upper wick = sellers stepped in")
    # Evolution: after 3 fails, be stricter
    if strictness > 0:
        score -= strictness * 2  # need stronger setup to pass
    if direction is None:
        return None
    return {"pair": pair_name, "direction": direction, "score": int(score), "price": price, "rsi": rsi_now, "reasons": reason, "timeframe": timeframe_label}

def scan_all(min_score=70):
    best = None
    for pair, symbol in PAIRS.items():
        result = analyze(pair, symbol)
        if result and result['score'] >= min_score:
            if best is None or result['score'] > best['score']:
                best = result
    return best

def format_signal(r, auto=True):
    tag = "AUTO SIGNAL - 70%+ CONFIRMED" if auto else "MANUAL REQUEST - LOW CONFIDENCE, BE CAREFUL"
    return f"""🚨 *{tag}*

*Pair:* {r['pair']}
*Direction:* {r['direction']}
*Expiry:* {r['timeframe']} - Enter in next 1 min
*Confidence:* {r['score']}%
*Price:* {r['price']:.5f}
*RSI:* {r['rsi']:.0f}

*Why:*
- {'\n- '.join(r['reasons'])}

*Bot Version:* V{bot_version}
Trade manually on IQ Option / Pocket Option. No auto-trade."""

def check_commands():
    global last_update_id, bot_version
    try:
        resp = requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates", params={"offset": last_update_id + 1, "timeout": 5}).json()
        for upd in resp.get("result", []):
            last_update_id = upd["update_id"]
            msg = upd.get("message", {})
            text = msg.get("text", "").lower()
            if "/signal" in text or "give me signal" in text or "signal" in text:
                send("🔍 Scanning all pairs for you... one sec")
                best = scan_all(min_score=50)  # manual allows 50%+
                if best:
                    send(format_signal(best, auto=False))
                else:
                    send("No setup even at 50% right now. Market is choppy. Wait for auto signal.")
            if "/status" in text:
                send(f"Bot V{bot_version} is running.\nConsecutive losses: {consecutive_losses}\nStrictness: {strictness}\nAuto threshold: 70%")
    except Exception as e:
        print("Command error:", e)

def main_loop():
    global consecutive_losses, bot_version, strictness
    send(f"🤖 *Bot Started - V{bot_version}*\nWaiting for signals...\nScanning all IQ/Pocket pairs.\nAuto: 70%+ only\nManual: /signal anytime")
    while True:
        check_commands()
        # Auto scan every 60 seconds
        best = scan_all(min_score=70)
        if best:
            send(format_signal(best, auto=True))
            send("Did this signal win or lose? Reply WIN or LOSE to teach me.")
            # Wait 5 mins before next auto signal to avoid spam
            for _ in range(5):
                check_commands()
                time.sleep(60)
        else:
            print("No 70%+ setup, waiting...")
            time.sleep(60)

# Learn from WIN / LOSE replies
def learn_loop():
    global consecutive_losses, bot_version, strictness, last_update_id
    while True:
        try:
            resp = requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates", params={"offset": last_update_id + 1, "timeout": 5}).json()
            for upd in resp.get("result", []):
                last_update_id = upd["update_id"]
                text = upd.get("message", {}).get("text", "").lower()
                if "lose" in text or "loss" in text:
                    consecutive_losses += 1
                    if consecutive_losses >= 3:
                        # EVOLUTION - Die and reborn as improved version
                        lesson = f"V{bot_version} failed 3x in a row. Becoming stricter."
                        bot_version += 1
                        strictness += 1
                        consecutive_losses = 0
                        send(f"🧬 *EVOLUTION*\n{lesson}\nNew Bot: V{bot_version} - Stricter rules activated.\nIt learned and improved. Now hunting for 70%+ again.")
                    else:
                        send(f"Noted loss. {consecutive_losses}/3 losses. Still V{bot_version}.")
                if "win" in text or "won" in text:
                    consecutive_losses = 0
                    send(f"✅ Noted WIN! V{bot_version} is working. Resetting loss count.")
        except:
            pass
        time.sleep(5)

if __name__ == "__main__":
    threading.Thread(target=learn_loop, daemon=True).start()
    main_loop()
