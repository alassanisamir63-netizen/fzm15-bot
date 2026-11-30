import requests, time, pandas as pd, numpy as np
from datetime import datetime, timezone, time as dt_time
import websocket, json, threading
from collections import defaultdict
import os
from flask import Flask

app = Flask(__name__)
@app.route('/')
def home(): return "OK",200
threading.Thread(target=lambda: app.run(host='0.0.0.0', port=int(os.environ.get("PORT",10000))), daemon=True).start()

TOKEN="8852964175:AAGz3mGv6STjtqURNZ-WJnEHxJ0XDncTlhk"
CHAT_ID="1003506265"
SYMBOLS=["EURUSD","GBPUSD"]
TIMEFRAMES=[5,15]
candles=defaultdict(list)
zones={}

def tg(m): 
    try: requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data={"chat_id":CHAT_ID,"text":m,"parse_mode":"HTML"}, timeout=10)
    except: pass

def in_session(dt): return dt.weekday()<5 and dt_time(7,0)<=dt.time()<dt_time(16,0)

def atr(df):
    tr = pd.concat([df['High']-df['Low'], (df['High']-df['Close'].shift()).abs(), (df['Low']-df['Close'].shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1/14, adjust=False).mean()

def on_message(ws,msg):
    d=json.loads(msg)
    if 'tick' in d:
        s=d['tick']['symbol'].replace('frx','')
        if s in SYMBOLS: candles[s].append({'epoch':d['tick']['epoch'],'price':float(d['tick']['quote'])})
        if len(candles[s])>5000: candles[s]=candles[s][-5000:]

def on_open(ws):
    for s in SYMBOLS: ws.send(json.dumps({"ticks":f"frx{s}","subscribe":1}))

threading.Thread(target=lambda: websocket.WebSocketApp("wss://ws.derivws.com/websockets/v3?app_id=1089", on_message=on_message, on_open=on_open).run_forever(ping_interval=30), daemon=True).start()

tg("🤖 Bot redémarré - test OK")
time.sleep(5)

while True:
    try:
        for sym in SYMBOLS:
            if len(candles[sym])<200: continue
            df=pd.DataFrame(candles[sym]); df['time']=pd.to_datetime(df['epoch'],unit='s',utc=True); df.set_index('time',inplace=True)
            for tf in TIMEFRAMES:
                ohlc=df['price'].resample(f'{tf}min').ohlc(); ohlc.columns=['Open','High','Low','Close']; ohlc=ohlc.dropna()
                if len(ohlc)<20: continue
                ohlc['ATR']=atr(ohlc); ohlc['body']=(ohlc['Close']-ohlc['Open']).abs(); ohlc['range']=ohlc['High']-ohlc['Low']
                last=ohlc.iloc[-2]; prev=ohlc.iloc[-3]; key=f"{sym}_{tf}"
                if last['body']<0.5*last['ATR'] and last['range']>last['ATR'] and prev['body']>1.5*prev['ATR']:
                    zones[key]={'low':float(last['Low']),'high':float(last['High'])}
                if key in zones and in_session(ohlc.index[-2]):
                    z=zones[key]
                    if last['High']>=z['low'] and last['Low']<=z['high'] and prev['Close']<=z['low'] and last['Close']>z['low']:
                        tg(f"🔴 <b>SIGNAL SHORT {sym} M{tf}</b>\n🕒 {datetime.now(timezone.utc).strftime('%H:%M')} UTC")
                        del zones[key]
        time.sleep(60)
    except Exception as e: print(e); time.sleep(30)
