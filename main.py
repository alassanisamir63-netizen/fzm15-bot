import requests
import time
import pandas as pd
import numpy as np
from datetime import datetime, timezone, time as dt_time
import sys
import websocket
import json
import threading
from collections import defaultdict
import os
from flask import Flask

# --- KEEP-ALIVE SERVER FOR RENDER ---
app = Flask(__name__)

@app.route('/')
def home():
    return "Flip Zone Bot ACTIF", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host='0.0.0.0', port=port)

threading.Thread(target=run_flask, daemon=True).start()
# --- FIN KEEP-ALIVE ---

print("=== FLIP ZONE BOT START ===", flush=True)
sys.stdout.flush()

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
        data = {"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML"}
        r = requests.post(url, data=data, timeout=10)
        print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] TG {r.status_code}", flush=True)
        return True
    except Exception as e:
        print(f"ERR TG: {e}", flush=True)
        return False

def in_session(dt):
    if dt.weekday() >= 5:
        return False
    t = dt.time()
    return dt_time(7, 0) <= t < dt_time(16, 0)

def calculate_atr(df, period=14):
    try:
        high_low = df['High'] - df['Low']
        high_close = np.abs(df['High'] - df['Close'].shift())
        low_close = np.abs(df['Low'] - df['Close'].shift())
        tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        # ATR Wilder comme TradingView
        atr = tr.ewm(alpha=1/period, adjust=False).mean()
        return atr
    except:
        return pd.Series([0]*len(df))

def check_flip_zone(df):
    try:
        if len(df) < 20:
            return None
        df = df.copy()
        df['ATR'] = calculate_atr(df)
        df['body'] = np.abs(df['Close'] - df['Open'])
        df['range'] = df['High'] - df['Low']
        last = df.iloc[-2]
        prev = df.iloc[-3]
        pause_body_ok = last['body'] < 0.5 * last['ATR']
        pause_range_ok = last['range'] > 1.0 * last['ATR']
        impulse_ok = prev['body'] > 1.5 * prev['ATR']
        if pause_body_ok and pause_range_ok and impulse_ok:
            return {'high': float(last['High']), 'low': float(last['Low']), 'created_at': last.name, 'atr': float(last['ATR'])}
    except Exception as e:
        print(f"ERR Zone: {e}", flush=True)
    return None

def check_signal(df, zone):
    try:
        if zone is None or len(df) < 3:
            return False, None
        last = df.iloc[-2]
        prev = df.iloc[-3]
        touches = last['High'] >= zone['low'] and last['Low'] <= zone['high']
        cross_up = prev['Close'] <= zone['low'] and last['Close'] > zone['low']
        if touches and cross_up:
            return True, last
    except Exception as e:
        print(f"ERR Signal: {e}", flush=True)
    return False, None

def analyze_symbol_tf(symbol, tf, df):
    key = f"{symbol}_{tf}"
    try:
        if df.empty or len(df) < 20:
            return
        last_time = df.index[-2].to_pydatetime().replace(tzinfo=timezone.utc)
        if not in_session(last_time):
            return
        
        df_copy = df.copy()
        df_copy['ATR'] = calculate_atr(df_copy)
        df_copy['body'] = np.abs(df_copy['Close'] - df_copy['Open'])
        df_copy['range'] = df_copy['High'] - df_copy['Low']
        last = df_copy.iloc[-2]
        prev = df_copy.iloc[-3]
        
        new_zone = check_flip_zone(df)
        if new_zone:
            active_zones[key] = new_zone
            print(f"[{symbol} {tf}] ZONE CRÉÉE {new_zone['low']:.5f}-{new_zone['high']:.5f}", flush=True)
        else:
            # LOG DEBUG
            print(f"[{symbol} {tf}] pas de zone | body={last['body']:.6f} < {0.5*last['ATR']:.6f}? {last['body']<0.5*last['ATR']} | range={last['range']:.6f} > {last['ATR']:.6f}? {last['range']>last['ATR']} | impulse={prev['body']:.6f} > {1.5*prev['ATR']:.6f}? {prev['body']>1.5*prev['ATR']}", flush=True)
        
        if key in active_zones:
            zone = active_zones[key]
            signal, candle = check_signal(df, zone)
            if signal:
                now = datetime.now(timezone.utc).strftime('%H:%M')
                msg = f"🔴 <b>SIGNAL SHORT {symbol} {tf.upper()}</b>\n🕒 {now} UTC"
                send_telegram(msg)
                print(f"[{symbol} {tf}] SIGNAL ENVOYÉ", flush=True)
                del active_zones[key]
            else:
                print(f"[{symbol} {tf}] zone active mais pas de signal", flush=True)
    except Exception as e:
        print(f"ERR {symbol} {tf}: {e}", flush=True)

def build_candles(symbol, tf_minutes):
    ticks = candles_data[symbol]['ticks']
    if not ticks:
        return pd.DataFrame()
    df_ticks = pd.DataFrame(ticks)
    df_ticks['time'] = pd.to_datetime(df_ticks['epoch'], unit='s', utc=True)
    df_ticks.set_index('time', inplace=True)
    ohlc = df_ticks['price'].resample(f'{tf_minutes}min').ohlc()
    ohlc.columns = ['Open', 'High', 'Low', 'Close']
    return ohlc.dropna()

def on_message(ws, message):
    data = json.loads(message)
    if 'tick' in data:
        tick = data['tick']
        symbol = tick['symbol']
        if symbol in ['frxEURUSD', 'frxGBPUSD']:
            clean_sym = symbol.replace('frx', '')
            candles_data[clean_sym]['ticks'].append({'epoch': tick['epoch'], 'price': float(tick['quote'])})
            if len(candles_data[clean_sym]['ticks']) > 5000:
                candles_data[clean_sym]['ticks'] = candles_data[clean_sym]['ticks'][-5000:]

def on_open(ws):
    print("Deriv WS connecté", flush=True)
    for sym in ['frxEURUSD', 'frxGBPUSD']:
        ws.send(json.dumps({"ticks": sym, "subscribe": 1}))

def start_websocket():
    global ws
    ws = websocket.WebSocketApp(f"wss://ws.derivws.com/websockets/v3?app_id={DERIV_APP_ID}", on_message=on_message, on_open=on_open)
    ws.run_forever()

try:
    send_telegram("🤖 <b>Flip Zone Bot ACTIF (Deriv)</b>\nM5 + M15 EURUSD/GBPUSD")
    print("Boucle lancée...", flush=True)
    ws_thread = threading.Thread(target=start_websocket, daemon=True)
    ws_thread.start()
    time.sleep(5)
    while True:
        try:
            now = datetime.now(timezone.utc)
            print(f"\n--- {now.strftime('%H:%M:%S')} UTC ---", flush=True)
            for symbol in SYMBOLS:
                for tf in TIMEFRAMES:
                    tf_min = 5 if tf == "5m" else 15
                    df = build_candles(symbol, tf_min)
                    if not df.empty:
                        analyze_symbol_tf(symbol, tf, df)
            time.sleep(60)
        except Exception as e:
            print(f"CRASH BOUCLE: {e}", flush=True)
            time.sleep(30)
except Exception as e:
    print(f"CRASH FATAL: {e}", flush=True)
    sys.exit(1)
