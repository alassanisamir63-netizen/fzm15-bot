import requests, time, pandas as pd, numpy as np
from datetime import datetime, timezone, time as dt_time
import sys, websocket, json, threading
from collections import defaultdict
import os
from flask import Flask

app = Flask(__name__)
@app.route('/')
def home(): return "Flip Zone Bot ACTIF", 200
def run_flask(): app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 10000)))
threading.Thread(target=run_flask, daemon=True).start()

TOKEN = "8852964175:AAGz3mGv6STjtqURNZ-WJnEHxJ0XDncTlhk"
CHAT_ID = "1003506265"
SYMBOLS = ["EURUSD", "GBPUSD"]
TIMEFRAMES = ["5m", "15m"]
DERIV_APP_ID = "1089"

active_zones = {}
candles_data = defaultdict(lambda: defaultdict(list))
ws = None

def send_telegram(msg):
    try:
        url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
        r = requests.post(url, data={"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML"}, timeout=10)
        print(f"TG {r.status_code}: {msg[:30]}", flush=True)
        return True
    except Exception as e: print(f"ERR TG: {e}", flush=True); return False

def in_session(dt):
    return dt.weekday() < 5 and dt_time(7,0) <= dt.time() < dt_time(16,0)

def calculate_atr(df, period=14):
    hl = df['High'] - df['Low']
    hc = np.abs(df['High'] - df['Close'].shift())
    lc = np.abs(df['Low'] - df['Close'].shift())
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    return tr.ewm(alpha=1/period, adjust=False).mean()

def fetch_history(symbol):
    """Charge 100 bougies 1min au démarrage"""
    try:
        ws_temp = websocket.create_connection(f"wss://ws.derivws.com/websockets/v3?app_id={DERIV_APP_ID}", timeout=10)
        req = {"ticks_history": f"frx{symbol}", "end": "latest", "count": 500, "style": "candles", "granularity": 60}
        ws_temp.send(json.dumps(req))
        data = json.loads(ws_temp.recv())
        ws_temp.close()
        if 'candles' in data:
            for c in data['candles']:
                candles_data[symbol]['ticks'].append({'epoch': c['epoch'], 'price': float(c['close'])})
            print(f"[{symbol}] Historique chargé: {len(data['candles'])} bougies", flush=True)
    except Exception as e: print(f"ERR hist {symbol}: {e}", flush=True)

def check_flip_zone(df):
    if len(df) < 20: return None
    df = df.copy(); df['ATR'] = calculate_atr(df); df['body'] = np.abs(df['Close']-df['Open']); df['range'] = df['High']-df['Low']
    last, prev = df.iloc[-2], df.iloc[-3]
    if last['body'] < 0.5*last['ATR'] and last['range'] > last['ATR'] and prev['body'] > 1.5*prev['ATR']:
        return {'high': float(last['High']), 'low': float(last['Low']), 'created_at': last.name}
    return None

def check_signal(df, zone):
    if not zone or len(df) < 3: return False, None
    last, prev = df.iloc[-2], df.iloc[-3]
    if last['High'] >= zone['low'] and last['Low'] <= zone['high'] and prev['Close'] <= zone['low'] and last['Close'] > zone['low']:
        return True, last
    return False, None

def analyze_symbol_tf(symbol, tf, df):
    key = f"{symbol}_{tf}"
    if df.empty or len(df) < 20: return
    if not in_session(df.index[-2].to_pydatetime().replace(tzinfo=timezone.utc)): return
    new_zone = check_flip_zone(df)
    if new_zone: active_zones[key] = new_zone; print(f"[{key}] ZONE {new_zone['low']:.5f}", flush=True)
    if key in active_zones:
        sig, _ = check_signal(df, active_zones[key])
        if sig:
            send_telegram(f"🔴 <b>SIGNAL SHORT {symbol} {tf.upper()}</b>\n🕒 {datetime.now(timezone.utc).strftime('%H:%M')} UTC")
            del active_zones[key]

def build_candles(symbol, tf_minutes):
    ticks = candles_data[symbol]['ticks']
    if not ticks: return pd.DataFrame()
    df = pd.DataFrame(ticks); df['time'] = pd.to_datetime(df['epoch'], unit='s', utc=True); df.set_index('time', inplace=True)
    ohlc = df['price'].resample(f'{tf_minutes}min').ohlc(); ohlc.columns = ['Open','High','Low','Close']
    return ohlc.dropna()

def on_message(ws, message):
    data = json.loads(message)
    if 'tick' in data and 'symbol' in data['tick']:
        sym = data['tick']['symbol'].replace('frx','')
        if sym in SYMBOLS:
            candles_data[sym]['ticks'].append({'epoch': data['tick']['epoch'], 'price': float(data['tick']['quote'])})
            if len(candles_data[sym]['ticks']) > 5000: candles_data[sym]['ticks'] = candles_data[sym]['ticks'][-5000:]

def on_open(ws):
    print("WS connecté", flush=True)
    for s in SYMBOLS: ws.send(json.dumps({"ticks": f"frx{s}", "subscribe": 1}))

def start_ws():
    global ws
    ws = websocket.WebSocketApp(f"wss://ws.derivws.com/websockets/v3?app_id={DERIV_APP_ID}", on_message=on_message, on_open=on_open)
    ws.run_forever(ping_interval=30)

# --- DÉMARRAGE ---
send_telegram("🤖 <b>Bot redémarré - test OK</b>")
for sym in SYMBOLS: fetch_history(sym)
threading.Thread(target=start_ws, daemon=True).start()
time.sleep(5)

while True:
    try:
        for sym in SYMBOLS:
            for tf in TIMEFRAMES:
                df = build_candles(sym, 5 if tf=="5m" else 15)
                analyze_symbol_tf(sym, tf, df)
        time.sleep(60)
    except Exception as e: print(f"LOOP ERR: {e}", flush=True); time.sleep(30)
