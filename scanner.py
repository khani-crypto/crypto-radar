import os
import time
from datetime import datetime, timezone
import requests

# ================= تنظیمات اصلی =================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

GATE_BASE_URL = "https://api.gateio.ws/api/v4"

TOP_CONTRACTS = 45
MIN_24H_VOL_USD = 50_000_000      # حداقل حجم ۲۴ ساعته: ۵۰ میلیون دلار
MIN_OI_USD = 10_000_000           # حداقل اوپن اینترست: ۱۰ میلیون دلار
MIN_VOL_SPIKE = 2.5               # حداقل جهش حجم نسبت به میانگین ۲۰ کندل
MAJOR_PRICE_CHANGE_PCT = 0.5      # حداقل تغییر قیمت کندل برای ارزهای اصلی (%)
ALT_PRICE_CHANGE_PCT = 1.2        # حداقل تغییر قیمت کندل برای آلت‌کوین‌ها (%)

MAJORS = {"BTC_USDT", "ETH_USDT", "SOL_USDT", "XRP_USDT", "BNB_USDT"}

SESSION = requests.Session()
SESSION.headers.update({"Accept": "application/json", "User-Agent": "CryptoScanner/2.0"})


# ================= توابع دریافت دیتا =================
def fetch_json(url, params=None):
    try:
        resp = SESSION.get(url, params=params, timeout=10)
        if resp.status_code != 200:
            return None
        return resp.json()
    except requests.RequestException:
        return None


def get_top_futures_contracts():
    data = fetch_json(f"{GATE_BASE_URL}/futures/usdt/tickers")
    if not data:
        print("خطا در دریافت لیست تیکرهای فیوچرز از Gate.io")
        return []

    filtered = []
    for item in data:
        vol_usd = float(item.get("volume_24h_settle") or item.get("volume_24h_quote") or 0)
        if vol_usd >= MIN_24H_VOL_USD:
            item["_vol_usd"] = vol_usd
            filtered.append(item)

    filtered.sort(key=lambda x: x["_vol_usd"], reverse=True)
    return filtered[:TOP_CONTRACTS]


def get_candles(contract):
    data = fetch_json(
        f"{GATE_BASE_URL}/futures/usdt/candlesticks",
        params={"contract": contract, "interval": "15m", "limit": 25},
    )
    if not data or len(data) < 22:
        return None
    data.sort(key=lambda c: int(c["t"]))
    return data


def get_oi_stats(contract):
    data = fetch_json(
        f"{GATE_BASE_URL}/futures/usdt/contract_stats",
        params={"contract": contract, "interval": "15m", "limit": 4},
    )
    if not data or len(data) < 2:
        return None

    data.sort(key=lambda x: int(x["time"]))
    curr_oi = float(data[-1].get("open_interest_usd") or 0)
    prev_oi = float(data[-2].get("open_interest_usd") or 0)
    oi_change_pct = ((curr_oi - prev_oi) / prev_oi * 100) if prev_oi > 0 else 0.0
    lsr_taker = float(data[-1].get("lsr_taker") or 1.0)

    return {
        "oi_usd": curr_oi,
        "oi_change_pct": oi_change_pct,
        "lsr_taker": lsr_taker,
    }


def get_spot_cvd(contract):
    # دریافت معاملات اسپات از Gate.io (بدون خطای 451 بایننس در سرورهای آمریکا)
    trades = fetch_json(
        f"{GATE_BASE_URL}/spot/trades",
        params={"currency_pair": contract, "limit": 100},
    )
    if not trades:
        return None

    buy_usd = 0.0
    sell_usd = 0.0
    for t in trades:
        usd_val = float(t.get("amount", 0)) * float(t.get("price", 0))
        if t.get("side") == "buy":
            buy_usd += usd_val
        else:
            sell_usd += usd_val

    total = buy_usd + sell_usd
    if total == 0:
        return None

    return {
        "cvd_usd": buy_usd - sell_usd,
        "buy_ratio": buy_usd / total,
    }


# ================= تحلیل کندل، فیلتر و امتیازدهی =================
def analyze_candles(candles):
    prev_20 = candles[-22:-2]
    curr = candles[-2]  # آخرین کندل بسته‌شده ۱۵ دقیقه‌ای

    high_20 = max(float(c["h"]) for c in prev_20)
    low_20 = min(float(c["l"]) for c in prev_20)

    def candle_vol(c):
        return float(c.get("sum") or c.get("v") or 0)

    avg_vol_20 = sum(candle_vol(c) for c in prev_20) / len(prev_20)
    curr_vol = candle_vol(curr)
    vol_spike = (curr_vol / avg_vol_20) if avg_vol_20 > 0 else 0.0

    open_p = float(curr["o"])
    close_p = float(curr["c"])
    price_change_pct = ((close_p - open_p) / open_p * 100) if open_p > 0 else 0.0

    direction = None
    if close_p > high_20:
        direction = "LONG"
    elif close_p < low_20:
        direction = "SHORT"

    return {
        "direction": direction,
        "close": close_p,
        "price_change_pct": price_change_pct,
        "vol_spike": vol_spike,
        "high_20": high_20,
        "low_20": low_20,
    }


def evaluate_signal(contract, candle_data, oi_data, spot_data):
    # شرط فاندینگ ریت به‌طور کامل حذف شده است
    direction = candle_data["direction"]
    if direction is None:
        return False  # داخل رنج است

    if oi_data["oi_usd"] < MIN_OI_USD:
        return False

    if candle_data["vol_spike"] < MIN_VOL_SPIKE:
        return False

    min_change = MAJOR_PRICE_CHANGE_PCT if contract in MAJORS else ALT_PRICE_CHANGE_PCT
    if direction == "LONG" and candle_data["price_change_pct"] < min_change:
        return False
    if direction == "SHORT" and candle_data["price_change_pct"] > -min_change:
        return False

    # فیلتر فشار خرید/فروش اسپات (در صورت موجود بودن بازار اسپات)
    if spot_data:
        if direction == "LONG" and spot_data["buy_ratio"] < 0.45:
            return False  # فشار فروش فعال اسپات زیاد است
        if direction == "SHORT" and spot_data["buy_ratio"] > 0.55:
            return False  # فشار خرید فعال اسپات زیاد است

    return True


def classify_setup(direction, candle_data, oi_data, spot_data):
    score = 0

    if candle_data["vol_spike"] >= 3.0:
        score += 3
    elif candle_data["vol_spike"] >= 2.5:
        score += 2

    if oi_data["oi_change_pct"] >= 1.5:
        score += 2
    elif oi_data["oi_change_pct"] >= 0.5:
        score += 1

    if spot_data:
        if direction == "LONG" and spot_data["cvd_usd"] > 0:
            score += 2
        elif direction == "SHORT" and spot_data["cvd_usd"] < 0:
            score += 2

    if direction == "LONG" and oi_data["lsr_taker"] > 1.05:
        score += 1
    elif direction == "SHORT" and oi_data["lsr_taker"] < 0.95:
        score += 1

    if direction == "LONG":
        label = "🚀 پامپ قوی (شکست + ورود نقدینگی)" if score >= 5 else "📈 شکست صعودی"
    else:
        label = "🩸 دامپ قوی (شکست + فشار فروش)" if score >= 5 else "📉 شکست نزولی"

    return label, score


# ================= ارسال پیام تلگرام =================
def send_telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("خطا: متغیرهای TELEGRAM_TOKEN یا TELEGRAM_CHAT_ID در Secrets تنظیم نشده‌اند.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
    }
    try:
        resp = SESSION.post(url, json=payload, timeout=10)
        if resp.status_code != 200:
            print(f"خطای تلگرام ({resp.status_code}): {resp.text}")
    except requests.RequestException as e:
        print(f"خطای اتصال به تلگرام: {e}")


def format_alert(contract, ticker, candle_data, oi_data, spot_data, label, score):
    symbol = contract.replace("_USDT", "/USDT")
    direction = candle_data["direction"]
    emoji = "🟢" if direction == "LONG" else "🔴"

    spot_line = "ندارد"
    if spot_data:
        cvd_sign = "+" if spot_data["cvd_usd"] >= 0 else ""
        spot_line = f"{cvd_sign}${spot_data['cvd_usd']:,.0f} (خرید: {spot_data['buy_ratio']*100:.0f}%)"

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"{emoji} <b>{symbol}</b> | {label}\n"
        f"⭐ امتیاز ستاپ: <b>{score}/8</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"💰 قیمت: <code>{candle_data['close']}</code> ({candle_data['price_change_pct']:+.2f}%)\n"
        f"📊 جهش حجم ۱۵m: <b>{candle_data['vol_spike']:.2f}x</b>\n"
        f"📈 حجم ۲۴h: <b>${ticker['_vol_usd']/1e6:.1f}M</b>\n"
        f"🧲 Open Interest: <b>${oi_data['oi_usd']/1e6:.1f}M</b> ({oi_data['oi_change_pct']:+.2f}%)\n"
        f"⚡ Spot CVD اخیر: {spot_line}\n"
        f"🕒 {now_utc}"
    )


# ================= اجرای اصلی =================
def main():
    print("شروع اسکن بازار...")
    contracts = get_top_futures_contracts()
    print(f"تعداد ارزهای واجد شرایط حجم: {len(contracts)}")

    signals_sent = 0
    for ticker in contracts:
        contract = ticker["contract"]
        candles = get_candles(contract)
        if not candles:
            continue

        candle_data = analyze_candles(candles)
        if candle_data["direction"] is None or candle_data["vol_spike"] < MIN_VOL_SPIKE:
            continue

        oi_data = get_oi_stats(contract)
        if not oi_data:
            continue

        spot_data = get_spot_cvd(contract)

        if evaluate_signal(contract, candle_data, oi_data, spot_data):
            label, score = classify_setup(candle_data["direction"], candle_data, oi_data, spot_data)
            msg = format_alert(contract, ticker, candle_data, oi_data, spot_data, label, score)
            send_telegram(msg)
            signals_sent += 1
            print(f"سیگنال ارسال شد: {contract} ({candle_data['direction']} - امتیاز {score})")

        time.sleep(0.15)

    print(f"پایان اسکن | تعداد سیگنال ارسال‌شده: {signals_sent}")


if __name__ == "__main__":
    main()
