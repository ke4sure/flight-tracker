"""
星宇航空 TPE ⇄ NRT 機票價格追蹤（v2：每 30 分鐘）
去程 2027-01-27 10:10 TPE → NRT
回程 2027-02-04 20:10 NRT → TPE

主力：faster-flights（免費，直接讀 Google Flights，不限次數）
備援：SerpApi（主力失敗時才用，省額度；沒設定 SERPAPI_KEY 就不用）
價格 <= TARGET_PRICE → ntfy 推播到手機
"""
import json
import os
from datetime import datetime, timezone, timedelta

import requests

# ===== 可以自己改的設定 =====
OUTBOUND_DATE = "2027-01-27"
RETURN_DATE = "2027-02-04"
OUTBOUND_TIME = (10, 10)   # 去程起飛時間
RETURN_TIME = (20, 10)     # 回程起飛時間
TARGET_PRICE = 28000       # 目標價（台幣）
ADULTS = 1                 # 人數
FAIL_ALERT = 6             # 連續失敗幾次就通知你（6 次 ≈ 3 小時）
# ===========================

NTFY_TOPIC = os.environ["NTFY_TOPIC"]
SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")
DATA_FILE = "data/prices.json"
TW = timezone(timedelta(hours=8))


# ---------- 主力：faster-flights ----------
def price_from_google():
    from fast_flights import (FlightQuery, Passengers, create_query,
                              get_flights, select_flight, get_return_flights)

    q = create_query(
        flights=[
            FlightQuery(date=OUTBOUND_DATE, from_airport="TPE", to_airport="NRT", airlines=["JX"]),
            FlightQuery(date=RETURN_DATE, from_airport="NRT", to_airport="TPE", airlines=["JX"]),
        ],
        trip="round-trip",
        seat="economy",
        passengers=Passengers(adults=ADULTS),
        currency="TWD",
        language="zh-TW",
        max_stops=0,
    )

    out = next((f for f in get_flights(q)
                if tuple(f.flights[0].departure.time) == OUTBOUND_TIME), None)
    if out is None:
        raise RuntimeError("Google：找不到 10:10 去程")

    back = next((f for f in get_return_flights(select_flight(q, out))
                 if tuple(f.flights[0].departure.time) == RETURN_TIME), None)
    if back is None:
        raise RuntimeError("Google：找不到 20:10 回程")

    no = lambda f: f.flights[0].airline_code + f.flights[0].flight_number
    return int(back.price), f"{no(out)} / {no(back)}", "google"


# ---------- 備援：SerpApi ----------
def price_from_serpapi():
    if not SERPAPI_KEY:
        raise RuntimeError("沒有設定 SERPAPI_KEY，跳過備援")
    base = {
        "engine": "google_flights", "departure_id": "TPE", "arrival_id": "NRT",
        "outbound_date": OUTBOUND_DATE, "return_date": RETURN_DATE, "type": "1",
        "currency": "TWD", "hl": "zh-TW", "gl": "tw", "adults": ADULTS,
        "include_airlines": "JX", "stops": "1", "api_key": SERPAPI_KEY,
    }

    def search(extra=None):
        r = requests.get("https://serpapi.com/search.json", params={**base, **(extra or {})}, timeout=60)
        r.raise_for_status()
        d = r.json()
        if "error" in d:
            raise RuntimeError(d["error"])
        return d.get("best_flights", []) + d.get("other_flights", [])

    hhmm = lambda t: f"{t[0]:02d}:{t[1]:02d}"
    pick = lambda opts, t: next((o for o in opts
                                 if o["flights"][0]["departure_airport"]["time"].endswith(hhmm(t))), None)

    out = pick(search(), OUTBOUND_TIME)
    if not out:
        raise RuntimeError("SerpApi：找不到去程")
    back = pick(search({"departure_token": out["departure_token"]}), RETURN_TIME)
    if not back:
        raise RuntimeError("SerpApi：找不到回程")
    return back["price"], f'{out["flights"][0]["flight_number"]} / {back["flights"][0]["flight_number"]}', "serpapi"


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
    now = datetime.now(TW).strftime("%Y-%m-%d %H:%M")

    price = None
    errors = []
    for fn in (price_from_google, price_from_serpapi):
        try:
            price, flights, source = fn()
            break
        except Exception as e:
            errors.append(f"{fn.__name__}: {e}")
            print("失敗：", errors[-1])

    if price is None:
        db["history"].append({"time": now, "price": None, "error": " | ".join(errors)})
        db["fail_count"] = db.get("fail_count", 0) + 1
        if db["fail_count"] == FAIL_ALERT:
            notify("⚠️ 機票追蹤連續失敗", f"已連續 {FAIL_ALERT} 次查不到價格，請到 GitHub Actions 看錯誤訊息。", "default")
    else:
        print(f"{now}  {flights}  NT${price:,}  ({source})")
        db["fail_count"] = 0
        last_rec = next((h for h in reversed(db["history"]) if h.get("price")), None)
        # 價格沒變就不重複記錄，避免 json 太大（只更新最後檢查時間）
        if last_rec and last_rec["price"] == price:
            last_rec["last_checked"] = now
        else:
            db["history"].append({"time": now, "price": price, "flights": flights, "source": source})

        last_alert = db.get("last_alert_price")
        if price <= TARGET_PRICE and (last_alert is None or price < last_alert):
            notify(f"✈️ 星宇機票降價！NT${price:,}",
                   f"{flights}\n{OUTBOUND_DATE} 去 / {RETURN_DATE} 回\n已低於目標 NT${TARGET_PRICE:,}，快去訂！")
            db["last_alert_price"] = price
        elif price > TARGET_PRICE:
            db["last_alert_price"] = None

    db["last_run"] = now
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
