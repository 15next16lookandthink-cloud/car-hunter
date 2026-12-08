"""
Car Hunter - finds cheap used cars in Auckland on Trade Me, checks them on CarJam,
scores them, and notifies you (day) or queues them for an 8am digest (night).

Run once:          python car_hunter.py
Demo (no keys):    python car_hunter.py --demo
Test notification: python car_hunter.py --test-notify
Show queue:        python car_hunter.py --queue

Only uses the Python standard library - nothing to install.
"""
import json, os, re, sys, time, sqlite3, html, subprocess, urllib.request, urllib.parse
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
os.makedirs(DATA, exist_ok=True)
LOG_FILE = os.path.join(DATA, "hunter.log")


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        print(line)
    except Exception:  # no console (pythonw) or console can't show emoji
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config():
    path = os.path.join(HERE, "config.json")
    if not os.path.exists(path):
        path = os.path.join(HERE, "config.example.json")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    # In the cloud (GitHub Actions) the secret keys come from environment variables instead
    for env, key in [("TRADEME_CONSUMER_KEY", "trademe_consumer_key"), ("TRADEME_CONSUMER_SECRET", "trademe_consumer_secret"),
                     ("CARJAM_API_KEY", "carjam_api_key"), ("NTFY_TOPIC", "ntfy_topic")]:
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    return cfg


def http_get(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "car-hunter/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


# ----------------------------------------------------------------------------- dates / numbers
def parse_date(v):
    """Trade Me '/Date(1700000000000)/', unix seconds, or ISO -> datetime or None."""
    if v in (None, "", 0, "0"):
        return None
    if isinstance(v, str):
        m = re.search(r"/Date\((-?\d+)", v)
        if m:
            return datetime.fromtimestamp(int(m.group(1)) / 1000)
        if v.strip().lstrip("-").isdigit():
            v = int(v)
        else:
            try:
                return datetime.fromisoformat(v.replace("Z", "")[:19])
            except ValueError:
                return None
    if isinstance(v, (int, float)):
        if v > 1e11:
            v = v / 1000
        try:
            return datetime.fromtimestamp(v)
        except (OSError, ValueError, OverflowError):
            return None
    return None


def to_int(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    digits = re.sub(r"[^\d]", "", str(v))
    return int(digits) if digits else None


# ----------------------------------------------------------------------------- Trade Me
def trademe_auth_header(cfg):
    key, secret = cfg["trademe_consumer_key"], cfg["trademe_consumer_secret"]
    token, token_secret = cfg.get("trademe_oauth_token", ""), cfg.get("trademe_oauth_token_secret", "")
    parts = [f'oauth_consumer_key="{key}"', 'oauth_signature_method="PLAINTEXT"',
             f'oauth_signature="{secret}&{token_secret}"']
    if token:
        parts.append(f'oauth_token="{token}"')
    return {"Authorization": "OAuth " + ", ".join(parts)}


def listing_price(item):
    """Best guess of the real asking price."""
    if item.get("BuyNowPrice"):
        return int(item["BuyNowPrice"])
    p = to_int(item.get("PriceDisplay"))
    if p:
        return p
    return to_int(item.get("StartPrice"))


def search_trademe(cfg):
    params = {
        "price_max": cfg["max_price"],
        "price_min": cfg.get("min_price", 0),
        "user_region": cfg.get("trademe_region_id", 2),
        "sort_order": "MotorsLatestListings",
        "rows": 100,
        "page": 1,
        "photo_size": "Medium",
    }
    if cfg.get("min_year"):
        params["year_min"] = cfg["min_year"]
    if cfg.get("max_km"):
        params["odometer_max"] = cfg["max_km"]
    if cfg.get("make"):
        params["make"] = cfg["make"]
    if cfg.get("model"):
        params["model"] = cfg["model"]
    url = "https://api.trademe.co.nz/v1/Search/Motors/Used.json?" + urllib.parse.urlencode(params)
    data = json.loads(http_get(url, trademe_auth_header(cfg)))
    cars = []
    for it in data.get("List", []):
        region = (it.get("Region") or "") + " " + str((it.get("PickupLocality") or {}).get("Region", ""))
        if cfg.get("region_name") and cfg["region_name"].lower() not in region.lower():
            continue
        price = listing_price(it)
        if price is None or price > cfg["max_price"]:
            continue
        car = normalise_trademe(it, price)
        if wanted(cfg, car):
            cars.append(car)
    return cars


def wanted(cfg, car):
    """Only keep the make/model you asked for (double-checks Trade Me's own filter)."""
    text = f"{car.get('make','')} {car.get('model','')} {car.get('title','')}".lower()
    if cfg.get("make") and cfg["make"].lower() not in text:
        return False
    if cfg.get("model") and cfg["model"].lower() not in text:
        return False
    return True


def normalise_trademe(it, price):
    lid = it["ListingId"]
    return {
        "id": f"tm-{lid}",
        "listing_id": lid,
        "source": "Trade Me",
        "title": it.get("Title", ""),
        "url": f"https://www.trademe.co.nz/Browse/Listing.aspx?id={lid}",
        "price": price,
        "price_text": it.get("PriceDisplay", ""),
        "is_auction": not it.get("IsClassified", False) and not it.get("IsBuyNowOnly", False),
        "make": it.get("Make", ""),
        "model": it.get("Model", ""),
        "year": to_int(it.get("Year")),
        "km": to_int(it.get("Odometer")),
        "plate": (it.get("NumberPlate") or "").replace(" ", "").upper(),
        "wof_expires": parse_date(it.get("WofExpires")),
        "rego_expires": parse_date(it.get("RegistrationExpires")),
        "suburb": it.get("Suburb", ""),
        "is_dealer": bool(it.get("IsDealer")),
        "seller": it.get("DealerName", "") or "Private seller",
        "photo": it.get("PictureHref", ""),
        "transmission": it.get("Transmission", ""),
        "fuel": it.get("Fuel", ""),
        "engine_cc": to_int(it.get("EngineSize")),
        "owners": to_int(it.get("Owners")),
        "import_history": it.get("ImportHistory", ""),
        "listed": parse_date(it.get("StartDate")),
        "description": "",
        "seller_feedback": None,
        "seller_joined": None,
    }


def enrich_trademe_details(cfg, car):
    """Get the description and seller info for one listing (does not count as a view)."""
    url = (f"https://api.trademe.co.nz/v1/listings/{car['listing_id']}.json"
           "?increment_view_count=false&return_member_profile=true")
    try:
        d = json.loads(http_get(url, trademe_auth_header(cfg)))
    except Exception as e:
        log(f"  detail fetch failed for {car['id']}: {e}")
        return
    car["description"] = d.get("Body", "") or ""
    member = d.get("Member") or {}
    car["seller_feedback"] = member.get("FeedbackCount")
    car["seller_joined"] = parse_date(member.get("DateJoined"))
    for a in d.get("Attributes", []) or []:
        name = (a.get("Name", "") + " " + a.get("DisplayName", "")).lower()
        val = a.get("Value") or a.get("DisplayValue")
        if not car["plate"] and ("plate" in name or "registration_number" in name):
            car["plate"] = str(val).replace(" ", "").upper()
        if not car["wof_expires"] and "wof" in name:
            car["wof_expires"] = parse_date(val)
        if not car["rego_expires"] and ("registration" in name and "expir" in name):
            car["rego_expires"] = parse_date(val)
    if not car["plate"]:
        # sellers often write the plate in the description
        m = re.search(r"\b(?:plate|rego|reg)\s*(?:no\.?|number|#)?\s*[:\-]?\s*([A-Z]{1,3}\d{1,4}|\d{1,3}[A-Z]{1,3})\b",
                      car["description"], re.I)
        if m:
            car["plate"] = m.group(1).upper()


# ----------------------------------------------------------------------------- CarJam
def find_key(obj, key):
    """Find the first value for `key` anywhere in a nested JSON structure."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r is not None:
                return r
    return None


def carjam_lookup(cfg, plate):
    params = {"key": cfg["carjam_api_key"], "plate": plate, "basic": 1, "f": "json", "fws": 1, "warnings": 1}
    url = "https://www.carjam.co.nz/api/car/?" + urllib.parse.urlencode(params)
    raw = None
    for attempt in range(4):  # CarJam returns null while it fetches fresh data
        body = http_get(url).strip()
        if body and body != "null":
            raw = json.loads(body)
            break
        time.sleep(2 + attempt * 2)
    if raw is None:
        return {"error": "CarJam still fetching - try again later"}
    if find_key(raw, "code") == -1 or find_key(raw, "error"):
        return {"error": str(find_key(raw, "message") or raw)}
    if find_key(raw, "not_found") in (True, 1, "1", "Y"):
        return {"error": "Plate not found on CarJam"}

    keys = ["make", "model", "submodel", "year_of_manufacture", "main_colour", "body_style", "cc_rating",
            "fuel_type", "transmission", "country_of_origin", "previous_country_of_registration",
            "date_of_first_registration_in_nz", "reported_stolen", "imported_damaged", "registration_status",
            "licence_expiry_date", "subject_to_wof", "result_of_latest_wof_inspection",
            "date_of_latest_wof_inspection", "expiry_date_of_last_successful_wof", "latest_odometer_reading",
            "date_of_odometer_reading", "reliable_odometer", "inconsistent_odometer", "number_of_owners",
            "subject_to_ruc", "warning_severity", "warning_message", "warning_details", "vin", "flood"]
    info = {k: find_key(raw, k) for k in keys}
    hist = find_key(raw, "odometer_history") or []
    if isinstance(hist, dict):
        hist = hist.get("odometer_reading_item") or list(hist.values())
    readings = []
    for h in hist if isinstance(hist, list) else []:
        if isinstance(h, dict):
            km, dt = to_int(h.get("odometer_reading")), parse_date(h.get("odometer_date"))
            if km and dt:
                readings.append((dt, km))
    readings.sort()
    info["odometer_history"] = [(d.strftime("%Y-%m-%d"), k) for d, k in readings]
    return info


def yes(v):
    return str(v).strip().upper() in ("Y", "YES", "1", "TRUE")


# ----------------------------------------------------------------------------- scoring
RELIABLE = {"toyota": 12, "honda": 12, "mazda": 10, "suzuki": 10, "lexus": 10, "subaru": 4,
            "mitsubishi": 4, "nissan": 3, "kia": 3, "hyundai": 3, "daihatsu": 5}
RISKY = {"bmw": -12, "audi": -12, "volkswagen": -10, "mercedes-benz": -12, "mercedes": -12, "land rover": -18,
         "range rover": -18, "peugeot": -12, "citroen": -12, "alfa romeo": -15, "mini": -10, "jaguar": -15,
         "renault": -10, "fiat": -10, "volvo": -6, "chrysler": -10, "jeep": -10, "holden": -4, "ford": -3,
         "skoda": -6, "ssangyong": -8}
RED_FLAGS = {
    r"\bno wof\b|wof expired|without wof": ("No WOF", -15),
    r"needs work|mechanic'?s? special|handyman": ("Needs work", -15),
    r"\bas is\b|as-is|sold as is|no warranty": ("Sold 'as is'", -6),
    r"spares|for parts|parts only|wreck": ("Parts / spares car", -40),
    r"engine light|check engine|warning light|cel on": ("Warning light on", -15),
    r"overheat|head gasket|blown gasket": ("Overheating / head gasket", -30),
    r"gearbox (issue|problem)|transmission (slip|issue|problem)|slipping|won'?t change gear": ("Gearbox problem", -30),
    r"not running|non[- ]runner|doesn'?t start|won'?t start|dead battery": ("Not running", -35),
    r"\brust\b|rusty|corrosion": ("Rust mentioned", -12),
    r"written off|write[- ]off|insurance write|statutory": ("Write-off history", -30),
    r"\bproject\b|repairable|restoration": ("Project car", -20),
    r"smok(e|ing) (from|out)|blue smoke|white smoke|burns oil|leak": ("Smoke / leaks", -18),
    r"knock|tapping noise|rattle": ("Engine noises", -12),
    r"no rego|unregistered|rego expired|deregistered": ("No registration", -10),
    r"cash only|deposit (to|first)|shipping|overseas|transfer first|western union": ("Payment red flag (scam risk)", -25),
}
RED_FLAGS_SCAM = r"cash only|deposit (to|first)|transfer first|western union|pay (before|upfront)|courier|currently (overseas|away)|moving overseas"
GREEN_FLAGS = {
    r"full service history|fsh|service book|log ?book": ("Service history", 8),
    r"cambelt (done|replaced|changed)|timing (belt|chain) (done|replaced)|timing chain": ("Cambelt/chain sorted", 6),
    r"new tyres|new tires|good tyres": ("Good tyres", 3),
    r"one owner|1 owner|single owner": ("One owner", 4),
    r"new wof|fresh wof|wof till|long wof|wof until": ("Long WOF", 4),
    r"recent(ly)? service|just serviced|new oil": ("Recently serviced", 4),
    r"pre[- ]purchase inspection welcome|ppi welcome|inspection welcome|aa inspection": ("Inspection welcome", 5),
    r"no issues|mechanically sound|runs (great|perfect|well)|drives (great|well|perfect)": ("Seller says sound", 2),
}


def score_car(car, cj, cfg):
    """Returns (score 0-100, verdict, reasons list). reasons = [(+/-points, text)]."""
    now = datetime.now()
    reasons = []
    s = 50

    def add(pts, why):
        nonlocal s
        s += pts
        reasons.append((pts, why))

    make = (car.get("make") or "").lower()
    for k, v in {**RELIABLE, **RISKY}.items():
        if k in make:
            add(v, f"{car['make']} " + ("is known for reliability / cheap parts" if v > 0 else
                                        "is costly to fix when old and cheap"))
            break

    year, km = car.get("year"), car.get("km")
    if year:
        age = now.year - year
        if age <= 12:
            add(8, f"Fairly new for the price ({year})")
        elif age >= 20:
            add(-8, f"Old car ({year}, {age} years)")
    if km:
        if km < 120000:
            add(10, f"Low km ({km:,})")
        elif km < 180000:
            add(3, f"OK km ({km:,})")
        elif km < 250000:
            add(-6, f"High km ({km:,})")
        else:
            add(-15, f"Very high km ({km:,})")
        if year and now.year - year > 3:
            per_year = km / max(now.year - year, 1)
            if per_year < 4000:
                add(-5, f"Suspiciously low km for its age ({per_year:,.0f}/yr) - check odometer")

    if year and km and car.get("price"):
        # cheap + newish + low km = good value
        if year >= now.year - 15 and km < 160000 and car["price"] <= cfg["max_price"]:
            add(6, "Good value: newish, lowish km, under budget")
        if year >= now.year - 16 and km < 150000 and car["price"] < 3500:
            add(-20, "Too good to be true? Price is very low for this car - possible scam")

    wof = car.get("wof_expires")
    if wof:
        days = (wof - now).days
        if days < 0:
            add(-12, "WOF expired")
        elif days < 60:
            add(-4, f"WOF expires soon ({wof:%d %b %Y})")
        elif days > 150:
            add(5, f"Long WOF ({wof:%d %b %Y})")
    rego = car.get("rego_expires")
    if rego and rego < now:
        add(-5, "Rego expired")

    text = f"{car.get('title','')} {car.get('description','')}".lower()
    for pat, (why, pts) in {**RED_FLAGS, **GREEN_FLAGS}.items():
        if re.search(pat, text):
            add(pts, ("Listing says: " if pts > 0 else "Red flag in listing: ") + why)

    if car.get("is_dealer"):
        add(4, "Dealer sale - you get Consumer Guarantees Act protection")
    else:
        fb, joined = car.get("seller_feedback"), car.get("seller_joined")
        if fb is not None and fb < 3 and joined and (now - joined).days < 60:
            add(-15, "Brand-new seller account with no feedback - be careful (scam risk)")
        elif fb is not None and fb >= 20:
            add(3, f"Seller has {fb} feedback")

    if car.get("is_auction"):
        reasons.append((0, "Auction - final price may end up higher"))

    # ------------- CarJam checks
    hard_fail = None
    cap = None  # serious problems cap the score no matter how good the rest looks
    if re.search(RED_FLAGS_SCAM, text):
        cap = (25, "LIKELY SCAM - never pay a deposit before seeing the car")
    if cj and not cj.get("error"):
        if yes(cj.get("reported_stolen")):
            hard_fail = "REPORTED STOLEN on CarJam - DO NOT BUY"
        if yes(cj.get("imported_damaged")):
            add(-20, "CarJam: imported as damaged")
        if yes(cj.get("inconsistent_odometer")) or str(cj.get("reliable_odometer")).upper() == "N":
            add(-30, "CarJam: odometer flagged as inconsistent/unreliable")
        hist = cj.get("odometer_history") or []
        for (d1, k1), (d2, k2) in zip(hist, hist[1:]):
            if k2 < k1 - 1000:
                cap = cap or (25, "ODOMETER WIND-BACK RISK - avoid")
                add(-30, f"CarJam: odometer went BACKWARDS ({k1:,} on {d1} -> {k2:,} on {d2}) - possible wind-back")
                break
        latest = to_int(cj.get("latest_odometer_reading"))
        if latest and km and km < latest - 2000:
            cap = cap or (25, "ODOMETER WIND-BACK RISK - avoid")
            add(-25, f"Listing km ({km:,}) is LOWER than CarJam's last reading ({latest:,})")
        if str(cj.get("result_of_latest_wof_inspection")).upper().startswith("F"):
            add(-10, "CarJam: last WOF inspection was a FAIL")
        if cj.get("flood"):
            add(-35, "CarJam: fire/water/write-off record")
        if cj.get("warning_message"):
            add(-5, f"CarJam warning: {cj['warning_message']}")
        cj_wof = parse_date(cj.get("expiry_date_of_last_successful_wof"))
        if cj_wof and not wof:
            car["wof_expires"] = cj_wof
            if cj_wof < now:
                add(-12, "CarJam: WOF expired")
            elif (cj_wof - now).days > 150:
                add(5, f"CarJam: long WOF ({cj_wof:%d %b %Y})")
        owners = to_int(cj.get("number_of_owners"))
        if owners and owners >= 8:
            add(-5, f"Lots of owners ({owners})")
        reasons.append((0, "CarJam basic checks done (money owing NOT checked - do a PPSR check before paying)"))
    elif car.get("plate"):
        reasons.append((0, "CarJam not checked automatically - open the CarJam link"))
    else:
        add(-5, "No plate in listing - ask the seller for it and check CarJam")

    s = max(0, min(100, s))
    if cap and s > cap[0]:
        return cap[0], cap[1], reasons
    if hard_fail:
        return 0, "DO NOT BUY", [(-100, hard_fail)] + reasons
    if s >= 75:
        verdict = "STRONG BUY CANDIDATE - go see it ASAP"
    elif s >= 60:
        verdict = "WORTH GOING TO LOOK AT"
    elif s >= 45:
        verdict = "MAYBE - only with a pre-purchase inspection"
    else:
        verdict = "SKIP"
    return s, verdict, reasons


# ----------------------------------------------------------------------------- storage
def db():
    con = sqlite3.connect(os.path.join(DATA, "cars.db"))
    con.execute("""CREATE TABLE IF NOT EXISTS cars (id TEXT PRIMARY KEY, found_at TEXT, score INTEGER,
                   verdict TEXT, data TEXT, notified INTEGER DEFAULT 0)""")
    con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    return con


def meta_get(con, k, default=None):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def meta_set(con, k, v):
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(v)))


# ----------------------------------------------------------------------------- notifications
def is_daytime(cfg, now=None):
    now = now or datetime.now()
    h1, m1 = map(int, cfg.get("day_start", "08:00").split(":"))
    h2, m2 = map(int, cfg.get("day_end", "20:40").split(":"))
    t = now.hour * 60 + now.minute
    return h1 * 60 + m1 <= t < h2 * 60 + m2


def push(cfg, title, message, click=None, priority="default", tags="car"):
    sent = False
    topic = cfg.get("ntfy_topic", "")
    if topic and "PUT_" not in topic:
        try:
            import base64  # ntfy accepts RFC 2047 encoded headers, so emoji titles work
            headers = {"Title": "=?UTF-8?B?" + base64.b64encode(title.encode("utf-8")).decode() + "?=",
                       "Priority": priority, "Tags": tags}
            if click:
                headers["Click"] = click
            req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                                         headers=headers, method="POST")
            urllib.request.urlopen(req, timeout=20).read()
            sent = True
        except Exception as e:
            log(f"  phone notification failed: {e}")
    if cfg.get("desktop_popup", True):
        desktop_popup(title, message)
        sent = True
    return sent


def desktop_popup(title, message):
    """Windows toast notification using built-in PowerShell (no modules needed)."""
    if os.name != "nt":
        return
    t = html.escape(title[:120])
    m = html.escape(message[:300])
    ps = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast><visual><binding template="ToastGeneric"><text>{t.replace("'", "''")}</text><text>{m.replace("'", "''")}</text></binding></visual></toast>')
$app = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        log(f"  desktop popup failed: {e}")


def car_message(car, score, verdict):
    bits = [f"{score}/100 - {verdict}", f"${car['price']:,}"]
    if car.get("km"):
        bits.append(f"{car['km']:,} km")
    if car.get("year"):
        bits.append(str(car["year"]))
    if car.get("suburb"):
        bits.append(car["suburb"])
    msg = " | ".join(bits)
    top = sorted([r for r in car.get("reasons", []) if r[0]], key=lambda r: -abs(r[0]))[:4]
    if top:
        msg += "\n" + "\n".join(f"{'+' if p > 0 else ''}{p} {w}" for p, w in top)
    if car.get("plate"):
        msg += f"\nCarJam: https://www.carjam.co.nz/car/?plate={car['plate']}"
    return msg


def notify_car(cfg, car, score, verdict):
    pr = "high" if score >= 75 else "default"
    title = f"{'🔥 ' if score >= 75 else ''}{car['title']}"
    push(cfg, title, car_message(car, score, verdict), click=car["url"], priority=pr)


def send_morning_digest(cfg, con):
    rows = con.execute("SELECT data, score, verdict FROM cars WHERE notified=0 ORDER BY score DESC").fetchall()
    if not rows:
        return
    good = [(json.loads(d), s, v) for d, s, v in rows if s >= cfg.get("notify_min_score", 45)]
    lines = [f"{len(rows)} new cars overnight, {len(good)} worth a look:"]
    for car, s, v in good[:8]:
        lines.append(f"• {s}/100 {car['title']} - ${car['price']:,} - {car['url']}")
    if not good:
        lines.append("Nothing scored well enough. Full list is in report.html")
    push(cfg, "☀️ Good morning - overnight car finds", "\n".join(lines),
         click=good[0][0]["url"] if good else None, tags="sunny,car")
    for car, s, v in good[:5]:  # separate tappable notification for the top 5
        notify_car(cfg, car, s, v)
    con.execute("UPDATE cars SET notified=1 WHERE notified=0")
    log(f"Morning digest sent ({len(rows)} queued, {len(good)} good)")


# ----------------------------------------------------------------------------- report
def write_report(con):
    rows = con.execute("SELECT data, score, verdict, found_at FROM cars ORDER BY found_at DESC LIMIT 300").fetchall()
    rows = sorted(rows, key=lambda r: (-r[1], r[3]))
    cards = []
    for d, score, verdict, found in rows:
        c = json.loads(d)
        colour = "#1a7f37" if score >= 75 else "#2f81f7" if score >= 60 else "#bf8700" if score >= 45 else "#cf222e"
        reasons = "".join(f"<li class='{'pos' if p > 0 else 'neg' if p < 0 else 'neu'}'>"
                          f"{'+' if p > 0 else ''}{p if p else '•'} {html.escape(w)}</li>" for p, w in c.get("reasons", []))
        cj = c.get("carjam") or {}
        cj_rows = ""
        if cj and not cj.get("error"):
            show = [("Make/model", f"{cj.get('make','')} {cj.get('model','')} {cj.get('submodel') or ''}"),
                    ("Year", cj.get("year_of_manufacture")), ("Colour", cj.get("main_colour")),
                    ("Engine", f"{cj.get('cc_rating','')}cc {cj.get('fuel_type') or ''}"),
                    ("Origin", f"{cj.get('country_of_origin') or ''} / prev reg: {cj.get('previous_country_of_registration') or '-'}"),
                    ("First NZ rego", fmt_date(cj.get("date_of_first_registration_in_nz"))),
                    ("Stolen", cj.get("reported_stolen")), ("Imported damaged", cj.get("imported_damaged")),
                    ("Rego status", cj.get("registration_status")), ("Licence expiry", fmt_date(cj.get("licence_expiry_date"))),
                    ("Last WOF result", cj.get("result_of_latest_wof_inspection")),
                    ("WOF expiry", fmt_date(cj.get("expiry_date_of_last_successful_wof"))),
                    ("Latest odometer", cj.get("latest_odometer_reading")),
                    ("Odometer reliable", cj.get("reliable_odometer")), ("Owners", cj.get("number_of_owners")),
                    ("Odometer history", ", ".join(f"{d}: {k:,}" for d, k in cj.get("odometer_history", [])) or "-")]
            cj_rows = "<table>" + "".join(f"<tr><td>{html.escape(str(a))}</td><td>{html.escape(str(b if b not in (None, '') else '-'))}</td></tr>"
                                          for a, b in show) + "</table>"
        elif cj.get("error"):
            cj_rows = f"<p class='muted'>CarJam: {html.escape(cj['error'])}</p>"
        plate = c.get("plate") or ""
        cj_link = (f"<a href='https://www.carjam.co.nz/car/?plate={urllib.parse.quote(plate)}' target=_blank>CarJam {html.escape(plate)}</a>"
                   if plate else "<span class='muted'>no plate - ask seller</span>")
        img = f"<img src='{html.escape(c['photo'])}'>" if c.get("photo") else ""
        cards.append(f"""<div class='card'>{img}<div class='body'>
<div class='score' style='background:{colour}'>{score}</div>
<h3><a href='{html.escape(c['url'])}' target=_blank>{html.escape(c['title'])}</a></h3>
<p class='verdict' style='color:{colour}'>{html.escape(verdict)}</p>
<p><b>${c['price']:,}</b> {html.escape(c.get('price_text') or '')} · {f"{c['km']:,}" if c.get('km') else '?'} km · {c.get('year') or '?'} ·
{html.escape(c.get('suburb') or '')} · {html.escape(c.get('seller') or '')} · {cj_link}</p>
<p class='muted'>Found {found[:16]} · WOF {fmt_date(c.get('wof_expires'))} · Rego {fmt_date(c.get('rego_expires'))}</p>
<ul>{reasons}</ul>{cj_rows}</div></div>""")
    page = f"""<!DOCTYPE html><html><head><meta charset='utf-8'><meta name=viewport content='width=device-width'>
<title>Car Hunter - Auckland under budget</title><style>
body{{font-family:Segoe UI,Arial,sans-serif;background:#f6f8fa;margin:0;padding:20px;color:#1f2328}}
h1{{margin:0 0 4px}} .card{{background:#fff;border:1px solid #d0d7de;border-radius:10px;margin:14px 0;display:flex;gap:14px;overflow:hidden}}
.card img{{width:240px;object-fit:cover}} .body{{padding:12px 14px;flex:1;position:relative}}
.score{{position:absolute;right:14px;top:12px;color:#fff;font-weight:700;font-size:22px;border-radius:8px;padding:6px 12px}}
h3{{margin:0 70px 4px 0}} a{{color:#0969da}} .verdict{{font-weight:700;margin:2px 0}} .muted{{color:#656d76;font-size:13px}}
li.pos{{color:#1a7f37}} li.neg{{color:#cf222e}} li.neu{{color:#656d76}} ul{{margin:6px 0;padding-left:18px;font-size:14px}}
table{{font-size:13px;border-collapse:collapse;margin-top:6px}} td{{border-top:1px solid #eee;padding:2px 10px 2px 0}}
@media(max-width:700px){{.card{{flex-direction:column}}.card img{{width:100%;height:200px}}}}</style></head><body>
<h1>🚗 Car Hunter</h1><p class='muted'>Updated {datetime.now():%d %b %Y %H:%M} · {len(rows)} cars · best first.
Scores are a guide, not a guarantee: always test-drive, get a pre-purchase inspection, and do a money-owing (PPSR) check before paying.</p>
{''.join(cards) or '<p>No cars yet.</p>'}</body></html>"""
    with open(os.path.join(DATA, "report.html"), "w", encoding="ascii", errors="xmlcharrefreplace") as f:
        f.write(page)


def fmt_date(v):
    d = v if isinstance(v, datetime) else parse_date(v)
    return d.strftime("%d %b %Y") if d else "-"


# ----------------------------------------------------------------------------- main run
def process(cfg, con, cars, carjam_fn, detail_fn):
    today = datetime.now().strftime("%Y-%m-%d")
    used = int(meta_get(con, f"carjam_{today}", 0))
    day = is_daytime(cfg)
    first_run = con.execute("SELECT COUNT(*) FROM cars").fetchone()[0] == 0
    new = 0
    for car in cars:
        if con.execute("SELECT 1 FROM cars WHERE id=?", (car["id"],)).fetchone():
            continue
        new += 1
        log(f"NEW: {car['title']} ${car['price']:,}")
        detail_fn(car)
        cj = None
        if car.get("plate") and cfg.get("carjam_api_key") and used < cfg.get("carjam_max_lookups_per_day", 30):
            try:
                cj = carjam_fn(car["plate"])
                used += 1
                meta_set(con, f"carjam_{today}", used)
            except Exception as e:
                cj = {"error": f"CarJam lookup failed: {e}"}
        score, verdict, reasons = score_car(car, cj, cfg)
        car["reasons"], car["carjam"] = reasons, cj
        log(f"   -> {score}/100 {verdict}")
        good_enough = score >= cfg.get("notify_min_score", 45)
        notified = 0
        if first_run:
            notified = 1  # first ever run: don't flood your phone with every car already for sale
        elif good_enough and day:
            notify_car(cfg, car, score, verdict)
            notified = 1
        elif not good_enough:
            notified = 1  # low scores go in the report only, never notified
        con.execute("INSERT INTO cars VALUES (?,?,?,?,?,?)",
                    (car["id"], datetime.now().isoformat(timespec="seconds"), score, verdict,
                     json.dumps(car, default=lambda o: o.isoformat() if isinstance(o, datetime) else str(o)), notified))
        con.commit()
    if first_run and new:
        best = con.execute("SELECT data, score FROM cars WHERE score>=? ORDER BY score DESC LIMIT 3",
                           (cfg.get("notify_min_score", 45),)).fetchall()
        lines = [f"Found {new} cars already for sale. " + ("Best ones right now:" if best else "None look good yet.")]
        lines += [f"- {s}/100 {json.loads(d)['title']} ${json.loads(d)['price']:,} {json.loads(d)['url']}" for d, s in best]
        lines.append("From now on you'll only be told about NEW listings.")
        push(cfg, "Car Hunter started", "\n".join(lines), click=json.loads(best[0][0])["url"] if best else None, tags="car")
    return new


def run(cfg, demo=False):
    con = db()
    if is_daytime(cfg):
        send_morning_digest(cfg, con)  # sends anything queued overnight (first run after 8am)
        con.commit()
    if demo:
        from demo_data import DEMO_CARS, demo_carjam
        cars = [dict(c) for c in DEMO_CARS if wanted(cfg, c)]
        cfg = {**cfg, "carjam_api_key": "demo", "desktop_popup": False, "ntfy_topic": ""}  # no real alerts in demo
        new = process(cfg, con, cars, demo_carjam, lambda c: None)
    else:
        if "PUT_" in cfg.get("trademe_consumer_key", "PUT_"):
            log("No Trade Me API key in config.json yet - see README.md (or run with --demo)")
            return
        try:
            cars = search_trademe(cfg)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code == 403 and "not approved" in body:
                log("Trade Me hasn't approved the app yet - waiting (will notify you when it goes live)")
                meta_set(con, "waiting_approval", 1)
                con.commit()
                return
            raise
        if meta_get(con, "waiting_approval") == "1":
            meta_set(con, "waiting_approval", 0)
            push(cfg, "Car Hunter is LIVE", "Trade Me approved your app. Now searching for Toyota Vitz every 10 minutes.",
                 click="https://www.trademe.co.nz/a/motors/cars", tags="tada,car")
        log(f"Trade Me: {len(cars)} cars under ${cfg['max_price']:,} in {cfg.get('region_name')}")
        new = process(cfg, con, cars, lambda p: carjam_lookup(cfg, p), lambda c: enrich_trademe_details(cfg, c))
    write_report(con)
    con.commit()
    log(f"Done: {new} new cars. {'Daytime - notified.' if is_daytime(cfg) else 'Night - queued for 8am digest.'}")


def main():
    cfg = load_config()
    args = sys.argv[1:]
    if "--test-notify" in args:
        push(cfg, "Car Hunter test", "If you can see this, notifications work 🚗",
             click="https://www.trademe.co.nz/a/motors/cars")
        print("Test notification sent.")
        return
    if "--queue" in args:
        for d, s, v in db().execute("SELECT data, score, verdict FROM cars WHERE notified=0 ORDER BY score DESC"):
            print(s, v, json.loads(d)["title"])
        return
    if "--demo" in args:
        global DATA
        DATA = os.path.join(HERE, "data_demo")
        os.makedirs(DATA, exist_ok=True)
    try:
        run(cfg, demo="--demo" in args)
    except Exception as e:
        log(f"ERROR: {e}")
        raise


if __name__ == "__main__":
    main()
