#!/usr/bin/env python3
"""
Yad2 Sale Apartment Opportunity Finder
========================================
Scrapes Yad2 for-sale listings, then uses Claude AI to score
each listing on value-for-money, neighborhood, and opportunity.

Usage:
  python scraper.py --debug    # Test API connectivity
  python scraper.py --once     # Single scan + AI analysis
  python scraper.py            # Continuous (every N hours)
  python scraper.py --reset    # Clear DB
"""

import json, logging, os, random, re, sqlite3, sys, time, hashlib, base64
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import urlopen

try:
    from curl_cffi import requests as http
    HTTP_LIB = "curl_cffi"
except ImportError:
    try:
        import cloudscraper
        _cs = cloudscraper.create_scraper(browser={"browser":"chrome","platform":"windows","desktop":True})
        class _CS:
            @staticmethod
            def get(url, **kw):
                kw.pop("impersonate", None)
                return _cs.get(url, **kw)
        http = _CS()
        HTTP_LIB = "cloudscraper"
    except ImportError:
        import requests as http
        HTTP_LIB = "requests"

DIR = Path(__file__).parent
DB = DIR / "apartments.db"
OUT = DIR / "apartments.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(DIR / "scraper.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("yad2sale")

def load_cfg():
    with open(DIR / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)

YAD2_BASE = "https://www.yad2.co.il"
YAD2_SALE_PAGE = f"{YAD2_BASE}/realestate/forsale"
ITEM_URL = f"{YAD2_BASE}/item/{{}}"

UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
]

def hdrs():
    return {
        "User-Agent": random.choice(UAS),
        "Accept": "application/json, text/html, */*",
        "Accept-Language": "he-IL,he;q=0.9,en;q=0.7",
        "Referer": YAD2_SALE_PAGE,
    }

def fetch(url, as_json=True, retries=3):
    for attempt in range(retries):
        try:
            kw = {"headers": hdrs(), "timeout": 30}
            if HTTP_LIB == "curl_cffi":
                kw["impersonate"] = "chrome124"
            r = http.get(url, **kw)
            if hasattr(r, "status_code") and r.status_code != 200:
                log.warning(f"HTTP {r.status_code} from {url[:80]}")
                return None
            return r.json() if as_json else r.text
        except Exception as e:
            log.warning(f"Fetch {attempt+1}/{retries}: {e}")
            if attempt < retries - 1:
                time.sleep(2 + random.uniform(1, 3))
    return None


# ============================================================================
# BUILD ID
# ============================================================================

def get_build_id():
    html = fetch(YAD2_SALE_PAGE, as_json=False)
    if not html:
        log.error("Cannot fetch Yad2 sale page")
        return None
    for pattern in [r'/_next/data/([a-zA-Z0-9_-]+)/',
                    r'"buildId"\s*:\s*"([^"]+)"',
                    r'/_next/static/([a-zA-Z0-9_-]{10,})/']:
        m = re.search(pattern, html)
        if m:
            log.info(f"Build ID: {m.group(1)}")
            return m.group(1)
    log.error("Build ID not found")
    return None


# ============================================================================
# FEED
# ============================================================================

def build_feed_url(build_id, cfg, city, page=1):
    s = cfg["search"]
    params = {
        "minRooms": str(s["rooms_min"]),
        "maxRooms": str(s["rooms_max"]),
        "minPrice": str(s["price_min"]),
        "maxPrice": str(s["price_max"]),
        "multiCity": city["city_code"],
    }
    if s.get("min_sqm"):
        params["squareMeterMin"] = str(s["min_sqm"])
    if page > 1:
        params["page"] = str(page)
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    slug = city.get("slug", "israel")
    return f"{YAD2_BASE}/realestate/_next/data/{build_id}/forsale/{slug}.json?{qs}"


def extract_listings(data):
    items = []
    try:
        queries = data.get("pageProps", {}).get("dehydratedState", {}).get("queries", [])
        for q in queries:
            sd = q.get("state", {}).get("data", {})
            if not isinstance(sd, dict):
                continue
            for key in ("private", "agency", "platinum", "items", "feed_items"):
                lst = sd.get(key)
                if isinstance(lst, list):
                    for item in lst:
                        if isinstance(item, dict) and item.get("token"):
                            # Tag each item with which feed section it came from
                            item["_feed_section"] = key
                            items.append(item)
    except Exception as e:
        log.warning(f"Extract error: {e}")
    seen = set()
    return [i for i in items if not (i.get("token") in seen or seen.add(i.get("token")))]


def extract_pagination(data):
    try:
        for q in data.get("pageProps", {}).get("dehydratedState", {}).get("queries", []):
            p = q.get("state", {}).get("data", {}).get("pagination", {})
            if p:
                return p.get("currentPage", 1) < p.get("totalPages", 1)
    except:
        pass
    return False


# ============================================================================
# PARSING
# ============================================================================

def parse_listing(item, cfg):
    s = cfg["search"]
    addr = item.get("address", {})
    token = item.get("token", "")
    if not token:
        return None

    details = item.get("additionalDetails", {})
    rooms = details.get("roomsCount")
    if rooms and not (s["rooms_min"] <= rooms <= s["rooms_max"]):
        return None

    house = addr.get("house", {})
    floor = house.get("floor")
    if s.get("exclude_ground_floor") and floor is not None and floor == 0:
        return None

    price = item.get("price")
    if not price or price < s["price_min"] or price > s["price_max"]:
        return None

    street = addr.get("street", {}).get("text", "")
    neighborhood = addr.get("neighborhood", {}).get("text", "")
    city = addr.get("city", {}).get("text", "תל אביב יפו")
    house_num = house.get("number", "")
    address_str = ", ".join(filter(None, [f"{street} {house_num}".strip(), neighborhood, city]))

    area_match = match_area(address_str, neighborhood, street, cfg)

    size = details.get("squareMeter")
    meta = item.get("metaData", {})
    if not size:
        size = meta.get("squareMeterBuild")
    if s.get("min_sqm") and size and size < s["min_sqm"]:
        return None

    images = meta.get("images", [])
    cover = meta.get("coverImage", "")
    if cover and cover not in images:
        images.insert(0, cover)

    # Publish date from image URLs
    publish_date = None
    for img_url in images[:3]:
        m = re.search(r'/Pic/(\d{4})(\d{2})/(\d{2})/', img_url)
        if m:
            try:
                publish_date = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                break
            except ValueError:
                pass
    max_age = s.get("max_listing_age_days", 7)
    if publish_date and publish_date < datetime.now() - timedelta(days=max_age):
        return None

    tags = item.get("tags", [])
    tag_names = " ".join(t.get("name", "") for t in tags if isinstance(t, dict)).lower()
    parking = "חנייה" in tag_names or "חניה" in tag_names
    elevator = bool("מעלית" in tag_names or details.get("elevator") or details.get("hasElevator"))
    balcony = bool("מרפסת" in tag_names or details.get("balcony") or details.get("hasBalcony"))
    ac = "מיזוג" in tag_names or "מזגן" in tag_names
    mamad = 'ממ"ד' in tag_names or "ממד" in tag_names
    renovated = "משופצת" in tag_names or "שיפוץ" in tag_names

    prop_type = details.get("property", {}).get("text", "")
    coords = addr.get("coords", {})

    # --- Agent detection: multiple signals ---
    is_agent = False
    # 1. Feed section: "agency" or "platinum" = agent listing
    feed_section = item.get("_feed_section", "")
    if feed_section in ("agency", "platinum"):
        is_agent = True
    # 2. adType field
    ad_type = item.get("adType", "") or item.get("ad_type", "") or ""
    if ad_type.lower() in ("agency", "business", "broker", "agent", "commercial"):
        is_agent = True
    # 3. Dedicated agency/broker object or fields
    if item.get("agency") or item.get("broker") or item.get("agencyName"):
        is_agent = True
    # 4. Contact type
    contact = item.get("contact", {}) or {}
    if isinstance(contact, dict):
        ct = contact.get("type", "") or contact.get("contactType", "") or ""
        if ct.lower() in ("agency", "broker", "agent", "business"):
            is_agent = True
        # Agent name contains common patterns
        cname = contact.get("name", "") or contact.get("contactName", "") or ""
        if any(kw in cname for kw in ["תיווך", "נדל\"ן", "מתווך", "סוכנ", "נכסים", "אנגלו סכסון",
                                       "רימקס", "RE/MAX", "קולדוול", "century", "סנצ'ורי"]):
            is_agent = True
    # 5. Seller name in metaData
    seller_name = item.get("metaData", {}).get("sellerName", "") or ""
    if any(kw in seller_name for kw in ["תיווך", "נדל\"ן", "מתווך", "סוכנ", "נכסים"]):
        is_agent = True
    # 6. Tags containing agency keywords
    if any(kw in tag_names for kw in ["תיווך", "מתווך", "סוכן"]):
        is_agent = True

    price_per_sqm = round(price / size) if price and size and size > 0 else None

    return {
        "item_id": token,
        "title": f"{prop_type} {street} {house_num}".strip() or address_str,
        "address": address_str,
        "street": f"{street} {house_num}".strip(),
        "neighborhood": neighborhood,
        "city": city,
        "rooms": rooms,
        "floor": floor,
        "price": price,
        "price_before": item.get("priceBeforeTag"),
        "size_sqm": size,
        "price_per_sqm": price_per_sqm,
        "parking": parking,
        "elevator": elevator,
        "balcony": balcony,
        "ac": ac,
        "mamad": mamad,
        "renovated": renovated,
        "prop_type": prop_type,
        "images": images,
        "link": ITEM_URL.format(token),
        "is_agent": is_agent,
        "area_match": area_match,
        "tags": [t.get("name", "") for t in tags if isinstance(t, dict)],
        "lat": coords.get("lat"),
        "lon": coords.get("lon"),
        "publish_date": publish_date.strftime("%Y-%m-%d") if publish_date else "",
        "description": "",
        "location_intel": "",
        "comparable_sales": "",
        "_slug": "",
        "ai_score": None,
        "ai_summary": "",
        "ai_pros": [],
        "ai_cons": [],
        "_raw": item,
    }


def match_area(address, neighborhood, street, cfg):
    text = f"{address} {neighborhood} {street}".lower()
    # Collect keywords from all cities
    for city in cfg.get("cities", []):
        for kw in city.get("area_keywords", []):
            if kw.lower() in text:
                return kw
    return ""


# ============================================================================
# ENRICHMENT — fetch individual listing for description + amenities
# ============================================================================

def enrich_listing(apt, build_id, slug, delay=2):
    """Fetch listing detail for description, amenities, AND comparable sales.
    
    Strategy:
    1. JSON API for structured data (amenities via inProperty, description)
    2. HTML page for deals-history table (server-rendered, not in JSON API)
    """
    token = apt["item_id"]
    item_data = None
    html = None

    # --- Step 1: JSON API for structured amenity/description data ---
    url1 = f"{YAD2_BASE}/realestate/_next/data/{build_id}/item/{slug}/{token}.json"
    time.sleep(delay + random.uniform(0.5, 1.5))
    full_data = fetch(url1)
    if full_data:
        item_data = _extract_item_from_json(full_data)
        if item_data:
            log.info(f"    Enrich JSON: _next/data/{slug}")

    if not item_data:
        url2 = f"{YAD2_BASE}/realestate/_next/data/{build_id}/item/{token}.json"
        time.sleep(1 + random.uniform(0.5, 1))
        full_data = fetch(url2)
        if full_data:
            item_data = _extract_item_from_json(full_data)
            if item_data:
                log.info(f"    Enrich JSON: _next/data (no slug)")

    # --- Step 2: ALWAYS fetch HTML for deals-history table ---
    html_url = f"{YAD2_BASE}/realestate/item/{slug}/{token}"
    time.sleep(1.5 + random.uniform(0.5, 1))
    html = fetch(html_url, as_json=False)

    # If JSON API failed, try extracting from HTML's __NEXT_DATA__
    if not item_data and html:
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
        if m:
            try:
                nd = json.loads(m.group(1))
                full_data = nd.get("props", nd)
                item_data = _extract_item_from_json(full_data)
                if item_data:
                    log.info(f"    Enrich JSON: __NEXT_DATA__ from HTML")
            except:
                pass

    # --- Apply JSON-based enrichment (amenities, description, agent) ---
    if item_data:
        _apply_enrichment(apt, item_data, full_data)
    elif html:
        # Fallback: keyword scan of raw HTML
        m = re.search(r'<meta\s+name=["\']description["\']\s+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
        if m:
            apt["description"] = m.group(1).strip()
        html_lower = html.lower()
        if not apt.get("elevator") and "מעלית" in html_lower: apt["elevator"] = True
        if not apt.get("parking") and ("חנייה" in html_lower or "חניה" in html_lower): apt["parking"] = True
        if not apt.get("mamad") and ('ממ"ד' in html_lower or "ממד" in html_lower): apt["mamad"] = True
        if not apt.get("is_agent"):
            if any(kw in html_lower for kw in ["תיווך", "מתווך", "סוכן נדל", "משרד תיווך"]):
                apt["is_agent"] = True
        log.info(f"    Enriched from HTML keywords only")
    else:
        log.warning(f"    ⚠ No enrichment data for {token}")

    # --- Step 3: Extract comparable sales from HTML deals-history table ---
    if html and not apt.get("comparable_sales"):
        comps = _extract_comparable_sales_html(html)
        if comps:
            apt["comparable_sales"] = comps
            log.info(f"    📊 Extracted {comps.count(chr(10))} comparable sales from HTML")


def _extract_item_from_json(data):
    """Try to find the item data dict from various JSON structures."""
    if not isinstance(data, dict):
        return None

    # Direct pageProps.itemData
    props = data.get("pageProps", data)
    item = props.get("itemData")
    if item and isinstance(item, dict):
        return item

    # Inside dehydratedState queries
    for q in props.get("dehydratedState", {}).get("queries", []):
        sd = q.get("state", {}).get("data", {})
        if isinstance(sd, dict) and (sd.get("token") or sd.get("description")):
            return sd

    # Try top-level if it has a token
    if data.get("token") or data.get("description"):
        return data

    return None


def _apply_enrichment(apt, item_data, full_data=None):
    """Apply description + amenity data from enriched item data."""
    # Extract description from multiple possible locations
    desc = ""
    for key in ("description", "text", "info"):
        v = item_data.get(key)
        if isinstance(v, str) and len(v) > 10:
            desc = v
            break
    if not desc:
        meta = item_data.get("metaData", {})
        desc = meta.get("description", "") or meta.get("text", "")
    if not desc:
        desc = item_data.get("pageProps", {}).get("metaDescription", "")
    if desc:
        apt["description"] = desc.strip()

    # --- DEFINITIVE AMENITY SOURCE: inProperty (discovered via Chrome inspection) ---
    in_prop = item_data.get("inProperty", {})
    if isinstance(in_prop, dict):
        if in_prop.get("includeElevator"):    apt["elevator"] = True
        if in_prop.get("includeParking"):     apt["parking"] = True
        if in_prop.get("includeSecurityRoom"):apt["mamad"] = True
        if in_prop.get("includeBalcony"):     apt["balcony"] = True
        if in_prop.get("includeAirconditioner"): apt["ac"] = True

    # --- DEEP SEARCH: scan the ENTIRE JSON tree for amenity signals ---
    json_text = json.dumps(item_data, ensure_ascii=False).lower()

    if not apt.get("elevator") and "מעלית" in json_text:
        apt["elevator"] = True
    if not apt.get("parking") and ("חנייה" in json_text or "חניה" in json_text):
        apt["parking"] = True
    if not apt.get("mamad") and ('ממ"ד' in json_text or "ממד" in json_text):
        apt["mamad"] = True
    if not apt.get("balcony") and "מרפסת" in json_text:
        apt["balcony"] = True
    if not apt.get("ac") and ("מיזוג" in json_text or "מזגן" in json_text):
        apt["ac"] = True
    if not apt.get("renovated") and ("משופצ" in json_text or "שיפוץ" in json_text):
        apt["renovated"] = True

    _deep_bool_search(item_data, apt)

    if apt.get("description"):
        d = apt["description"].lower()
        if not apt.get("elevator") and "מעלית" in d: apt["elevator"] = True
        if not apt.get("parking") and ("חנייה" in d or "חניה" in d): apt["parking"] = True
        if not apt.get("mamad") and ('ממ"ד' in d or "ממד" in d): apt["mamad"] = True
        if not apt.get("balcony") and "מרפסת" in d: apt["balcony"] = True
        if not apt.get("ac") and ("מיזוג" in d or "מזגן" in d): apt["ac"] = True

    # Agent detection
    if not apt.get("is_agent"):
        if item_data.get("agency") or item_data.get("broker") or item_data.get("agencyName"):
            apt["is_agent"] = True
        ad_type = item_data.get("adType", "") or item_data.get("ad_type", "") or ""
        if ad_type.lower() in ("agency", "business", "broker", "agent", "commercial"):
            apt["is_agent"] = True
        contact = item_data.get("contact", {}) or item_data.get("contactInfo", {}) or {}
        if isinstance(contact, dict):
            ct = (contact.get("type", "") or contact.get("contactType", "") or "").lower()
            cname = contact.get("name", "") or contact.get("contactName", "") or ""
            if ct in ("agency", "broker", "agent", "business"):
                apt["is_agent"] = True
            if any(kw in cname for kw in ["תיווך", "נדל\"ן", "מתווך", "סוכנ", "נכסים",
                                           "אנגלו סכסון", "רימקס", "RE/MAX"]):
                apt["is_agent"] = True
        for field in ("sellerName", "agencyName", "contactName", "publisherName"):
            val = item_data.get(field, "") or item_data.get("metaData", {}).get(field, "")
            if val and any(kw in val for kw in ["תיווך", "נדל\"ן", "מתווך", "סוכנ", "נכסים"]):
                apt["is_agent"] = True
        for key in ("contact", "contactInfo", "seller", "publisher", "agency"):
            sub = item_data.get(key, {})
            if isinstance(sub, dict):
                sub_text = json.dumps(sub, ensure_ascii=False).lower()
                if any(kw in sub_text for kw in ["תיווך", "מתווך"]):
                    apt["is_agent"] = True
                    break

    log.info(f"    Enriched: elev={apt['elevator']} park={apt['parking']} "
             f"mamad={apt['mamad']} balc={apt['balcony']} agent={apt['is_agent']} "
             f"desc={len(apt.get('description',''))}ch")


def _deep_bool_search(data, apt, depth=0):
    """Recursively search JSON for boolean amenity fields at any nesting depth."""
    if depth > 5 or not isinstance(data, dict):
        return
    # Actual Yad2 fields discovered via Chrome: inProperty.includeElevator, etc.
    FIELD_MAP = {
        # Yad2 actual field names (from inProperty object)
        "includeElevator": "elevator", "includeParking": "parking",
        "includeSecurityRoom": "mamad", "includeBalcony": "balcony",
        "includeAirconditioner": "ac", "includeWarehouse": "warehouse",
        # Common alternative names
        "elevator": "elevator", "hasElevator": "elevator", "lift": "elevator",
        "parking": "parking", "hasParking": "parking",
        "safeRoom": "mamad", "hasSafeRoom": "mamad", "mamad": "mamad",
        "balcony": "balcony", "hasBalcony": "balcony",
        "airConditioner": "ac", "hasAirConditioner": "ac",
        "airConditioning": "ac",
    }
    for k, v in data.items():
        if k in FIELD_MAP and v:
            apt[FIELD_MAP[k]] = True
        elif isinstance(v, dict):
            _deep_bool_search(v, apt, depth + 1)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, dict):
                    _deep_bool_search(item, apt, depth + 1)


def _extract_comparable_sales_html(html):
    """
    Extract 'נכסים שנמכרו באזור' from the Yad2 listing HTML page.
    
    Chrome inspection revealed this data is SERVER-SIDE RENDERED in an HTML table
    with data-testid="deals-history". It is NOT in the __NEXT_DATA__ JSON.
    
    Table columns: כתובת | סוג נכס | ת. עסקה | חד׳ | מ״ר | קומה | נבנה | מחיר
    """
    if not html:
        return ""

    # Find the deals-history table
    # Match the section containing the table rows
    table_match = re.search(
        r'data-testid=["\']deals-history["\'].*?<tbody[^>]*>(.*?)</tbody>',
        html, re.DOTALL | re.IGNORECASE
    )
    if not table_match:
        # Try alternative: find table after the heading text
        table_match = re.search(
            r'נכסים שנמכרו באזור.*?<tbody[^>]*>(.*?)</tbody>',
            html, re.DOTALL | re.IGNORECASE
        )
    if not table_match:
        return ""

    tbody = table_match.group(1)

    # Extract each row
    rows = re.findall(r'<tr[^>]*>(.*?)</tr>', tbody, re.DOTALL)
    if not rows:
        return ""

    deals = []
    for row in rows:
        cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL)
        if len(cells) < 7:
            continue

        # Clean cell text: strip HTML tags and whitespace
        clean = [re.sub(r'<[^>]+>', '', c).strip() for c in cells]
        # Remove RTL/LTR marks and clean price
        clean = [c.replace('\u200f', '').replace('\u200e', '').strip() for c in clean]

        address = clean[0]  # כתובת
        prop_type = clean[1]  # סוג נכס
        deal_date = clean[2]  # ת. עסקה
        rooms = clean[3]  # חד׳
        sqm = clean[4]  # מ״ר
        floor = clean[5]  # קומה
        built = clean[6]  # נבנה
        price_str = clean[7] if len(clean) > 7 else ""

        # Parse price: "2,300,000 ₪" → 2300000
        price_num = re.sub(r'[^\d]', '', price_str)
        price = int(price_num) if price_num else 0

        # Calculate price per sqm
        sqm_num = int(sqm) if sqm.isdigit() else 0
        ppsqm = f"₪{price // sqm_num:,}/מ\"ר" if price and sqm_num > 0 else ""

        parts = [address]
        if prop_type: parts.append(prop_type)
        if price: parts.append(f"₪{price:,}")
        if rooms: parts.append(f"{rooms} חד'")
        if sqm: parts.append(f"{sqm} מ\"ר")
        if floor: parts.append(f"קומה {floor}")
        if ppsqm: parts.append(ppsqm)
        if deal_date: parts.append(f"[{deal_date}]")

        deals.append("• " + " | ".join(parts))

    if not deals:
        return ""

    header = f"נכסים שנמכרו באזור ({len(deals)} עסקאות):"
    return "\n".join([header] + deals[:15])  # Max 15 deals


def _check_amenity_list(item_data, keyword):
    """Check if keyword appears in any amenity list/tags structure."""
    keyword_l = keyword.lower()
    # Check tags array
    for t in item_data.get("tags", []):
        name = t.get("name", "") if isinstance(t, dict) else str(t)
        if keyword_l in name.lower():
            return True
    # Check amenitiesList / features
    for key in ("amenitiesList", "features", "amenities_list"):
        lst = item_data.get(key, [])
        if isinstance(lst, list):
            for a in lst:
                name = a.get("name", "") if isinstance(a, dict) else str(a)
                if keyword_l in name.lower():
                    return True
    return False


def _extract_deals_from_html(html):
    """
    Extract comparable sales from Yad2's HTML deals-history table.
    
    The table has data-testid="deals-history" and columns:
    כתובת | סוג נכס | ת. עסקה | חד׳ | מ״ר | קומה | נבנה | מחיר
    
    This data is server-side rendered and NOT available in the JSON API.
    Discovered via Chrome DevTools inspection of actual Yad2 listing pages.
    """
    # Find the deals-history section
    # The table rows are inside: <section data-testid="deals-history"> ... <tr>...</tr>
    section_match = re.search(
        r'data-testid="deals-history"(.*?)</section>',
        html, re.DOTALL
    )
    if not section_match:
        return ""

    section_html = section_match.group(1)

    # Extract all table rows (skip header row)
    rows = re.findall(r'<tr[^>]*>(.*?)</tr>', section_html, re.DOTALL)
    if not rows:
        return ""

    deals = []
    for row in rows:
        # Extract cell contents
        cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL)
        if len(cells) < 7:
            continue

        # Clean HTML tags from cell content
        def clean(cell):
            text = re.sub(r'<[^>]+>', '', cell)
            text = re.sub(r'[\u200f\u200e\xa0]', '', text)  # Remove RTL/LTR marks, nbsp
            return text.strip()

        address = clean(cells[0])
        prop_type = clean(cells[1])
        date = clean(cells[2])
        rooms = clean(cells[3])
        sqm = clean(cells[4])
        floor = clean(cells[5])
        built = clean(cells[6]) if len(cells) > 6 else ""
        price_raw = clean(cells[7]) if len(cells) > 7 else ""

        # Parse price: "2,300,000 ₪" → 2300000
        price_num = re.sub(r'[^\d]', '', price_raw)
        if not price_num or not address:
            continue
        price = int(price_num)

        # Calculate price per sqm
        ppsqm = ""
        try:
            sqm_num = int(sqm)
            if sqm_num > 0:
                ppsqm = f"₪{int(price/sqm_num):,}/מ\"ר"
        except:
            pass

        # Format the deal line
        parts = [address]
        parts.append(f"₪{price:,}")
        if rooms:
            parts.append(f"{rooms} חד'")
        if sqm:
            parts.append(f"{sqm} מ\"ר")
        if floor:
            parts.append(f"קומה {floor}")
        if ppsqm:
            parts.append(ppsqm)
        if date:
            parts.append(f"[{date}]")

        deals.append("• " + " | ".join(parts))

    if not deals:
        return ""

    header = f"נכסים שנמכרו באזור ({len(deals)} עסקאות מתוך יד2):"
    return "\n".join([header] + deals[:15])  # Max 15 deals


# ============================================================================
# AI OPPORTUNITY SCORER
# ============================================================================

AI_SYSTEM = """אתה אנליסט השקעות נדל"ן מנוסה וביקורתי עם 20+ שנות ניסיון בשוק הישראלי. התפקיד שלך הוא לבדוק כל עסקה בקפדנות ולהגן על הקונה מפני תשלום יתר. אתה לא איש מכירות — אתה היועץ הביקורתי ביותר של הקונה. כשיש ספק, היה שמרני.

CRITICAL RULES:
- Return ONLY valid JSON. No markdown. No explanation before or after.
- ALL text in the JSON MUST be in Hebrew. No English whatsoever.
- If location intelligence data contains English text, translate it to Hebrew in your analysis.
- Use simple Hebrew without quotation marks inside strings. Escape special characters."""


# ============================================================================
# TAVILY LOCATION INTELLIGENCE
# ============================================================================

def tavily_search(query, api_key, max_results=5, include_domains=None):
    """Run a single Tavily search query via POST to api.tavily.com."""
    try:
        import json as _json
        import urllib.request
        url = "https://api.tavily.com/search"
        payload = {
            "api_key": api_key,
            "query": query,
            "search_depth": "advanced",
            "max_results": max_results,
            "include_answer": True,
            "include_raw_content": False,
        }
        if include_domains:
            payload["include_domains"] = include_domains
        req = urllib.request.Request(
            url,
            data=_json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = _json.loads(resp.read().decode("utf-8"))

        results = []
        # Include the AI-generated answer if available
        if data.get("answer"):
            results.append(f"[Summary] {data['answer']}")
        # Include top results with source
        for item in data.get("results", [])[:max_results]:
            title = item.get("title", "")
            snippet = item.get("content", "")[:300]
            source = item.get("url", "")
            if snippet:
                src_short = source.split("/")[2] if "/" in source else source
                results.append(f"[{title} ({src_short})] {snippet}")
        return "\n".join(results)
    except Exception as e:
        log.warning(f"Tavily search error: {e}")
        return ""


def gather_location_intel(apt, cfg):
    """
    Run 3 Tavily searches focused on the EXACT apartment address.
    Every query centers on the specific building and its immediate surroundings.
    The summary explicitly references the address.
    """
    tav_cfg = cfg.get("tavily", {})
    api_key = tav_cfg.get("api_key", "") or os.environ.get("TAVILY_API_KEY", "")
    if not api_key or not tav_cfg.get("enabled", False):
        return ""

    street = apt.get("street", "").strip()       # e.g. "דיזנגוף 50"
    neighborhood = apt.get("neighborhood", "").strip()
    city = apt.get("city", "").strip()

    if not street or not city:
        return ""

    full_addr = f"{street}, {city}"
    # Extract just the street name without number for broader queries
    street_name = re.sub(r'\d+', '', street).strip()

    log.info(f"    Tavily: researching '{full_addr}'")
    sections = []

    # Query 1: Past transactions IN THIS BUILDING
    # Targets nadlan.gov.il, madlan.co.il, government transaction registry
    q1 = f'"{street}" {city} עסקאות נדלן שנמכרו דירות בבניין'
    r1 = tavily_search(q1, api_key, max_results=4,
                       include_domains=["nadlan.gov.il", "madlan.co.il", "yad2.co.il"])
    if r1:
        sections.append(("📊 עסקאות בבניין " + street, r1))
    time.sleep(0.5)

    # Query 2: THIS BUILDING — construction plans, תמ"א 38, permits, renovation
    q2 = f'"{full_addr}" תמ"א 38 OR פינוי בינוי OR היתר בנייה OR התחדשות עירונית OR שימור'
    r2 = tavily_search(q2, api_key, max_results=4)
    if r2:
        sections.append(("🏗 תוכניות בנייה ב-" + street, r2))
    time.sleep(0.5)

    # Query 3: IMMEDIATE SURROUNDINGS — projects on this street and adjacent blocks
    q3 = f'רחוב {street_name} {neighborhood} {city} פרויקט OR בנייה OR רכבת קלה OR פיתוח OR תוכנית מתאר'
    r3 = tavily_search(q3, api_key, max_results=4)
    if r3:
        sections.append(("📍 פיתוח בסביבת " + street, r3))

    if not sections:
        log.info(f"    Tavily: no results for '{full_addr}'")
        return ""

    # Build ADDRESS-FOCUSED summary
    summary_lines = []
    full_parts = []
    for title, raw in sections:
        full_parts.append(f"--- {title} ---\n{raw}")
        for line in raw.split("\n"):
            if line.startswith("[Summary]"):
                summary_lines.append(f"{title}: {line[10:].strip()}")
                break

    output = f"📋 מודיעין עבור הכתובת: {full_addr} (שכונת {neighborhood})\n"
    if summary_lines:
        output += "\n".join(summary_lines) + "\n\n"
    else:
        output += "(לא נמצא סיכום ממוקד — ראה פרטים מלאים למטה)\n\n"
    output += "\n\n".join(full_parts)

    output = output[:2500]
    log.info(f"    Tavily: {len(sections)} sections, {len(output)} chars for '{full_addr}'")
    return output

AI_PROMPT = """נתח את הדירה הבאה כהזדמנות השקעה/רכישה.

נתוני הנכס:
- כתובת: {address}
- עיר: {city}
- שכונה: {neighborhood}
- חדרים: {rooms}
- קומה: {floor}
- שטח: {size_sqm} מ"ר
- מחיר מבוקש: ₪{price:,}
- מחיר למ"ר: ₪{price_per_sqm:,}/מ"ר
- מעלית: {elevator}
- חנייה: {parking}
- מרפסת: {balcony}
- ממ"ד: {mamad}
- משופצת: {renovated}
- סוג נכס: {prop_type}
- תגיות: {tags}
- מוכר: {agent_or_private}
{price_drop_line}
{description_line}
{location_intel_line}
{comparable_sales_line}

מסגרת הערכה — החל כל קריטריון:

1. מחיר מול השוק (משקל: 30%)
   טווחי מחיר למ"ר לפי עיר (2025-2026):
   - תל אביב פרימיום (צפון ישן, רוטשילד, הבימה): ₪50,000-65,000/מ"ר
   - תל אביב טוב (דיזנגוף, פרישמן, בזל): ₪42,000-52,000/מ"ר
   - תל אביב פריפריה: ₪32,000-42,000/מ"ר
   - רמת גן מרכז: ₪28,000-38,000/מ"ר
   - חיפה כרמל מרכזי: ₪18,000-28,000/מ"ר
   - חיפה אחר: ₪12,000-20,000/מ"ר
   האם המחיר למ"ר נמוך, בתוך, או מעל הטווח למיקום הספציפי?

2. פוטנציאל תשואה שכירות (משקל: 20%)
   אמוד שכ"ד חודשי לדירה זו. חשב תשואה גולמית = (שכ"ד שנתי / מחיר) * 100.
   - מתחת ל-2.5%: תשואה חלשה (אופייני לת"א פרימיום)
   - 2.5-3.5%: סביר
   - 3.5-5%: תשואה טובה
   - מעל 5%: מצוין (ודא שזה ריאלי)

3. מאפיינים פיזיים וערך מוסף (משקל: 20%)
   דרג כל אחד: מעלית (+), חנייה (+, משמעותי בת"א), מרפסת (+), ממ"ד (+, קריטי יותר ויותר), קומה גבוהה עם נוף (+), שיפוץ (+, חוסך ₪150-300 אלף).
   הפחת עבור: קומת קרקע (-), ללא מעלית מעל קומה 2 (-), ללא חנייה במרכז ת"א (-), דורש שיפוץ (אמוד עלות).

4. מנוף למשא ומתן (משקל: 15%)
   - מוכר פרטי (לא מתווך): מרחב מו"מ גדול יותר, בדרך כלל 3-8% מתחת למחיר
   - ירידת מחיר: מוכר מוטיבציה, הפחתה נוספת אפשרית
   - ימים בשוק: יותר = יותר מנוף
   - מחיר יתר מול עסקאות דומות: כמת את הפער

5. הערכת סיכונים (משקל: 15%)
   - סיכון שוק: האם השכונה במגמת עלייה, יציבה, או ירידה?
   - סיכון נזילות: כמה מהר ניתן למכור מחדש? (אזורי פרימיום = ימים, פריפריה = חודשים)
   - סיכון פיזי: בניין ישן ללא שיפוץ = עלויות תחזוקה נדחית
   - סיכון רגולטורי: חשיפה לפיקוח שכ"ד, מגמות ארנונה
   - אם נדרשת עליית ערך כדי להצדיק את המחיר, זו ספקולציה — סמן זאת
   - השתמש במודיעין המיקום אם סופק: המידע מתייחס לבניין ולרחוב הספציפיים. שקלל תוכניות התחדשות עירונית (תמ"א 38/פינוי בינוי), מחירי עסקאות אחרונות בבניין או ברחוב, פרויקטי בנייה בסביבה, ותשתיות מתוכננות (רכבת קלה, כבישים).
   - אם סופקו עסקאות שנסגרו באזור: זהו מידע קריטי! השווה ישירות בין המחיר המבוקש לבין מחירי העסקאות שנסגרו. חשב מחיר למ"ר של כל עסקה והשווה למחיר למ"ר של הדירה הנוכחית. ציין בפירוש אם המחיר המבוקש גבוה או נמוך מעסקאות דומות.

מדריך ציונים:
9-10: יוצא דופן — מחיר נמוך משמעותית מהשוק, יסודות חזקים, ערך מוסף ברור
7-8: הזדמנות טובה — מחיר הוגן עד טוב, שכונה איכותית, מאפיינים טובים
5-6: ממוצע — מחיר שוק, ללא יתרון מיוחד, סביר אך לא מרגש
3-4: מתחת לממוצע — מחיר יתר למיקום, חסרים מאפיינים חשובים, או שכונה חלשה
1-2: גרוע — מחיר יתר משמעותי, דגלים אדומים, או אזור בירידה

כל הטקסטים חייבים להיות בעברית בלבד. אם מודיעין המיקום מכיל טקסט באנגלית — תרגם אותו לעברית.

החזר רק JSON תקין:
{{
  "score": <מספר שלם 1-10>,
  "summary": "<1-2 משפטים בעברית — הערכה ישירה כמו ייעוץ לחבר>",
  "pros": ["<יתרון 1 בעברית>", "<יתרון 2>", "<יתרון 3>"],
  "cons": ["<חיסרון 1 בעברית>", "<חיסרון 2>"],
  "value_assessment": "<אחד מ: מציאה|מתחת לשוק|מחיר הוגן|מעט יקר|יקר|יקר מאוד>",
  "estimated_market_value": <אומדן שווי שוק ב-₪ או null>,
  "estimated_monthly_rent": <אומדן שכ״ד חודשי ב-₪ או null>,
  "estimated_yield_pct": <תשואה גולמית שנתית באחוזים או null>,
  "negotiation_room_pct": <אחוז הנחה אפשרי או null>,
  "risk_level": "<אחד מ: נמוך|בינוני|גבוה>"
}}
"""


def analyze_with_ai(apt, cfg):
    """Score a listing using Claude API."""
    ai_cfg = cfg.get("ai", {})
    api_key = ai_cfg.get("anthropic_api_key", "") or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return None

    price_drop = ""
    if apt.get("price_before") and apt["price_before"] > apt["price"]:
        drop = apt["price_before"] - apt["price"]
        price_drop = f"- ירידת מחיר: ₪{drop:,} (מחיר קודם: ₪{apt['price_before']:,})"

    desc = apt.get("description", "")
    desc_line = f"- תיאור המוכר: {desc[:500]}" if desc else "- תיאור המוכר: לא זמין"

    loc_intel = apt.get("location_intel", "")
    loc_intel_line = f"\nמודיעין מיקום עבור הכתובת ({apt.get('street','')}, {apt.get('city','')}):\n{loc_intel}" if loc_intel else ""

    comps = apt.get("comparable_sales", "")
    comps_line = f"\nעסקאות שנסגרו באזור (מתוך יד2):\n{comps}" if comps else ""

    prompt = AI_PROMPT.format(
        address=apt["address"],
        city=apt.get("city", ""),
        neighborhood=apt["neighborhood"],
        rooms=apt.get("rooms", "?"),
        floor=apt.get("floor", "?"),
        size_sqm=apt.get("size_sqm", "?"),
        price=apt.get("price", 0),
        price_per_sqm=apt.get("price_per_sqm", 0),
        elevator="כן" if apt.get("elevator") else "לא",
        parking="כן" if apt.get("parking") else "לא",
        balcony="כן" if apt.get("balcony") else "לא",
        mamad="כן" if apt.get("mamad") else "לא",
        renovated="כן" if apt.get("renovated") else "לא",
        prop_type=apt.get("prop_type", ""),
        tags=", ".join(apt.get("tags", [])),
        agent_or_private="סוכן" if apt.get("is_agent") else "פרטי",
        price_drop_line=price_drop,
        description_line=desc_line,
        location_intel_line=loc_intel_line,
        comparable_sales_line=comps_line,
    )

    try:
        import anthropic
        client = anthropic.Anthropic(api_key=api_key)
        resp = client.messages.create(
            model=ai_cfg.get("model", "claude-haiku-4-5-20251001"),
            max_tokens=800,
            system=AI_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = resp.content[0].text.strip()
        raw = re.sub(r'^```json\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)

        # Try parsing as-is first
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass

        # Repair attempt 1: extract JSON object between first { and last }
        m = re.search(r'\{.*\}', raw, re.DOTALL)
        if m:
            try:
                return json.loads(m.group())
            except json.JSONDecodeError:
                pass

        # Repair attempt 2: fix common issues (unescaped quotes in Hebrew strings)
        fixed = m.group() if m else raw
        # Replace problematic characters inside string values
        fixed = re.sub(r'(?<=: ")(.*?)(?="[,\n\}])', lambda x: x.group().replace('"', '\\"'), fixed)
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            pass

        # Repair attempt 3: extract individual fields with regex
        log.warning(f"JSON repair failed, extracting fields manually")
        score_m = re.search(r'"score"\s*:\s*(\d+)', raw)
        summary_m = re.search(r'"summary"\s*:\s*"([^"]*(?:\\.[^"]*)*)"', raw)
        value_m = re.search(r'"value_assessment"\s*:\s*"([^"]*)"', raw)
        return {
            "score": int(score_m.group(1)) if score_m else 5,
            "summary": summary_m.group(1) if summary_m else "",
            "pros": [],
            "cons": [],
            "value_assessment": value_m.group(1) if value_m else "",
            "estimated_market_value": None,
        }
    except Exception as e:
        log.warning(f"AI error: {e}")
        return None


def auto_score(apt):
    """
    Fallback heuristic scoring based on real estate investment methodology.
    Mirrors the 5-criterion framework used in the AI prompt.
    """
    score = 5.0
    ppsqm = apt.get("price_per_sqm", 0) or 0
    price = apt.get("price", 0) or 0
    city = (apt.get("city") or "").lower()
    neighborhood = (apt.get("neighborhood") or "").lower()

    # --- 1. PRICE vs MARKET (weight: 30% → max ±3 points) ---
    # Determine market range based on city/neighborhood
    if "תל אביב" in city:
        premium = any(k in neighborhood for k in ["צפון הישן", "רוטשילד", "הבימה", "לב העיר", "לב תל אביב"])
        if premium:
            market_low, market_high = 50000, 65000
        else:
            market_low, market_high = 38000, 52000
    elif "חיפה" in city:
        if "כרמל" in neighborhood:
            market_low, market_high = 18000, 28000
        else:
            market_low, market_high = 12000, 20000
    elif "רמת גן" in city:
        market_low, market_high = 28000, 38000
    else:
        market_low, market_high = 25000, 40000

    if ppsqm:
        market_mid = (market_low + market_high) / 2
        if ppsqm < market_low * 0.85:           # >15% below range = exceptional
            score += 3
        elif ppsqm < market_low:                  # below range
            score += 2
        elif ppsqm < market_mid:                  # below midpoint
            score += 1
        elif ppsqm > market_high * 1.1:           # >10% above range
            score -= 2
        elif ppsqm > market_high:                 # above range
            score -= 1

    # --- 2. RENTAL YIELD POTENTIAL (weight: 20% → max ±2 points) ---
    # Estimate rent: ~0.25-0.35% of property value per month in Israel
    if price:
        est_monthly_rent = price * 0.003  # ~3.6% annual gross yield baseline
        # Adjust by city
        if "תל אביב" in city:
            est_monthly_rent = price * 0.0025  # lower yield in TLV
        elif "חיפה" in city:
            est_monthly_rent = price * 0.004   # higher yield in Haifa
        annual_rent = est_monthly_rent * 12
        gross_yield = (annual_rent / price) * 100
        if gross_yield >= 5:    score += 2
        elif gross_yield >= 3.5: score += 1
        elif gross_yield < 2.5:  score -= 1

    # --- 3. PHYSICAL ATTRIBUTES (weight: 20% → max ±2 points) ---
    amenity_score = 0
    if apt.get("parking"):    amenity_score += 0.5   # significant in TLV
    if apt.get("elevator"):   amenity_score += 0.4
    if apt.get("balcony"):    amenity_score += 0.3
    if apt.get("mamad"):      amenity_score += 0.4   # increasingly critical
    if apt.get("renovated"):  amenity_score += 0.6   # saves ₪150-300K
    floor = apt.get("floor")
    if floor and floor >= 4 and apt.get("elevator"):
        amenity_score += 0.3  # high floor with elevator = premium
    if floor == 0:
        amenity_score -= 0.5  # ground floor discount
    score += min(2, max(-1, amenity_score))

    # --- 4. NEGOTIATION LEVERAGE (weight: 15% → max ±1.5 points) ---
    if not apt.get("is_agent"):  # private seller
        score += 0.5
    if apt.get("price_before") and apt["price_before"] > price:
        drop_pct = (apt["price_before"] - price) / apt["price_before"] * 100
        if drop_pct >= 5:
            score += 1.0  # significant price drop = motivated seller
        else:
            score += 0.5

    # --- 5. RISK FACTORS (weight: 15% → max -1.5 points) ---
    # No elevator above floor 2 = risk
    if floor and floor >= 3 and not apt.get("elevator"):
        score -= 0.5
    # No mamad = risk in Israel
    if not apt.get("mamad"):
        score -= 0.3
    # Very high price = liquidity risk on resale
    if price and price > 5000000:
        score -= 0.3

    return max(1, min(10, round(score)))


# ============================================================================
# DATABASE
# ============================================================================

def init_db():
    c = sqlite3.connect(DB)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS apartments (
        item_id TEXT PRIMARY KEY, title TEXT, address TEXT, street TEXT,
        neighborhood TEXT, city TEXT, rooms REAL, floor INTEGER,
        price INTEGER, price_before INTEGER, size_sqm INTEGER,
        price_per_sqm INTEGER,
        parking INT DEFAULT 0, elevator INT DEFAULT 0,
        balcony INT DEFAULT 0, ac INT DEFAULT 0, mamad INT DEFAULT 0,
        renovated INT DEFAULT 0, prop_type TEXT, description TEXT,
        location_intel TEXT, comparable_sales TEXT,
        images TEXT, link TEXT, is_agent INT DEFAULT 0,
        first_seen TEXT, last_seen TEXT, is_new INT DEFAULT 1,
        area_match TEXT, tags TEXT, lat REAL, lon REAL,
        publish_date TEXT,
        ai_score REAL, ai_summary TEXT, ai_pros TEXT, ai_cons TEXT,
        ai_value TEXT, ai_market_value INTEGER,
        ai_rent INTEGER, ai_yield REAL, ai_negotiation REAL, ai_risk TEXT,
        raw_json TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS scan_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, total INT, new INT
    )""")
    c.commit()
    return c


def upsert(c, a):
    now = datetime.now().isoformat()
    if c.execute("SELECT 1 FROM apartments WHERE item_id=?", (a["item_id"],)).fetchone():
        c.execute("UPDATE apartments SET last_seen=?, price=? WHERE item_id=?",
                  (now, a.get("price"), a["item_id"]))
        c.commit()
        return False
    c.execute(
        """INSERT INTO apartments (item_id,title,address,street,neighborhood,city,
           rooms,floor,price,price_before,size_sqm,price_per_sqm,
           parking,elevator,balcony,ac,mamad,renovated,prop_type,description,
           location_intel,comparable_sales,
           images,link,is_agent,first_seen,last_seen,is_new,
           area_match,tags,lat,lon,publish_date,
           ai_score,ai_summary,ai_pros,ai_cons,ai_value,ai_market_value,
           ai_rent,ai_yield,ai_negotiation,ai_risk,
           raw_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (a["item_id"], a.get("title",""), a.get("address",""), a.get("street",""),
         a.get("neighborhood",""), a.get("city",""), a.get("rooms"), a.get("floor"),
         a.get("price"), a.get("price_before"), a.get("size_sqm"), a.get("price_per_sqm"),
         int(bool(a.get("parking"))), int(bool(a.get("elevator"))),
         int(bool(a.get("balcony"))), int(bool(a.get("ac"))), int(bool(a.get("mamad"))),
         int(bool(a.get("renovated"))), a.get("prop_type",""), a.get("description",""),
         a.get("location_intel",""), a.get("comparable_sales",""),
         json.dumps(a.get("images",[]),ensure_ascii=False), a.get("link",""),
         int(bool(a.get("is_agent"))), now, now,
         a.get("area_match",""), json.dumps(a.get("tags",[]),ensure_ascii=False),
         a.get("lat"), a.get("lon"), a.get("publish_date",""),
         a.get("ai_score"), a.get("ai_summary",""),
         json.dumps(a.get("ai_pros",[]),ensure_ascii=False),
         json.dumps(a.get("ai_cons",[]),ensure_ascii=False),
         a.get("ai_value",""), a.get("ai_market_value"),
         a.get("ai_rent"), a.get("ai_yield"), a.get("ai_negotiation"), a.get("ai_risk",""),
         json.dumps(a.get("_raw",{}),ensure_ascii=False))
    )
    c.commit()
    return True


def cleanup_old(conn, max_age_days=7):
    cutoff = (datetime.now() - timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    count = conn.execute("""
        SELECT COUNT(*) FROM apartments WHERE
        (publish_date != '' AND publish_date IS NOT NULL AND publish_date < ?)
        OR ((publish_date IS NULL OR publish_date = '') AND first_seen < ?)
    """, (cutoff, cutoff + "T00:00:00")).fetchone()[0]
    if count > 0:
        conn.execute("""
            DELETE FROM apartments WHERE
            (publish_date != '' AND publish_date IS NOT NULL AND publish_date < ?)
            OR ((publish_date IS NULL OR publish_date = '') AND first_seen < ?)
        """, (cutoff, cutoff + "T00:00:00"))
        conn.commit()
        log.info(f"🧹 Removed {count} listings older than {max_age_days} days")


def export_json(conn, cfg):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(apartments)").fetchall()]
    rows = conn.execute("SELECT * FROM apartments ORDER BY ai_score DESC, is_new DESC, first_seen DESC").fetchall()
    apts = []
    for r in rows:
        d = dict(zip(cols, r))
        d["images"] = json.loads(d.get("images") or "[]")
        d["tags"] = json.loads(d.get("tags") or "[]")
        d["ai_pros"] = json.loads(d.get("ai_pros") or "[]")
        d["ai_cons"] = json.loads(d.get("ai_cons") or "[]")
        for bf in ("parking","elevator","balcony","ac","mamad","renovated","is_new","is_agent"):
            d[bf] = bool(d.get(bf))
        d.pop("raw_json", None)
        apts.append(d)
    s = cfg["search"]
    city_names = [c["name"] for c in cfg.get("cities", [])]
    payload = {
        "updated": datetime.now().isoformat(),
        "count": len(apts),
        "config": {
            "rooms": f"{s['rooms_min']}-{s['rooms_max']}",
            "price": f"₪{s['price_min']:,}-{s['price_max']:,}",
            "cities": city_names,
        },
        "apartments": apts,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    log.info(f"Exported {len(apts)} apartments")


# ============================================================================
# SCRAPE + ANALYZE
# ============================================================================

def scrape(cfg):
    s = cfg["search"]
    cities = cfg.get("cities", [])
    log.info(f"HTTP: {HTTP_LIB} | rooms={s['rooms_min']}-{s['rooms_max']} | "
             f"price=₪{s['price_min']:,}-{s['price_max']:,} | {len(cities)} cities")

    build_id = get_build_id()
    if not build_id:
        return []

    all_apts = []
    seen = set()
    delay = cfg["schedule"]["delay_between_requests_sec"]

    for city in cities:
        city_name = city["name"]
        filter_areas = city.get("filter_areas", False)
        area_keywords = [kw.lower() for kw in city.get("area_keywords", [])]

        log.info(f"\n{'='*40}")
        log.info(f"City: {city_name} (code={city['city_code']}, "
                 f"filter={'keywords' if filter_areas else 'ALL areas'})")

        city_apts = []
        page = 1
        while page <= cfg["schedule"]["max_pages"]:
            url = build_feed_url(build_id, cfg, city, page=page)
            time.sleep(delay + random.uniform(0, 1.5))
            data = fetch(url)
            if not data:
                break
            items = extract_listings(data)
            if not items:
                break

            n = 0
            for raw in items:
                apt = parse_listing(raw, cfg)
                if apt and apt["item_id"] not in seen:
                    seen.add(apt["item_id"])

                    # Keyword matching
                    if area_keywords:
                        text = f"{apt['address']} {apt['neighborhood']} {apt['street']} {apt['title']}".lower()
                        for kw in area_keywords:
                            if kw in text:
                                apt["area_match"] = kw
                                break

                    # For cities with no area filter, tag with city name
                    if not filter_areas and not apt["area_match"]:
                        apt["area_match"] = city_name

                    apt["_slug"] = city.get("slug", "israel")
                    city_apts.append(apt)
                    n += 1

            log.info(f"  p{page}: {len(items)} items → {n} new")
            if not extract_pagination(data):
                break
            page += 1

        # Area filtering
        if filter_areas:
            before = len(city_apts)
            kept = [a for a in city_apts if a["area_match"]]
            rejected_hoods = set(a["neighborhood"] for a in city_apts if not a["area_match"] and a["neighborhood"])
            city_apts = kept
            if rejected_hoods:
                log.info(f"  Filtered: {before} → {len(kept)} "
                         f"(rejected neighborhoods: {rejected_hoods})")
            else:
                log.info(f"  Filtered: {before} → {len(kept)}")

        log.info(f"  {city_name}: {len(city_apts)} apartments kept")

        # Enrich each listing with detail page data (description + amenities)
        if city_apts and build_id:
            log.info(f"  Enriching {len(city_apts)} listings...")
            slug = city.get("slug", "israel")
            for apt in city_apts:
                enrich_listing(apt, build_id, slug, delay=delay)

        all_apts.extend(city_apts)

        # Delay between cities
        time.sleep(3 + random.uniform(1, 2))

    log.info(f"\nTotal across all cities: {len(all_apts)}")
    return all_apts


def analyze_listings(apts, cfg):
    """Run AI analysis on new listings."""
    ai_cfg = cfg.get("ai", {})
    if not ai_cfg.get("enabled"):
        log.info("AI disabled — using heuristic scoring")
        for a in apts:
            a["ai_score"] = auto_score(a)
        return

    api_key = ai_cfg.get("anthropic_api_key", "") or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        log.warning("No API key — falling back to heuristic scoring")
        for a in apts:
            a["ai_score"] = auto_score(a)
        return

    log.info(f"Analyzing {len(apts)} listings with AI...")
    for i, a in enumerate(apts):
        result = analyze_with_ai(a, cfg)
        if result:
            a["ai_score"] = result.get("score", 5)
            a["ai_summary"] = result.get("summary", "")
            a["ai_pros"] = result.get("pros", [])
            a["ai_cons"] = result.get("cons", [])
            a["ai_value"] = result.get("value_assessment", "")
            a["ai_market_value"] = result.get("estimated_market_value")
            a["ai_rent"] = result.get("estimated_monthly_rent")
            a["ai_yield"] = result.get("estimated_yield_pct")
            a["ai_negotiation"] = result.get("negotiation_room_pct")
            a["ai_risk"] = result.get("risk_level", "")
            emoji = "🔥" if a["ai_score"] >= 8 else "✓" if a["ai_score"] >= 6 else "·"
            log.info(f"  {emoji} [{a['ai_score']}/10] ₪{a['price']:,} | "
                     f"{a['address'][:35]} | {a.get('ai_value','')} | "
                     f"yield={a.get('ai_yield','?')}% | risk={a.get('ai_risk','?')}")
        else:
            a["ai_score"] = auto_score(a)
        time.sleep(0.5)

    # Sort by score
    apts.sort(key=lambda a: -(a.get("ai_score") or 0))


# ============================================================================
# RUN
# ============================================================================

def run_once():
    cfg = load_cfg()
    conn = init_db()
    log.info("=" * 60 + "\nSALE SCAN CYCLE\n" + "=" * 60)

    cleanup_old(conn, cfg["search"].get("max_listing_age_days", 7))

    apts = scrape(cfg)

    # Gather location intelligence via Tavily (before AI scoring)
    tav_cfg = cfg.get("tavily", {})
    if tav_cfg.get("enabled") and (tav_cfg.get("api_key") or os.environ.get("TAVILY_API_KEY")):
        log.info(f"\n📡 Gathering location intelligence for {len(apts)} listings...")
        for a in apts:
            a["location_intel"] = gather_location_intel(a, cfg)
            time.sleep(0.3)
    else:
        log.info("Tavily disabled or no API key — skipping location intel")

    analyze_listings(apts, cfg)

    new_c, new_a = 0, []
    for a in apts:
        if upsert(conn, a):
            new_c += 1
            new_a.append(a)
            score = a.get("ai_score", "?")
            log.info(f"  🆕 [{score}/10] {a['address']} | ₪{a['price']:,} | "
                     f"{a.get('size_sqm','?')}sqm | ₪{a.get('price_per_sqm','?')}/sqm")

    export_json(conn, cfg)
    conn.execute("INSERT INTO scan_log (ts,total,new) VALUES (?,?,?)",
                 (datetime.now().isoformat(), len(apts), new_c))
    conn.commit()

    # Notify top opportunities
    threshold = cfg.get("ai", {}).get("score_threshold", 7)
    hot = [a for a in new_a if (a.get("ai_score") or 0) >= threshold]
    if hot:
        log.info(f"🔥 {len(hot)} hot opportunities (score ≥ {threshold})!")
        notify_tg(hot, cfg)

    log.info(f"Done: {len(apts)} found, {new_c} new")
    conn.close()
    return new_c


def notify_tg(apts, cfg):
    n = cfg.get("notifications", {})
    if not n.get("telegram_enabled") or not n.get("telegram_bot_token"):
        return
    try:
        import requests as rq
    except ImportError:
        return
    for a in apts[:5]:
        msg = (f"🔥 <b>הזדמנות! [{a.get('ai_score',0)}/10]</b>\n"
               f"📍 {a['address']}\n"
               f"💰 ₪{a['price']:,} ({a.get('price_per_sqm',0):,}/מ\"ר)\n"
               f"🛏 {a.get('rooms','?')} | 📐 {a.get('size_sqm','?')}מ\"ר | קומה {a.get('floor','?')}\n"
               f"📝 {a.get('ai_summary','')}\n"
               f"🔗 <a href=\"{a['link']}\">צפה ביד2</a>")
        try:
            rq.post(f"https://api.telegram.org/bot{n['telegram_bot_token']}/sendMessage",
                    json={"chat_id":n["telegram_chat_id"],"text":msg,"parse_mode":"HTML"}, timeout=10)
            time.sleep(0.5)
        except: pass


def main():
    cfg = load_cfg()
    hrs = cfg["schedule"]["interval_hours"]
    log.info(f"Yad2 Sale Finder | interval={hrs}h")
    while True:
        try: run_once()
        except KeyboardInterrupt: break
        except Exception as e: log.error(f"Error: {e}", exc_info=True)
        log.info(f"Next in {hrs}h...")
        try: time.sleep(hrs * 3600)
        except KeyboardInterrupt: break


if __name__ == "__main__":
    if "--reset" in sys.argv:
        for p in (DB, OUT): p.unlink(missing_ok=True)
        log.info("Reset done.")
    elif "--debug" in sys.argv:
        cfg = load_cfg()
        bid = get_build_id()
        if not bid: sys.exit(1)
        for city in cfg.get("cities", []):
            log.info(f"\n--- {city['name']} (code={city['city_code']}, slug={city['slug']}) ---")
            url = build_feed_url(bid, cfg, city, page=1)
            log.info(f"URL: {url}")
            data = fetch(url)
            if not data:
                log.warning(f"No data for {city['name']}")
                continue
            items = extract_listings(data)
            log.info(f"✓ {len(items)} listings")
            if items:
                a = parse_listing(items[0], cfg)
                if a:
                    log.info(f"  Sample: {a['address']} | {a['neighborhood']} | "
                             f"₪{a['price']:,} | {a['rooms']}r | {a['size_sqm']}sqm")
                    # Test enrichment on first item
                    log.info(f"  Testing enrichment for {a['item_id']}...")
                    enrich_listing(a, bid, city["slug"], delay=1)
                    log.info(f"  After enrich: elev={a['elevator']} park={a['parking']} "
                             f"mamad={a['mamad']} desc={len(a.get('description',''))}ch")
    elif "--dump" in sys.argv:
        # Dump raw API data for a specific token or first listing
        cfg = load_cfg()
        bid = get_build_id()
        if not bid: sys.exit(1)
        token = next((a for a in sys.argv if not a.startswith("-") and a != sys.argv[0]), None)
        city = cfg["cities"][0]
        slug = city["slug"]
        if token:
            log.info(f"Fetching item: {token}")
        else:
            url = build_feed_url(bid, cfg, city, page=1)
            data = fetch(url)
            items = extract_listings(data) if data else []
            if not items:
                log.error("No listings found"); sys.exit(1)
            token = items[0].get("token")
            # Dump raw feed item
            dump_path = DIR / "dump_feed_item.json"
            with open(dump_path, "w", encoding="utf-8") as f:
                json.dump(items[0], f, ensure_ascii=False, indent=2)
            log.info(f"Feed item raw data → {dump_path}")

        # Fetch item detail page
        for endpoint in [
            f"{YAD2_BASE}/realestate/_next/data/{bid}/item/{slug}/{token}.json",
            f"{YAD2_BASE}/realestate/_next/data/{bid}/item/{token}.json",
        ]:
            log.info(f"Trying: {endpoint}")
            data = fetch(endpoint)
            if data:
                dump_path = DIR / "dump_item_detail.json"
                with open(dump_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                log.info(f"✓ Item detail raw data → {dump_path}")
                break
        else:
            # Try HTML page
            html_url = f"{YAD2_BASE}/realestate/item/{slug}/{token}"
            log.info(f"Trying HTML: {html_url}")
            html = fetch(html_url, as_json=False)
            if html:
                # Extract __NEXT_DATA__
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
                if m:
                    nd = json.loads(m.group(1))
                    dump_path = DIR / "dump_next_data.json"
                    with open(dump_path, "w", encoding="utf-8") as f:
                        json.dump(nd, f, ensure_ascii=False, indent=2)
                    log.info(f"✓ __NEXT_DATA__ → {dump_path}")
                # Extract meta description
                m = re.search(r'<meta\s+name=["\']description["\']\s+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
                if m:
                    log.info(f"Meta description: {m.group(1)[:200]}")
                dump_path = DIR / "dump_page.html"
                with open(dump_path, "w", encoding="utf-8") as f:
                    f.write(html[:50000])
                log.info(f"HTML page → {dump_path}")
            else:
                log.error("Could not fetch item detail")
        log.info("Done. Check dump_*.json files for raw data structure.")
    elif "--once" in sys.argv: run_once()
    else: main()
