import csv
import json
import os
import re
from datetime import datetime, timezone, timedelta
import urllib.request
import urllib.error
import urllib.parse

BASE_URL = "https://www.eldorado.gg/api/predefinedOffers"
CSV_FILE = "market_week.csv"
STATE_FILE = "seller_state.json"

PAGE1_OTHER_COUNT = 6  # 1 Featured + 6 Other sellers = 7 sellers on Page 1
SELLER_FEE = 0.05
TARGET_PACKS = {800, 2400, 4500, 9000, 12500}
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

QUERY_PROBES = [
    lambda a, v, oid: f"{BASE_URL}/game?gameId=16&category=TopUp&te_v0={urllib.parse.quote(v)}&pageIndex=1&pageSize=24",
    lambda a, v, oid: f"{BASE_URL}/game?gameId=16&category=TopUp&queryAttributes%5B{urllib.parse.quote(a)}%5D={urllib.parse.quote(v)}&pageIndex=1&pageSize=24",
    lambda a, v, oid: f"{BASE_URL}/game?gameId=16&category=TopUp&queryAttributes.{urllib.parse.quote(a)}={urllib.parse.quote(v)}&pageIndex=1&pageSize=24",
    lambda a, v, oid: f"{BASE_URL}/game?gameId=16&category=TopUp&queryAttributes={urllib.parse.quote(json.dumps({a: v}))}&pageIndex=1&pageSize=24",
    lambda a, v, oid: f"{BASE_URL}/game?gameId=16&category=TopUp&queryAttributes%5B0%5D.Key={urllib.parse.quote(a)}&queryAttributes%5B0%5D.Value={urllib.parse.quote(v)}&pageIndex=1&pageSize=24",
    lambda a, v, oid: f"{BASE_URL}/game?gameId=16&category=TopUp&attributes%5B{urllib.parse.quote(a)}%5D={urllib.parse.quote(v)}&pageIndex=1&pageSize=24",
    lambda a, v, oid: f"{BASE_URL}/game?gameId=16&category=TopUp&attributeId={urllib.parse.quote(a)}&attributeValueId={urllib.parse.quote(v)}&pageIndex=1&pageSize=24",
    lambda a, v, oid: f"{BASE_URL}/{urllib.parse.quote(oid)}/otherOffers?pageIndex=1&pageSize=24",
]


def get_json(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_vbucks_attr(offer: dict):
    for attr in offer.get("attributes") or []:
        if attr.get("id") == "fortnite-v-bucks":
            vals = attr.get("values") or []
            if vals:
                val_id = str(vals[0].get("id") or "")
                label = str(vals[0].get("name") or val_id)
                digits = re.sub(r"[^\d]", "", label)
                vb = int(digits) if digits else 0
                return vb, "fortnite-v-bucks", val_id
    return 0, "", ""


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
    offer = item.get("offer") or {}
    px_obj = offer.get("pricePerUnitInUSD") or offer.get("pricePerUnit") or {}
    price = float(px_obj.get("amount") or 0)
    user = item.get("user") or {}
    ui = item.get("userOrderInfo") or {}
    dt = item.get("deliveryTime") or {}
    deliv_raw = (
        dt.get("deliveryTimeMedian")
        or dt.get("expectedTime")
        or offer.get("guaranteedDeliveryTime")
        or ""
    )
    return {
        "id": str(offer.get("id") or ""),
        "state": str(offer.get("offerState") or ""),
        "seller": str(user.get("username") or "?"),
        "price": round(price, 5),
        "deliv_min": parse_deliv_min(deliv_raw),
        "score": ui.get("reviewScore", ""),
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

    # 1. Fetch the Featured Top 1 seller for each target pack
    base = get_json(f"{BASE_URL}/game?gameId=16&category=TopUp&pageIndex=1&pageSize=50")
    featured_by_pack = {}
    for item in base.get("results") or []:
        offer = item.get("offer") or {}
        if offer.get("offerState") != "Active":
            continue
        vb, attr_id, val_id = get_vbucks_attr(offer)
        if vb in TARGET_PACKS and val_id:
            featured_by_pack[vb] = {
                "attr_id": attr_id,
                "val_id": val_id,
                "seller_info": parse_seller_item(item),
            }

    # 2. Detect the endpoint/query that returns the full list of "Other sellers"
    chosen_probe = None
    sample_vb = sorted(featured_by_pack.keys())[0]
    sample_meta = featured_by_pack[sample_vb]
    for probe_fn in QUERY_PROBES:
        url = probe_fn(sample_meta["attr_id"], sample_meta["val_id"], sample_meta["seller_info"]["id"])
        try:
            data = get_json(url)
            res = data.get("results") or []
            if len(res) > 1:
                chosen_probe = probe_fn
                break
        except Exception:
            continue

    # 3. Overwrite CSV if it only contains the earlier single-seller test rows
    write_header = True
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.readlines() if ln.strip()]
        if len(lines) > 15:
            write_header = False

    mode = "w" if write_header else "a"
    new_state = {}
    rows_written = 0

    with open(CSV_FILE, mode, newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(HEADERS)

        for vb in sorted(featured_by_pack.keys()):
            meta = featured_by_pack[vb]
            top1 = meta["seller_info"]
            other_sellers = []
            total_competitors = 1

            if chosen_probe:
                url = chosen_probe(meta["attr_id"], meta["val_id"], top1["id"])
                try:
                    data = get_json(url)
                    raw_list = data.get("results") or []
                    active_others = []
                    for it in raw_list:
                        parsed = parse_seller_item(it)
                        if parsed["state"] != "Active" or parsed["price"] <= 0:
                            continue
                        if parsed["id"] == top1["id"]:
                            continue
                        active_others.append(parsed)

                    rc = int(data.get("recordCount") or 0)
                    total_competitors = max(rc, len(active_others) + 1)
                    other_sellers = active_others[:PAGE1_OTHER_COUNT]
                except Exception as e:
                    print(f"Warning: other sellers fetch failed for {vb}: {e}")

            # Build the 7 Page-1 slots: Slot 1 = Featured Top 1, Slots 2..7 = Page 1 Other Sellers
            page1_slots = [("Top1_Featured", top1)] + [
                ("Page1_Other", s) for s in other_sellers
            ]
            prev_slots = prev_state.get(str(vb), [])
            cur_slot_ids = []

            for idx, (role, s) in enumerate(page1_slots, start=1):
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

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(new_state, f, indent=2)

    print(
        f"Logged {rows_written} Page-1 seller slots across {len(featured_by_pack)} packs "
        f"(other_sellers_probe={'OK' if chosen_probe else 'NONE'}) at {ts_str} EET"
    )


if __name__ == "__main__":
    main()
