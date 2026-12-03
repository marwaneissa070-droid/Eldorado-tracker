import csv
import gzip
import http.client
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta

HOST = "www.eldorado.gg"
BASE_PATH = "/api/predefinedOffers/augmentedGame"
CSV_FILE = "market_week.csv"
STATE_FILE = "seller_state.json"

TARGET_PACKS = [800, 2400, 4500, 9000, 12500]
SELLER_FEE = 0.05
PACK_COSTS_EGP = {
    800: 150.0,
    2400: 370.0,
    4500: 590.0,
    9000: 1180.0,
    12500: 1650.0,
}
WITHDRAW_BALANCE = 250.0
PAYONEER = {"fx": 52.29001, "wf": 0.04, "ff": 2.0}
USDC = {"fx": 56.0, "wf": 0.06, "ff": 20.0}

HEADERS = [
    "Timestamp_EET",
    "DayOfWeek",
    "Hour_EET",
    "Minute",
    "Pack",
    "Page1_Slot",
    "Slot_Role",
    "Seller",
    "Price_USD",
    "Delivery_Min",
    "Review_Score",
    "Reviews_Count",
    "Total_Competitors",
    "Slot_Changed",
    "Payoneer_Profit_EGP",
    "USDC_Profit_EGP",
]

REQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Encoding": "gzip",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.eldorado.gg/",
    "Connection": "keep-alive",
}


class EldoradoClient:
    def __init__(self, host: str = HOST, timeout: int = 25):
        self.host = host
        self.timeout = timeout
        self.conn = None

    def _connect(self):
        self.close()
        self.conn = http.client.HTTPSConnection(self.host, timeout=self.timeout)

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def get_json(self, path: str, retries: int = 4) -> dict:
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                if self.conn is None:
                    self._connect()
                self.conn.request("GET", path, headers=REQ_HEADERS)
                resp = self.conn.getresponse()
                raw = resp.read()
                if resp.getheader("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                if resp.status == 200:
                    return json.loads(raw.decode("utf-8"))
                last_err = RuntimeError(f"HTTP {resp.status} for {path}")
                self.close()
            except Exception as e:
                last_err = e
                self.close()

            if attempt < retries:
                sleep_s = 2 ** attempt
                print(f"Retry {attempt}/{retries - 1} for {path} after {type(last_err).__name__} (waiting {sleep_s}s)...")
                time.sleep(sleep_s)

        raise last_err


def parse_deliv_min(raw: str):
    if not raw:
        return ""
    m = re.match(r"^(?:(\d+)\.)?(\d+):(\d+):(\d+(?:\.\d+)?)$", str(raw).strip())
    if not m:
        return ""
    days = int(m.group(1) or 0)
    hours = int(m.group(2))
    mins = int(m.group(3))
    secs = float(m.group(4))
    return round(days * 1440 + hours * 60 + mins + secs / 60.0, 2)


def parse_seller_item(item: dict) -> dict:
    offer = item.get("offer") if isinstance(item.get("offer"), dict) else item
    px_obj = offer.get("pricePerUnitInUSD") or offer.get("pricePerUnit") or {}
    price = float(px_obj.get("amount") or 0)
    user = item.get("user") or offer.get("user") or {}
    ui = item.get("userOrderInfo") or offer.get("userOrderInfo") or {}
    dt = item.get("deliveryTime") or offer.get("deliveryTime") or {}
    deliv_raw = (
        dt.get("deliveryTimeMedian")
        or dt.get("expectedTime")
        or offer.get("guaranteedDeliveryTime")
        or ""
    )
    score = ui.get("reviewScore")
    return {
        "id": str(offer.get("id") or ""),
        "seller": str(user.get("username") or "?"),
        "price": round(price, 5),
        "deliv_min": parse_deliv_min(deliv_raw),
        "score": round(float(score), 2) if score is not None else "",
        "reviews": ui.get("ratingCount", ""),
    }


def profit_egp(price_usd: float, vb: int, method: dict) -> str:
    cost = PACK_COSTS_EGP.get(vb)
    if cost is None or price_usd <= 0:
        return ""
    net_usd = price_usd * (1.0 - SELLER_FEE)
    total_fee = WITHDRAW_BALANCE * method["wf"] + method["ff"]
    drag_rate = min(1.0, total_fee / WITHDRAW_BALANCE)
    final_egp = net_usd * (1.0 - drag_rate) * method["fx"]
    return str(round(final_egp - cost, 2))


def main():
    eet = timezone(timedelta(hours=2))
    now = datetime.now(eet)
    ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
    day_name = now.strftime("%A")

    prev_state = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                prev_state = json.load(f)
        except Exception:
            prev_state = {}

    expected_header = ",".join(HEADERS)
    write_header = True
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f.readlines() if ln.strip()]
        if lines and lines[0] == expected_header and len(lines) > 1:
            write_header = False

    mode = "w" if write_header else "a"
    new_state = dict(prev_state)
    rows_written = 0
    client = EldoradoClient()

    try:
        with open(CSV_FILE, mode, newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if write_header:
                writer.writerow(HEADERS)

            for vb in TARGET_PACKS:
                val_param = f"{vb}vbucks"
                try:
                    top_path = (
                        f"{BASE_PATH}/topOffer?gameId=16&category=TopUp"
                        f"&pageSize=1&fortnite-v-bucks={val_param}&useNewTopUpScores=true"
                    )
                    top_data = client.get_json(top_path)
                    time.sleep(0.35)

                    rem_path = (
                        f"{BASE_PATH}/remainingOffers?gameId=16&category=TopUp"
                        f"&pageIndex=1&pageSize=6&fortnite-v-bucks={val_param}&useNewTopUpScores=true"
                    )
                    rem_data = client.get_json(rem_path)
                    time.sleep(0.35)
                except Exception as e:
                    print(f"Skipping {vb} V-Bucks after retries failed: {e}")
                    continue

                top_results = top_data.get("results")
                if isinstance(top_results, list) and top_results:
                    top_item = top_results[0]
                elif isinstance(top_data, dict) and (top_data.get("offer") or top_data.get("id")):
                    top_item = top_data
                else:
                    top_item = None

                top1 = parse_seller_item(top_item) if top_item else None
                rem_results = rem_data.get("results") or []
                other_count = int(rem_data.get("recordCount") or len(rem_results))
                total_competitors = other_count + (1 if top1 and top1["price"] > 0 else 0)

                slots = []
                if top1 and top1["price"] > 0:
                    slots.append(("Top1_Featured", top1))

                for item in rem_results:
                    parsed = parse_seller_item(item)
                    if parsed["price"] <= 0:
                        continue
                    if top1 and parsed["id"] == top1["id"]:
                        continue
                    slots.append(("Page1_Other", parsed))
                    if len(slots) >= 7:
                        break

                prev_slots = prev_state.get(str(vb), [])
                cur_slot_ids = []

                for idx, (role, s) in enumerate(slots, start=1):
                    cur_slot_ids.append(s["id"])
                    changed = (
                        1
                        if (len(prev_slots) >= idx and prev_slots[idx - 1] != s["id"])
                        else 0
                    )
                    writer.writerow(
                        [
                            ts_str,
                            day_name,
                            now.hour,
                            now.minute,
                            vb,
                            idx,
                            role,
                            s["seller"],
                            s["price"],
                            s["deliv_min"],
                            s["score"],
                            s["reviews"],
                            total_competitors,
                            changed,
                            profit_egp(s["price"], vb, PAYONEER),
                            profit_egp(s["price"], vb, USDC),
                        ]
                    )
                    rows_written += 1

                new_state[str(vb)] = cur_slot_ids
    finally:
        client.close()

    if rows_written == 0:
        raise RuntimeError("No packs could be fetched in this run.")

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(new_state, f, indent=2)

    print(f"Logged {rows_written} Page-1 seller slots at {ts_str} EET")


if __name__ == "__main__":
    main()
