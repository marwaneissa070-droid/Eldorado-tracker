import csv
import gzip
import http.client
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta

HOST = "www.eldorado.gg"
BASE_PATH = "/api/predefinedOffers/augmentedGame"
MASTER_CSV = "market_week.csv"
STATE_FILE = "seller_state.json"
DAILY_DIR = os.path.join("data", "daily")
WEEKLY_DIR = os.path.join("data", "weekly")
HEATMAP_CSV = os.path.join("data", "hourly_heatmap.csv")
SUMMARY_MD = os.path.join("data", "AI_PROFIT_SUMMARY.md")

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


def profit_egp(price_usd: float, vb: int, method: dict) -> float:
    cost = PACK_COSTS_EGP.get(vb)
    if cost is None or price_usd <= 0:
        return 0.0
    net_usd = price_usd * (1.0 - SELLER_FEE)
    total_fee = WITHDRAW_BALANCE * method["wf"] + method["ff"]
    drag_rate = min(1.0, total_fee / WITHDRAW_BALANCE)
    final_egp = net_usd * (1.0 - drag_rate) * method["fx"]
    return round(final_egp - cost, 2)


def append_rows(filepath: str, rows: list):
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    expected_header = ",".join(HEADERS)
    write_header = True
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            first_line = f.readline().strip()
        if first_line == expected_header:
            write_header = False

    mode = "w" if write_header else "a"
    with open(filepath, mode, newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(HEADERS)
        writer.writerows(rows)


def rebuild_analytics():
    if not os.path.exists(MASTER_CSV):
        return

    with open(MASTER_CSV, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        all_rows = list(reader)

    if not all_rows:
        return

    # Group by (Timestamp_EET, Pack) to compute per-snapshot Page-1 metrics
    snapshots = defaultdict(list)
    timestamps = set()
    dates_seen = set()

    for r in all_rows:
        ts = r.get("Timestamp_EET", "")
        pack = int(r.get("Pack") or 0)
        if not ts or pack not in PACK_COSTS_EGP:
            continue
        timestamps.add(ts)
        dates_seen.add(ts[:10])
        snapshots[(ts, pack)].append(r)

    # Aggregate by (DayOfWeek, Hour_EET, Pack)
    buckets = defaultdict(list)
    for (ts, pack), s_rows in snapshots.items():
        s_rows.sort(key=lambda x: int(x.get("Page1_Slot") or 99))
        day_name = s_rows[0]["DayOfWeek"]
        hour_eet = int(s_rows[0]["Hour_EET"])

        prices = [float(x["Price_USD"]) for x in s_rows if x.get("Price_USD")]
        pay_profits = [float(x["Payoneer_Profit_EGP"]) for x in s_rows if x.get("Payoneer_Profit_EGP") != ""]
        usdc_profits = [float(x["USDC_Profit_EGP"]) for x in s_rows if x.get("USDC_Profit_EGP") != ""]
        turnovers = sum(int(x.get("Slot_Changed") or 0) for x in s_rows)
        competitors = int(s_rows[0].get("Total_Competitors") or len(s_rows))

        if not prices:
            continue

        # Page-1 Cutoff (Slot 7 or last slot on Page 1) = target price to hold Page 1
        cutoff_row = s_rows[-1]
        cutoff_price = float(cutoff_row["Price_USD"])
        cutoff_pay = float(cutoff_row["Payoneer_Profit_EGP"])
        cutoff_usdc = float(cutoff_row["USDC_Profit_EGP"])
        cheapest_price = min(prices)
        featured_price = float(s_rows[0]["Price_USD"])

        buckets[(day_name, hour_eet, pack)].append(
            {
                "featured": featured_price,
                "cheapest": cheapest_price,
                "cutoff": cutoff_price,
                "pay_profit": cutoff_pay,
                "usdc_profit": cutoff_usdc,
                "max_slot_pay": max(pay_profits) if pay_profits else cutoff_pay,
                "turnover": turnovers,
                "competitors": competitors,
            }
        )

    day_order = {
        "Monday": 0,
        "Tuesday": 1,
        "Wednesday": 2,
        "Thursday": 3,
        "Friday": 4,
        "Saturday": 5,
        "Sunday": 6,
    }

    os.makedirs("data", exist_ok=True)
    heatmap_rows = []
    for (day_name, hour_eet, pack), items in sorted(
        buckets.items(), key=lambda k: (k[0][2], day_order.get(k[0][0], 9), k[0][1])
    ):
        n = len(items)
        avg_cut = round(sum(i["cutoff"] for i in items) / n, 4)
        max_cut = round(max(i["cutoff"] for i in items), 4)
        avg_cheap = round(sum(i["cheapest"] for i in items) / n, 4)
        avg_pay = round(sum(i["pay_profit"] for i in items) / n, 2)
        max_pay = round(max(i["pay_profit"] for i in items), 2)
        avg_usdc = round(sum(i["usdc_profit"] for i in items) / n, 2)
        avg_turn = round(sum(i["turnover"] for i in items) / n, 2)
        avg_comp = round(sum(i["competitors"] for i in items) / n, 1)

        heatmap_rows.append(
            {
                "DayOfWeek": day_name,
                "Hour_EET": hour_eet,
                "Pack": pack,
                "Snapshots": n,
                "Avg_Cheapest_USD": avg_cheap,
                "Avg_Page1_Cutoff_USD": avg_cut,
                "Max_Page1_Cutoff_USD": max_cut,
                "Avg_Payoneer_Profit_EGP": avg_pay,
                "Max_Payoneer_Profit_EGP": max_pay,
                "Avg_USDC_Profit_EGP": avg_usdc,
                "Avg_Page1_Turnover": avg_turn,
                "Avg_Competitors": avg_comp,
            }
        )

    hm_headers = [
        "DayOfWeek",
        "Hour_EET",
        "Pack",
        "Snapshots",
        "Avg_Cheapest_USD",
        "Avg_Page1_Cutoff_USD",
        "Max_Page1_Cutoff_USD",
        "Avg_Payoneer_Profit_EGP",
        "Max_Payoneer_Profit_EGP",
        "Avg_USDC_Profit_EGP",
        "Avg_Page1_Turnover",
        "Avg_Competitors",
    ]
    with open(HEATMAP_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=hm_headers)
        writer.writeheader()
        writer.writerows(heatmap_rows)

    # Build AI-Ready Markdown Report
    sorted_ts = sorted(timestamps)
    lines = [
        "# Eldorado V-Bucks Market Intelligence Summary (EET)",
        "",
        f"- **Coverage:** `{sorted_ts[0]}` to `{sorted_ts[-1]}` EET",
        f"- **Total Snapshots Logged:** `{len(sorted_ts)}` ({len(all_rows):,} seller-slot rows across `{len(dates_seen)}` calendar days)",
        f"- **Profit Basis:** Page-1 Cutoff Price (Slot 7) after 5% seller fee, withdrawal drag ($250 batch), and EGP pack costs (`800=150`, `2400=370`, `4500=590`, `9000=1180`, `12500=1650` EGP)",
        "",
        "## Top 10 Highest-Profit Windows Per Pack (Day × Hour EET)",
        "",
    ]

    for pack in TARGET_PACKS:
        p_rows = [r for r in heatmap_rows if r["Pack"] == pack]
        p_rows.sort(key=lambda x: x["Avg_Payoneer_Profit_EGP"], reverse=True)
        lines.append(f"### {pack} V-Bucks")
        if not p_rows:
            lines.append("No data yet.\n")
            continue
        lines.append("| Rank | Day (EET) | Hour (EET) | Avg Page-1 Cutoff | Avg Payoneer Profit | Max Payoneer Profit | Avg USDC Profit | Avg Turnover | Samples |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        for idx, r in enumerate(p_rows[:10], start=1):
            hr_label = f"{r['Hour_EET']:02d}:00–{r['Hour_EET']:02d}:59"
            lines.append(
                f"| {idx} | {r['DayOfWeek']} | {hr_label} | ${r['Avg_Page1_Cutoff_USD']:.2f} | "
                f"**{r['Avg_Payoneer_Profit_EGP']:.2f} EGP** | {r['Max_Payoneer_Profit_EGP']:.2f} EGP | "
                f"{r['Avg_USDC_Profit_EGP']:.2f} EGP | {r['Avg_Page1_Turnover']:.2f} | {r['Snapshots']} |"
            )
        lines.append("")

    with open(SUMMARY_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def main():
    eet = timezone(timedelta(hours=2))
    now = datetime.now(eet)
    ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
    date_str = now.strftime("%Y-%m-%d")
    iso_year, iso_week, _ = now.isocalendar()
    week_str = f"{iso_year}-W{iso_week:02d}"
    day_name = now.strftime("%A")

    prev_state = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                prev_state = json.load(f)
        except Exception:
            prev_state = {}

    new_state = dict(prev_state)
    new_rows = []
    client = EldoradoClient()

    try:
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
                new_rows.append(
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

            new_state[str(vb)] = cur_slot_ids
    finally:
        client.close()

    if not new_rows:
        raise RuntimeError("No packs could be fetched in this run.")

    # 1. Append to Master CSV, Exact Daily CSV, and Exact Weekly CSV
    append_rows(MASTER_CSV, new_rows)
    append_rows(os.path.join(DAILY_DIR, f"{date_str}.csv"), new_rows)
    append_rows(os.path.join(WEEKLY_DIR, f"{week_str}.csv"), new_rows)

    # 2. Update State & Rebuild AI-Ready Summary + Hourly Heatmap
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(new_state, f, indent=2)

    rebuild_analytics()
    print(f"Logged {len(new_rows)} rows -> master + {date_str}.csv + {week_str}.csv + AI summary at {ts_str} EET")


if __name__ == "__main__":
    main()
