import csv, datetime, os, urllib.request, json

# Eldorado public predefined offers endpoint for Fortnite Top-Ups
# Replace gameId/category if needed with the exact URL from your app.html network call
API_URL = os.environ.get(
    "ELD_MARKET_URL",
    "https://www.eldorado.gg/api/flexibleOffers?gameId=16&category=CustomItem&te_v0=Top-Up&pageSize=24&sortBy=ranking"
)
CSV_FILE = "market_week.csv"
STATE_FILE = "seller_state.json"

# EET (UTC+2)
eet = datetime.timezone(datetime.timedelta(hours=2))
now = datetime.datetime.now(eet)

req = urllib.request.Request(API_URL, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
with urllib.request.urlopen(req, timeout=30) as resp:
    data = json.loads(resp.read().decode("utf-8"))

prev_orders = {}
if os.path.exists(STATE_FILE):
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        prev_orders = json.load(f)

results = data.get("results", [])
# Group offers by pack title/attribute
packs = {}
for item in results:
    offer = item.get("offer", item)
    user = item.get("user", {})
    title = offer.get("offerTitle") or "Unknown"
    price = float(offer.get("pricePerUnit", {}).get("amount", 0))
    delivery = offer.get("guaranteedDeliveryTime", "")
    seller = user.get("username", "unknown")
    orders = int(item.get("userOrderInfo", {}).get("completedOrders", 0))
    packs.setdefault(title, []).append({
        "price": price, "seller": seller, "orders": orders, "delivery": delivery
    })

new_orders = dict(prev_orders)
rows = []
for pack, offers in packs.items():
    if not offers:
        continue
    top1 = offers[0]
    floor_price = min(o["price"] for o in offers)
    top3 = offers[:3]
    top3_avg = round(sum(o["price"] for o in top3) / len(top3), 5)

    # Demand proxy: how many new orders top-3 sellers completed since last 5-min run
    order_delta = 0
    for o in top3:
        s = o["seller"]
        if s in prev_orders and o["orders"] >= prev_orders[s]:
            order_delta += (o["orders"] - prev_orders[s])
        new_orders[s] = o["orders"]

    rows.append([
        now.strftime("%Y-%m-%d %H:%M:%S"),
        now.strftime("%a"),
        now.hour,
        now.minute,
        pack,
        top1["price"],
        top1["seller"],
        top1["delivery"],
        floor_price,
        top3_avg,
        len(offers),
        order_delta
    ])

file_exists = os.path.exists(CSV_FILE)
with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    if not file_exists:
        w.writerow([
            "Timestamp_EET", "DayOfWeek", "Hour_EET", "Minute",
            "Pack", "Top1_Price", "Top1_Seller", "Top1_Delivery",
            "Page1_Floor", "Top3_Avg_Price", "Competitors_Count", "Top3_Order_Delta"
        ])
    w.writerows(rows)

with open(STATE_FILE, "w", encoding="utf-8") as f:
    json.dump(new_orders, f)