import csv
import json
import os
import re
from datetime import datetime, timezone, timedelta
import urllib.request
import urllib.error

BASE_URL = "https://www.eldorado.gg/api/predefinedOffers/game"
CSV_FILE = "market_week.csv"
STATE_FILE = "seller_state.json"

# Exact defaults from app_2.html
PAGE1_SIZE = 7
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
    "Display1_Price",
    "Display1_Seller",
    "Display1_Delivery_Min",
    "Cheapest_Price",
    "Page1_Cutoff_Price",
    "Top3_Avg_Price",
    "Competitors_Count",
    "Page1_Turnover",
    "Page1_Payoneer_Profit_EGP",
    "Page1_USDC_Profit_EGP",
]


def fetch_page(page_index: int, page_size: int) -> dict:
    url = (
        f"{BASE_URL}?gameId=16&category=TopUp"
        f"&pageIndex={page_index}&pageSize={page_size}"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_all_offers() -> list:
    page_size = 50
    for size in (50, 24, 10):
        try:
            first = fetch_page(1, size)
            page_size = size
            break
        except urllib.error.HTTPError as e:
            if e.code in (400, 422) and size > 10:
                continue
            raise

    results = list(first.get("results") or [])
    total_pages = min(int(first.get("totalPages") or 1), 60)
    for page in range(2, total_pages + 1):
        data = fetch_page(page, page_size)
        batch = data.get("results") or []
        if not batch:
            break
        results.extend(batch)
    return results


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


def extract_pack_vb(offer: dict) -> int:
    attrs = offer.get("attributes") or []
    target = next((a for a in attrs if a.get("id") == "fortnite-v-bucks"), None)
    if not target and attrs:
        target = attrs[0]
    if not target:
        return 0
    vals = target.get("values") or []
    if not vals:
        return 0
    label = str(vals[0].get("name") or vals[0].get("id") or "")
    digits = re.sub(r"[^\d]", "", label)
    return int(digits) if digits else 0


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

    raw_items = fetch_all_offers()
    by_pack = {}

    for item in raw_items:
        offer = item.get("offer") or {}
        if offer.get("offerState") != "Active":
            continue
        vb = extract_pack_vb(offer)
        if vb <= 0:
            continue
        px_obj = offer.get("pricePerUnitInUSD") or offer.get("pricePerUnit") or {}
        price = float(px_obj.get("amount") or 0)
        if price <= 0:
            continue

        user = item.get("user") or {}
        dt = item.get("deliveryTime") or {}
        deliv_raw = (
            dt.get("deliveryTimeMedian")
            or dt.get("expectedTime")
            or offer.get("guaranteedDeliveryTime")
            or ""
        )
        by_pack.setdefault(vb, []).append(
            {
                "id": str(offer.get("id") or ""),
                "seller": str(user.get("username") or "?"),
                "price": price,
                "deliv_min": parse_deliv_min(deliv_raw),
            }
        )

    # Replace header if CSV only contains the empty 1-line header
    write_header = True
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.readlines() if ln.strip()]
        if len(lines) > 1:
            write_header = False

    mode = "w" if write_header else "a"
    new_state = {}
    rows_written = 0

    with open(CSV_FILE, mode, newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(HEADERS)

        for vb in sorted(by_pack.keys()):
            offers = by_pack[vb]
            d1 = offers[0]
            prices_sorted = sorted(o["price"] for o in offers)
            cheapest = prices_sorted[0]
            top3_avg = round(sum(prices_sorted[:3]) / min(3, len(prices_sorted)), 5)

            page1_slice = offers[:PAGE1_SIZE]
            page1_cutoff = page1_slice[-1]["price"]

            cur_p1_ids = [o["id"] for o in page1_slice if o["id"]]
            prev_p1_ids = set(prev_state.get(str(vb), []))
            turnover = (
                sum(1 for oid in prev_p1_ids if oid not in cur_p1_ids)
                if prev_p1_ids
                else 0
            )
            new_state[str(vb)] = cur_p1_ids

            writer.writerow(
                [
                    ts_str,
                    day_name,
                    now.hour,
                    now.minute,
                    vb,
                    round(d1["price"], 5),
                    d1["seller"],
                    d1["deliv_min"],
                    round(cheapest, 5),
                    round(page1_cutoff, 5),
                    top3_avg,
                    len(offers),
                    turnover,
                    profit_egp(page1_cutoff, vb, PAYONEER),
                    profit_egp(page1_cutoff, vb, USDC),
                ]
            )
            rows_written += 1

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(new_state, f, indent=2)

    print(f"Logged {rows_written} V-Bucks packs at {ts_str} EET")


if __name__ == "__main__":
    main()
