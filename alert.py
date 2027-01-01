import os
import time
import pyotp
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta, timezone
from SmartApi import SmartConnect

# 1. Read Secrets & Mobile Dropdown Inputs
API_KEY      = os.environ["ANGEL_API_KEY"]
CLIENT_ID    = os.environ["ANGEL_CLIENT_ID"]
PIN          = os.environ["ANGEL_PIN"]
TOTP_SECRET  = os.environ["ANGEL_TOTP_SECRET"]
NTFY_TOPIC   = os.environ["NTFY_TOPIC"]

INSTRUMENT   = os.environ.get("INPUT_INSTRUMENT", "OPTION")
EXPIRY_STR   = os.environ.get("INPUT_EXPIRY", "05JAN2027").upper().strip()
STRIKE       = float(os.environ.get("INPUT_STRIKE", "25500"))
OPT_TYPE     = os.environ.get("INPUT_OPT_TYPE", "PE").upper().strip()
TIMEFRAME    = os.environ.get("INPUT_TIMEFRAME", "ONE_HOUR")
TARGET_RSI   = float(os.environ.get("INPUT_TARGET_RSI", "40"))
TRIGGER_MODE = os.environ.get("INPUT_TRIGGER_MODE", "ANY_HIT")
RUN_MINUTES  = int(os.environ.get("INPUT_RUN_MINUTES", "120"))
SEND_TEST    = os.environ.get("INPUT_SEND_TEST", "false").lower() == "true"

RSI_LEN      = 14
RSI_BUFFER   = 0.5
POLL_SECONDS = 20

TF_MINUTES = {"FIVE_MINUTE": 5, "FIFTEEN_MINUTE": 15, "ONE_HOUR": 60}
CANDLE_MINS = TF_MINUTES.get(TIMEFRAME, 60)

def send_alarm(title, body):
    topic = NTFY_TOPIC.strip().replace("https://ntfy.sh/", "").strip("/")
    url = f"https://ntfy.sh/{topic}"
    headers = {"Title": title, "Priority": "5", "Tags": "rotating_light"}
    r = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=15)
    print(f"  -> ntfy sent (HTTP {r.status_code})", flush=True)

def find_option_token(expiry_str, strike, opt_type):
    url = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
    data = requests.get(url, timeout=30).json()
    for row in data:
        if (
            row.get("exch_seg") == "NFO"
            and row.get("name") == "NIFTY"
            and str(row.get("expiry", "")).upper().strip() == expiry_str
            and str(row.get("symbol", "")).upper().endswith(opt_type)
        ):
            try:
                if abs(float(row["strike"]) / 100.0 - strike) < 0.01:
                    return row["token"], row["symbol"]
            except Exception:
                continue
    raise ValueError(f"Option not found: NIFTY {expiry_str} {int(strike)} {opt_type}")

def compute_wilder_rsi(close_series, length=14):
    delta = close_series.diff()
    gain  = delta.clip(lower=0.0)
    loss  = (-delta).clip(lower=0.0)
    avg_g = gain.ewm(alpha=1.0 / length, adjust=False).mean()
    avg_l = loss.ewm(alpha=1.0 / length, adjust=False).mean()
    rs    = avg_g / avg_l.replace(0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))

def fetch_history_with_retry(smartApi, exchange, token, timeframe, lookback_days):
    for attempt in range(5):
        try:
            ist_now = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).replace(tzinfo=None)
            start_dt = ist_now - timedelta(days=lookback_days)
            params = {
                "exchange":    exchange,
                "symboltoken": str(token),
                "interval":    timeframe,
                "fromdate":    start_dt.strftime("%Y-%m-%d 09:15"),
                "todate":      ist_now.strftime("%Y-%m-%d %H:%M"),
            }
            res = smartApi.getCandleData(params)
            if res.get("status") and res.get("data"):
                df = pd.DataFrame(res["data"], columns=["datetime", "open", "high", "low", "close", "volume"])
                df["datetime"] = pd.to_datetime(df["datetime"]).dt.tz_localize(None)
                df["close"] = df["close"].astype(float)
                return df.sort_values("datetime").reset_index(drop=True)
        except Exception as e:
            print(f"History fetch attempt {attempt+1} failed: {e}", flush=True)
        time.sleep(5 * (attempt + 1))
    return None

# 2. Login to Angel One SmartAPI (20s timeout instead of 7s)
smartApi = SmartConnect(api_key=API_KEY, timeout=20)
totp = pyotp.TOTP(TOTP_SECRET).now()
session = smartApi.generateSession(CLIENT_ID, PIN, totp)
if not session.get("status"):
    raise RuntimeError(f"Angel One Login Failed: {session}")
print("Logged into Angel One SmartAPI.", flush=True)

# 3. Resolve Instrument Token
if INSTRUMENT == "NIFTY_SPOT":
    EXCHANGE, TOKEN, SYMBOL = "NSE", "99926000", "NIFTY 50"
else:
    EXCHANGE = "NFO"
    TOKEN, SYMBOL = find_option_token(EXPIRY_STR, STRIKE, OPT_TYPE)
print(f"Tracking: {SYMBOL} ({EXCHANGE}:{TOKEN}) | TF: {TIMEFRAME} | Target RSI: {TARGET_RSI}", flush=True)

if SEND_TEST:
    send_alarm("NIFTY ALARM - TEST", f"NIFTY ALARM: Test ping for {SYMBOL} ({TIMEFRAME}) RSI {TARGET_RSI}")

# 4. Fetch Historical Candles ONCE at Startup
lookback_days = 20 if TIMEFRAME == "ONE_HOUR" else 10
hist_df = fetch_history_with_retry(smartApi, EXCHANGE, TOKEN, TIMEFRAME, lookback_days)
if hist_df is None:
    raise RuntimeError("Could not fetch initial historical candles.")
print(f"Loaded {len(hist_df)} historical candles. Switching to fast LTP polling...", flush=True)

# 5. Fast LTP Poll Loop (Refreshes History Only When a New Candle Opens)
end_time = time.time() + (RUN_MINUTES * 60)
last_hist_refresh = time.time()
last_alerted_bucket = None

while time.time() < end_time:
    ist_now = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).replace(tzinfo=None)
    hhmm = ist_now.strftime("%H:%M")

    if hhmm > "15:30":
        print(f"[{hhmm} IST] Market closed. Stopping job.", flush=True)
        break
    if hhmm < "09:15":
        time.sleep(30)
        continue

    # Refresh historical candles once per candle period
    if time.time() - last_hist_refresh >= CANDLE_MINS * 60:
        new_df = fetch_history_with_retry(smartApi, EXCHANGE, TOKEN, TIMEFRAME, lookback_days)
        if new_df is not None:
            hist_df = new_df
            last_hist_refresh = time.time()

    try:
        ltp_res = smartApi.ltpData(EXCHANGE, SYMBOL, str(TOKEN))
        if not ltp_res.get("status") or not ltp_res.get("data"):
            time.sleep(POLL_SECONDS)
            continue

        curr_ltp = float(ltp_res["data"]["ltp"])

        # Update the latest forming candle's close with live LTP
        closes = hist_df["close"].copy()
        closes.iloc[-1] = curr_ltp
        rsi_series = compute_wilder_rsi(closes, RSI_LEN)

        curr_rsi = float(rsi_series.iloc[-1])
        prev_rsi = float(rsi_series.iloc[-2])
        mins_since_open = (ist_now.hour * 60 + ist_now.minute) - (9 * 60 + 15)
        curr_bucket = mins_since_open // CANDLE_MINS


        print(f"[{hhmm} IST] {SYMBOL} | LTP: {curr_ltp:.2f} | {TIMEFRAME} RSI: {curr_rsi:.2f}", flush=True)

        if TRIGGER_MODE == "BELOW_OR_EQUAL":
            hit = curr_rsi <= (TARGET_RSI + RSI_BUFFER)
        elif TRIGGER_MODE == "ABOVE_OR_EQUAL":
            hit = curr_rsi >= (TARGET_RSI - RSI_BUFFER)
        else:
            crossed_dn = (prev_rsi > TARGET_RSI) and (curr_rsi <= TARGET_RSI)
            crossed_up = (prev_rsi < TARGET_RSI) and (curr_rsi >= TARGET_RSI)
            in_zone    = abs(curr_rsi - TARGET_RSI) <= RSI_BUFFER
            hit = crossed_dn or crossed_up or in_zone

        if hit and last_alerted_bucket != curr_bucket:
            msg = f"NIFTY ALARM: {SYMBOL} {TIMEFRAME} RSI hit {curr_rsi:.2f} (Target {TARGET_RSI}) | LTP: {curr_ltp:.2f}"
            send_alarm(f"NIFTY ALARM: {SYMBOL}", msg)
            last_alerted_bucket = curr_bucket

    except Exception as e:
        print(f"[{hhmm} IST] Temporary skip: {e}", flush=True)

    time.sleep(POLL_SECONDS)

print("Alert session finished.", flush=True)
