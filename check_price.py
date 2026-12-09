"""
星宇航空 TPE ⇄ NRT 機票價格追蹤（v3）
去程固定：2027-01-27 10:10 TPE → NRT（JX802）
回程追蹤三班：2027-02-04 13:45 / 15:40 / 20:10 NRT → TPE

每 30 分鐘：faster-flights（免費）查三種組合的價格
每天 2 次：SerpApi 查「最便宜組合」在各網站（Trip.com、Kiwi、易遊網…）的報價
任一價格 <= TARGET_PRICE → ntfy 推播
"""
import json
import os
from datetime import datetime, timezone, timedelta

import requests

# ===== 可以自己改的設定 =====
OUTBOUND_DATE = "2027-01-27"
RETURN_DATE = "2027-02-04"
OUTBOUND_TIME = (10, 10)
RETURN_TIMES = [(13, 45), (15, 40), (20, 10)]   # 想追蹤的回程起飛時間
TARGET_PRICE = 28000
ADULTS = 1
SERPAPI_HOURS = [12, 0]   # 台灣時間幾點查各網站報價（每次用 3 次額度，一天 2 次 ≈ 每月 180 次）
FAIL_ALERT = 6
# ===========================

NTFY_TOPIC = os.environ["NTFY_TOPIC"]
SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")
DATA_FILE = "data/prices.json"
TW = timezone(timedelta(hours=8))
hhmm = lambda t: f"{t[0]:02d}:{t[1]:02d}"


# ---------- faster-flights：三種回程組合的價格 ----------
def google_prices():
    from fast_flights import (FlightQuery, Passengers, create_query,
                              get_flights, select_flight, get_return_flights)
    q = create_query(
        flights=[
            FlightQuery(date=OUTBOUND_DATE, from_airport="TPE", to_airport="NRT", airlines=["JX"]),
            FlightQuery(date=RETURN_DATE, from_airport="NRT", to_airport="TPE", airlines=["JX"]),
        ],
        trip="round-trip", seat="economy", passengers=Passengers(adults=ADULTS),
        currency="TWD", language="zh-TW", max_stops=0,
    )
    out = next((f for f in get_flights(q)
                if tuple(f.flights[0].departure.time) == OUTBOUND_TIME), None)
    if out is None:
        raise RuntimeError("找不到 10:10 去程")

    prices = {}
    for f in get_return_flights(select_flight(q, out)):
        t = tuple(f.flights[0].departure.time)
        if t in RETURN_TIMES and f.flights[0].airline_code == "JX":
            prices[hhmm(t)] = int(f.price)
    if not prices:
        raise RuntimeError("三班回程都找不到")
    return prices


# ---------- SerpApi：查某個組合在各網站的報價 ----------
def serpapi_booking_options(return_time):
    base = {
        "engine": "google_flights", "departure_id": "TPE", "arrival_id": "NRT",
        "outbound_date": OUTBOUND_DATE, "return_date": RETURN_DATE, "type": "1",
        "currency": "TWD", "hl": "zh-TW", "gl": "tw", "adults": ADULTS,
        "include_airlines": "JX", "stops": "1", "api_key": SERPAPI_KEY,
    }

    def call(extra=None):
        r = requests.get("https://serpapi.com/search.json", params={**base, **(extra or {})}, timeout=60)
        r.raise_for_status()
        d = r.json()
        if "error" in d:
            raise RuntimeError(d["error"])
        return d

    def pick(d, t):
        for o in d.get("best_flights", []) + d.get("other_flights", []):
            if o["flights"][0]["departure_airport"]["time"].endswith(t):
                return o
        return None

    out = pick(call(), hhmm(OUTBOUND_TIME))
    if not out:
        raise RuntimeError("SerpApi 找不到去程")
    back = pick(call({"departure_token": out["departure_token"]}), return_time)
    if not back:
        raise RuntimeError(f"SerpApi 找不到 {return_time} 回程")
    d = call({"booking_token": back["booking_token"]})

    sellers = []
    for b in d.get("booking_options", []):
        info = b.get("together") or b.get("separate_tickets") or {}
        if info.get("price"):
            sellers.append({"site": info.get("book_with", "?"), "price": int(info["price"])})
    sellers.sort(key=lambda s: s["price"])
    return sellers


def notify(title, message, priority="high"):
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title.encode("utf-8"), "Priority": priority,
                 "Tags": "airplane", "Click": "https://www.google.com/travel/flights"},
        timeout=30,
    )


def main():
    with open(DATA_FILE, encoding="utf-8") as f:
        db = json.load(f)
    db["target"] = TARGET_PRICE
    now_dt = datetime.now(TW)
    now = now_dt.strftime("%Y-%m-%d %H:%M")

    # 1) 每 30 分鐘：三種組合的價格
    try:
        prices = google_prices()
        db["fail_count"] = 0
    except Exception as e:
        print("查詢失敗：", e)
        db["history"].append({"time": now, "prices": None, "error": str(e)})
        db["fail_count"] = db.get("fail_count", 0) + 1
        if db["fail_count"] == FAIL_ALERT:
            notify("⚠️ 機票追蹤連續失敗", f"已連續 {FAIL_ALERT} 次查不到價格，請到 GitHub Actions 看錯誤訊息。", "default")
        prices = None

    if prices:
        print(now, prices)
        last = next((h for h in reversed(db["history"]) if h.get("prices")), None)
        if last and last["prices"] == prices:
            last["last_checked"] = now          # 價格沒變就不新增紀錄
        else:
            db["history"].append({"time": now, "prices": prices})

    # 2) 每天 2 次：各網站報價（只查目前最便宜的組合）
    if SERPAPI_KEY and prices and now_dt.hour in SERPAPI_HOURS \
            and db.get("sellers_checked_hour") != now_dt.strftime("%Y-%m-%d %H"):
        best_rt = min(prices, key=prices.get)
        try:
            sellers = serpapi_booking_options(best_rt)
            db["sellers"] = {"time": now, "return_time": best_rt, "list": sellers}
            db["sellers_checked_hour"] = now_dt.strftime("%Y-%m-%d %H")
            print("各網站報價：", sellers)
        except Exception as e:
            print("SerpApi 失敗：", e)

    # 3) 判斷要不要通知：取「航空公司價」和「最便宜網站價」中最低的
    candidates = []
    if prices:
        candidates += [(p, f"回程 {rt}", "Google 航班") for rt, p in prices.items()]
    s = db.get("sellers")
    if s and s.get("list") and s["time"][:10] == now[:10]:
        top = s["list"][0]
        candidates.append((top["price"], f"回程 {s['return_time']}", top["site"]))

    if candidates:
        price, combo, site = min(candidates)
        last_alert = db.get("last_alert_price")
        if price <= TARGET_PRICE and (last_alert is None or price < last_alert):
            lines = [f"去 1/27 10:10・{combo}", f"最低：{site} NT${price:,}"]
            if prices:
                lines.append("各組合：" + "、".join(f"{rt} ${p:,}" for rt, p in sorted(prices.items())))
            notify(f"✈️ 星宇機票降價！NT${price:,}", "\n".join(lines))
            db["last_alert_price"] = price
        elif price > TARGET_PRICE:
            db["last_alert_price"] = None

    db["last_run"] = now
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
