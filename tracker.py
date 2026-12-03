import csv
import json
import os
import re
from datetime import datetime, timezone, timedelta
import urllib.request
import urllib.error
import urllib.parse

BASE_URL = "https://www.eldorado.gg/api/predefinedOffers/game"
CSV_FILE = "market_week.csv"
STATE_FILE = "seller_state.json"

PAGE1_SIZE = 7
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

FILTER_VARIANTS = [
    lambda a, v: f"queryAttributes%5B{urllib.parse.quote(a)}%5D={urllib.parse.quote(v)}",
    lambda a, v: f"queryAttributes.{urllib.parse.quote(a)}={urllib.parse.quote(v)}",
    lambda a, v: f"queryAttributes={urllib.parse.quote(json.dumps({a: v}))}",
    lambda a, v: f"queryAttributes%5B0%5D.Key={urllib.parse.quote(a)}&queryAttributes%5B0%5D.Value={urllib.parse.quote(v)}",
    lambda a, v: f"attributes%5B{urllib.parse.quote(a)}%5D={urllib.parse.quote(v)}",
    lambda a, v: f"attributeId={urllib.parse.quote(a)}&attributeValueId={urllib.parse.quote(v)}",
]


def fetch_page(page_index: int, page_size: int, extra_query: str = "") -> dict:
    url = (
        f"{BASE_URL}?gameId=16&category=TopUp"
        f"&pageIndex={page_index}&pageSize={page_size}"
    )
    if extra_query:
        url += f"&{extra_query}"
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


def fetch_pack_offers(attr_id: str, val_id: str, variant_fn) -> list:
    extra = variant_fn(attr_id, val_id)
    page_size = 50
    for size in (50, 24, 10):
        try:
            first = fetch_page(1, size, extra)
            page_size = size
            break
        except urllib.error.HTTPError as e:
            if e.code in (400, 422) and size > 10:
                continue
            raise

    results = list(first.get("results") or [])
    total_pages = min(int(first.get("totalPages") or 1), 20)
    for page in range(2, total_pages + 1):
        data = fetch_page(page, page_size, extra)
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

    # 1. Discover exact (attr_id, val_id) pairs for the 5 target V-Bucks packs
    base = fetch_page(1, 50)
    pack_meta = {}
    for item in base.get("results") or []:
        offer = item.get("offer") or {}
        vb, attr_id, val_id = get_vbucks_attr(offer)
        if vb in TARGET_PACKS and val_id:
            pack_meta[vb] = (attr_id, val_id, item)

    # 2. Pick the attribute filter variant that returns multiple sellers for a pack
    chosen_variant = None
    sample_vb = sorted(pack_meta.keys())[0]
    s_attr, s_val, _ = pack_meta[sample_vb]
    for fn in FILTER_VARIANTS:
        try:
            probe = fetch_page(1, 24, fn(s_attr, s_val))
            res = probe.get("results") or []
            matched = [x for x in res if get_vbucks_attr(x.get("offer") or {})[0] == sample_vb]
            if len(matched) > 1:
                chosen_variant = fn
                break
        except Exception:
            continue

    # 3. Reset CSV if it only holds the 1-line header or the 12-row single-seller test
    write_header = True
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.readlines() if ln.strip()]
        if len(lines) > 13:
            write_header = False

    mode = "w" if write_header else "a"
    new_state = {}
    rows_written = 0

    with open(CSV_FILE, mode, newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(HEADERS)

        for vb in sorted(pack_meta.keys()):
            attr_id, val_id, fallback_item = pack_meta[vb]
            raw_list = (
                fetch_pack_offers(attr_id, val_id, chosen_variant)
                if chosen_variant
                else [fallback_item]
            )

            offers = []
            for item in raw_list:
                offer = item.get("offer") or {}
                if offer.get("offerState") != "Active":
                    continue
                if get_vbucks_attr(offer)[0] != vb:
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
                offers.append(
                    {
                        "id": str(offer.get("id") or ""),
                        "seller": str(user.get("username") or "?"),
                        "price": price,
                        "deliv_min": parse_deliv_min(deliv_raw),
                    }
                )

            if not offers:
                continue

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

    print(f"Logged {rows_written} V-Bucks packs (filter={'yes' if chosen_variant else 'no'}) at {ts_str} EET")


if __name__ == "__main__":
    main()
