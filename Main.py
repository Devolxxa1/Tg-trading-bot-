import os, time, requests, yfinance as yf, pandas as pd, ta
from flask import Flask
from threading import Thread
app = Flask(__name__)
@app.route('/')
def home():
    return "Bot is alive!"
def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
Thread(target=run_flask, daemon=True).start()
TOKEN = os.environ.get("BOT_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
def send_tg(msg):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    requests.post(url, data={"chat_id": CHAT_ID, "text": msg})
def check():
    df = yf.download("EURUSD=X", period="2d", interval="5m", progress=False)
    df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
    df['EMA50'] = ta.trend.ema_indicator(df['Close'], window=50)
    df['RSI'] = ta.momentum.rsi(df['Close'], window=14)
    last = df.iloc[-1]
    if last['RSI'] < 30 and last['Close'] > last['EMA50']:
        return f"EUR/USD 5m UP\nPrice: {last['Close']:.5f}\nRSI: {last['RSI']:.1f}"
    if last['RSI'] > 70 and last['Close'] < last['EMA50']:
        return f"EUR/USD 5m DOWN\nPrice: {last['Close']:.5f}\nRSI: {last['RSI']:.1f}"
    return None
send_tg("Bot started - Waiting for signals...")
last_signal = ""
while True:
    try:
        s = check()
        if s and s != last_signal:
            send_tg(s)
            last_signal = s
    except Exception as e:
        print(e)
    time.sleep(300)
