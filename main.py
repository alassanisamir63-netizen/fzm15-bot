"""
Flip Zone - alertes VENTE en M5 et M15 (reproduit l'indicateur Pine).
Hébergé sur Render, notifications via Telegram.
"""
import os
import json
import time
import threading

import numpy as np
import pandas as pd
import requests
from websocket import create_connection
from flask import Flask

# ---------------- Configuration (variables d'environnement Render) ----------------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "8852964175:AAGz3mGv6STjtqURNZ-WJnEHxJ0XDncTlhk")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "1003506265")

UNITE_ATR = float(os.getenv("UNITE_ATR", "1.5"))      # Unite TP (x ATR)
RATIO_SL = float(os.getenv("RATIO_SL", "3.0"))        # Ratio SL (x unite TP)
SOLDE = float(os.getenv("SOLDE", "10000"))            # Solde du compte
RISQUE_SL = float(os.getenv("RISQUE_SL", "6.0"))      # Perte au SL (% du solde)
RENFORT_ON = os.getenv("RENFORT_ON", "true").lower() == "true"
NIVEAU_RENF = float(os.getenv("NIVEAU_RENF", "66.7"))  # % du SL
MODE_RENF = os.getenv("MODE_RENF", "Risque fixe")      # "Risque fixe" ou "Meme lot"
RISQUE_RENF = float(os.getenv("RISQUE_RENF", "1.0"))   # % du solde
SPREAD_PIPS = float(os.getenv("SPREAD_PIPS", "0.3"))
ECART_PCT = float(os.getenv("ECART_PCT", "20.0"))      # Ecart max entree (% du TP)
UNITES_PAR_LOT = 100000.0
TAILLE_PIP = 0.0001

# Paires USD en cotation (le calcul de lot est exact pour elles)
DERIV_WS_URL = os.getenv("DERIV_WS_URL", "wss://api.derivws.com/trading/v1/options/ws/public")  # public, sans auth
SYMBOLES = {
    "EURUSD": "frxEURUSD",
    "GBPUSD": "frxGBPUSD",
}
# Unités de temps : nom -> (granularité en secondes, minutes)
TIMEFRAMES = {
    "M5": (300, 5),
    "M15": (900, 15),
}
BOUCLE_SECONDES = 20
NB_BOUGIES = int(os.getenv("NB_BOUGIES", "400"))
DELAI_APRES_CLOTURE = 4  # secondes d'attente après la clôture d'une bougie
derniere_tranche = {}  # (symbole, tf) -> dernière bougie déjà analysée
initialise = set()     # (symbole, tf) déjà analysés une première fois depuis le démarrage

deja_envoye = set()


# ---------------- Données ----------------
def calc_atr(df, n=14):
    """ATR de Pine (moyenne RMA du True Range)."""
    h, l, c = df["High"], df["Low"], df["Close"]
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    tr.iloc[0] = h.iloc[0] - l.iloc[0]
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def charger(ws, symbole_deriv, granularite, minutes):
    """Bougies récentes depuis l'API Deriv (connexion partagée, sans token)."""
    ws.send(json.dumps({
        "ticks_history": symbole_deriv,
        "style": "candles",
        "granularity": granularite,
        "count": NB_BOUGIES,
        "end": "latest",
    }))
    rep = json.loads(ws.recv())
    if "error" in rep or not rep.get("candles"):
        print("Réponse Deriv :", rep.get("error", "pas de bougies"), flush=True)
        return None
    df = pd.DataFrame(rep["candles"])
    df.index = pd.to_datetime(df["epoch"], unit="s", utc=True)
    df = df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close"})
    df = df[["Open", "High", "Low", "Close"]].astype(float).dropna()
    # On retire la bougie en cours de formation
    maintenant = pd.Timestamp.now(tz="UTC")
    if len(df) and df.index[-1] + pd.Timedelta(minutes=minutes) > maintenant:
        df = df.iloc[:-1]
    return df if len(df) > 30 else None


# ---------------- Logique de l'indicateur ----------------
def detecter(df):
    """Retourne la liste des index de bougies où entry_signal est vrai."""
    atr = calc_atr(df).to_numpy()
    o = df["Open"].to_numpy()
    h = df["High"].to_numpy()
    l = df["Low"].to_numpy()
    c = df["Close"].to_numpy()
    idx = df.index

    bh = bl = None
    actif = False
    signaux = []

    for i in range(1, len(df)):
        a = atr[i]
        # Session UTC 07h-16h, lundi-vendredi (heure d'ouverture de la bougie)
        en_session = idx[i].weekday() < 5 and 7 <= idx[i].hour < 16

        pause = abs(c[i] - o[i]) < a * 0.5 and (h[i] - l[i]) > a
        fort = abs(c[i - 1] - o[i - 1]) > a * 1.5
        trigger = pause and fort and en_session

        bl_prec = bl
        if trigger:
            bh, bl, actif = h[i], l[i], True

        dans_bloc = actif and h[i] >= bl and l[i] <= bh
        cross_up = bl_prec is not None and c[i] > bl and c[i - 1] <= bl_prec
        entry = dans_bloc and cross_up and en_session

        if entry:
            signaux.append(i)
            actif = False
    return signaux, atr


def construire_message(symbole, tf, prix, atr, heure):
    spread = SPREAD_PIPS * TAILLE_PIP
    dist_tp = atr * UNITE_ATR
    dist_sl = dist_tp * RATIO_SL

    tp = prix - dist_tp
    sl = prix + dist_sl
    be = prix - dist_tp / 2
    lim = prix - dist_tp * ECART_PCT / 100
    renf = prix + dist_sl * NIVEAU_RENF / 100
    tp_mt5 = tp + spread
    sl_mt5 = sl + spread
    be_mt5 = prix + spread

    perte_cible = SOLDE * RISQUE_SL / 100
    dist_sl_mt5 = dist_sl + spread
    lot = max(0.01, np.floor(perte_cible / (dist_sl_mt5 * UNITES_PAR_LOT) * 100) / 100)
    demi_lot = np.floor(lot / 2 * 100) / 100
    perte = lot * dist_sl_mt5 * UNITES_PAR_LOT
    gain = lot * (dist_tp - spread) * UNITES_PAR_LOT

    dist_renf = dist_sl * (1 - NIVEAU_RENF / 100) + spread
    lot_renf_risque = max(0.01, np.floor((SOLDE * RISQUE_RENF / 100) / (dist_renf * UNITES_PAR_LOT) * 100) / 100)
    lot_renf = lot if MODE_RENF == "Meme lot" else lot_renf_risque
    perte_renf = lot_renf * dist_renf * UNITES_PAR_LOT
    gain_renf = lot_renf * (dist_sl * NIVEAU_RENF / 100 + dist_tp - spread) * UNITES_PAR_LOT

    perte_tot = perte + perte_renf if RENFORT_ON else perte
    gain_tot = gain + gain_renf if RENFORT_ON else gain

    txt_be = f"fermer {demi_lot:.2f}" if lot >= 0.02 else "pas de 50%"
    lignes = [
        f"🔻 FLIP ZONE {symbole} {tf}",
        f"Bougie : {heure:%Y-%m-%d %H:%M} UTC",
        f"VENTE {lot:.2f} lot",
        f"Limite : {lim:.5f}",
        f"TP MT5 : {tp_mt5:.5f}  (+{gain:.2f}$)",
        f"SL MT5 : {sl_mt5:.5f}  (-{perte:.2f}$)",
        f"BE : {txt_be} puis SL {be_mt5:.5f}",
    ]
    if RENFORT_ON:
        lignes.append(f"Renfort : {renf:.5f}  {lot_renf:.2f} lot")
    else:
        lignes.append("Renfort : non")
    lignes.append(f"Pire : -{perte_tot:.2f}$  Mieux : +{gain_tot:.2f}$")
    return "\n".join(lignes)


# ---------------- Telegram ----------------
def envoyer(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram non configuré :\n" + message, flush=True)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": message},
            timeout=15,
        )
    except Exception as e:
        print("Erreur Telegram :", e, flush=True)


# ---------------- Boucle principale ----------------
def scanner():
    # On ne télécharge que lorsqu'une nouvelle bougie vient de se fermer
    maintenant = time.time()
    a_faire = []
    for symbole, ticker in SYMBOLES.items():
        for tf, (granularite, minutes) in TIMEFRAMES.items():
            tranche = int((maintenant - DELAI_APRES_CLOTURE) // granularite)
            if derniere_tranche.get((symbole, tf)) != tranche:
                a_faire.append((symbole, ticker, tf, granularite, minutes, tranche))
    if not a_faire:
        return

    ws = None
    try:
        ws = create_connection(DERIV_WS_URL, timeout=30)
        for symbole, ticker, tf, granularite, minutes, tranche in a_faire:
            df = None
            for essai in range(2):  # 2 tentatives en cas de timeout
                try:
                    df = charger(ws, ticker, granularite, minutes)
                    if df is not None:
                        break
                except Exception as e:
                    print(f"Erreur {symbole} {tf} :", e, flush=True)
                    raise
                time.sleep(2)
            if df is None:
                continue
            derniere_tranche[(symbole, tf)] = tranche
            signaux, atr = detecter(df)
            if (symbole, tf) not in initialise:
                # Premier passage après démarrage : on mémorise les anciens signaux
                # sans les envoyer, pour ne pas rejouer le passé.
                initialise.add((symbole, tf))
                for i in signaux:
                    deja_envoye.add((symbole, tf, df.index[i]))
                time.sleep(0.5)
                continue
            for i in signaux:
                if i < len(df) - 2:  # uniquement les 2 dernières bougies fermées
                    continue
                cle = (symbole, tf, df.index[i])
                if cle in deja_envoye:
                    continue
                deja_envoye.add(cle)
                msg = construire_message(symbole, tf, df["Close"].iloc[i], atr[i], df.index[i])
                envoyer(msg)
            time.sleep(0.5)
    except Exception as e:
        print("Erreur connexion Deriv :", e, flush=True)
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def boucle():
    envoyer("✅ Flip Zone démarré (M5 + M15).")
    while True:
        scanner()
        time.sleep(BOUCLE_SECONDES)


# ---------------- Mini serveur web (exigé par Render) ----------------
app = Flask(__name__)


@app.route("/")
def accueil():
    return "Flip Zone OK"


threading.Thread(target=boucle, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
