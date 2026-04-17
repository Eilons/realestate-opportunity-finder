# 🏆 Apartment Opportunity Finder

AI-powered tool that scans for-sale apartments, enriches each listing with real transaction data and web research, then scores every apartment as an investment opportunity using AI.

---

## Architecture

```
┌──────────┐   ┌──────────┐   ┌───────────┐   ┌──────────┐   ┌──────────┐   ┌───────────┐   ┌───────────┐
│  Scrape   │──▶│  Parse   │──▶│  Enrich   │──▶│  Deals   │──▶│  Tavily  │──▶│ AI Score  │──▶│ Dashboard │
│  Yad2 API │   │ & Filter │   │ Detail pg │   │   API    │   │ Research │   │           │   │  :8081    │
└──────────┘   └──────────┘   └───────────┘   └──────────┘   └──────────┘   └───────────┘   └───────────┘
```

### Pipeline Steps

| Step | What happens | Data source |
|------|-------------|-------------|
| **1. Scrape** | Fetches apartment listings per city via Yad2's Next.js `_next/data` API | Feed API |
| **2. Parse & Filter** | Applies price/rooms/sqm filters, then keyword-based area filtering per city | Feed JSON |
| **3. Enrich** | Fetches each listing's detail page for description, amenities (`inProperty`), and agent detection | Item JSON API |
| **4. Deals** | Calls `gw.yad2.co.il/latest-deals-completed/` with apartment coordinates to get nearby closed transactions | Deals API |
| **5. Tavily** | Runs 3 web searches per listing: building transactions (nadlan.gov.il), urban renewal plans, nearby development | Tavily API |
| **6. AI Score** | Claude Haiku analyzes all data using a 5-criterion weighted framework, returns score + Hebrew assessment | Anthropic API |
| **7. Dashboard** | Dark-themed responsive UI with scores, metrics, filters, comparable sales, and location intel | localhost:8081 |

---

## Quick Start

### 1. Install dependencies

```bash
pip install curl_cffi anthropic
```

If `curl_cffi` fails, the scraper falls back to `cloudscraper` → `requests`:
```bash
pip install cloudscraper requests
```

### 2. Add API keys to `config.json`

```json
"ai": {
    "anthropic_api_key": "sk-ant-api03-..."
},
"tavily": {
    "api_key": "tvly-..."
}
```

Or use environment variables:
```bash
export ANTHROPIC_API_KEY="sk-ant-..."
export TAVILY_API_KEY="tvly-..."
```

### 3. Run

```bash
python scraper.py --reset    # Clear old data (required on first run / after updates)
python scraper.py --debug    # Test API connectivity for all cities
python run.py                # Start scraper + dashboard
```

Open [http://localhost:8081](http://localhost:8081)

---

## API Keys

| Service | Free tier | Cost | Get key at |
|---------|-----------|------|-----------|
| [Anthropic](https://console.anthropic.com/settings/keys) | Pay-per-use | ~$0.001/listing with Haiku | console.anthropic.com |
| [Tavily](https://app.tavily.com) | 1,000 searches/month | Free for personal use | app.tavily.com |

Without API keys, the tool still works — it uses a heuristic scorer (less nuanced but free) and skips Tavily research.

---

## CLI Reference

| Command | Description |
|---------|-------------|
| `python run.py` | Start scraper + dashboard server together |
| `python scraper.py` | Continuous mode — scans every N hours |
| `python scraper.py --once` | Single scan cycle, then exit |
| `python scraper.py --debug` | Test API for each city, enrich one sample listing |
| `python scraper.py --dump` | Dump raw API response to JSON files for inspection |
| `python scraper.py --dump TOKEN` | Dump a specific listing's detail page by its token ID |
| `python scraper.py --reset` | Delete database and output files (required after schema changes) |
| `python server.py` | Start only the dashboard server |

---

## Features

### Multi-City Support

Each city is configured independently with its own area filtering:

```json
"cities": [
    {
        "name": "Tel Aviv",
        "city_code": "5000",
        "slug": "tel-aviv-area",
        "filter_areas": true,
        "area_keywords": ["צפון הישן", "רוטשילד", "דיזנגוף", ...]
    },
    {
        "name": "Ramat Gan",
        "city_code": "8600",
        "slug": "tel-aviv-area",
        "filter_areas": false,
        "area_keywords": []
    }
]
```

- `filter_areas: true` → only keeps apartments matching `area_keywords` (keyword search against address, neighborhood, street)
- `filter_areas: false` → keeps ALL apartments in the city

### Slug Reference

| Region (Hebrew) | Slug | Example Cities (code) |
|-----------------|------|-----------------------|
| תל אביב והסביבה | `tel-aviv-area` | Tel Aviv (5000), Ramat Gan (8600), Givatayim, Bat Yam, Holon |
| מישור החוף הצפוני | `coastal-north` | Haifa (4000), Hadera, Netanya |
| מרכז והשרון | `center-and-sharon` | Ra'anana, Herzliya, Petah Tikva, Kfar Saba |
| ירושלים והסביבה | `jerusalem-area` | Jerusalem |
| צפון והעמקים | `north-and-valleys` | Tiberias, Nazareth, Afula |
| דרום | `south` | Beer Sheva, Ashkelon, Ashdod |
| יהודה, שומרון ובקעת הירדן | `east` | Ariel, Ma'ale Adumim |

To find a city code: search on yad2.co.il and look at the URL for `?city=XXXX`.

---


### Tavily Location Intelligence

3 address-specific web searches per listing (when enabled):

| # | Query | Targets | Purpose |
|---|-------|---------|---------|
| 1 | `"דיזנגוף 50" חיפה עסקאות נדלן שנמכרו דירות בבניין` | nadlan.gov.il, madlan.co.il | Past transactions in **this exact building** |
| 2 | `"דיזנגוף 50, חיפה" תמ"א 38 OR פינוי בינוי OR היתר בנייה` | General web | Is **this building** approved for urban renewal? |
| 3 | `רחוב דיזנגוף רמת חן חיפה פרויקט OR בנייה OR רכבת קלה` | General web | What's being built on **this street**? |

Each result includes the source domain (e.g., `(nadlan.gov.il)`) and Tavily's AI-generated summary.

**Cost**: ~3 queries × 5-15 listings = 15-45 searches per scan. Free tier (1,000/month) covers daily use.

---

### AI Scoring — 5-Criterion Weighted Framework

| # | Criterion | Weight | What It Evaluates |
|---|-----------|--------|-------------------|
| 1 | **מחיר מול השוק** | 30% | Price/sqm vs. city-specific reference ranges |
| 2 | **תשואה משכירות** | 20% | Estimated monthly rent → gross annual yield |
| 3 | **מאפיינים פיזיים** | 20% | Parking, elevator, balcony, mamad, renovation, floor |
| 4 | **מנוף למשא ומתן** | 15% | Private seller, price drops, days on market |
| 5 | **הערכת סיכונים** | 15% | Market trend, liquidity, maintenance, regulatory risk, comparable sales |

#### Price/sqm Reference Ranges (2025-2026)

| Area | Low | High |
|------|-----|------|
| Tel Aviv premium (Old North, Rothschild, Habima) | ₪50,000 | ₪65,000 |
| Tel Aviv good (Dizengoff, Basel, Frishman) | ₪42,000 | ₪52,000 |
| Tel Aviv periphery | ₪32,000 | ₪42,000 |
| Ramat Gan central | ₪28,000 | ₪38,000 |
| Haifa Carmel | ₪18,000 | ₪28,000 |
| Haifa other | ₪12,000 | ₪20,000 |

#### Score Interpretation

| Score | Meaning |
|-------|---------|
| 9-10 | 🔥 יוצא דופן — מחיר נמוך משמעותית, יסודות חזקים |
| 7-8 | ✅ הזדמנות טובה — מחיר הוגן, שכונה איכותית |
| 5-6 | ➖ ממוצע — מחיר שוק, ללא יתרון מיוחד |
| 3-4 | ⚠️ מתחת לממוצע — מחיר יתר או שכונה חלשה |
| 1-2 | ❌ גרוע — מחיר יתר משמעותי, דגלים אדומים |

#### AI Output Fields

| Field | Description |
|-------|-------------|
| `score` | 1-10 overall opportunity rating |
| `summary` | 1-2 sentence Hebrew assessment |
| `pros` / `cons` | Strengths and weaknesses in Hebrew |
| `value_assessment` | מציאה / מתחת לשוק / מחיר הוגן / מעט יקר / יקר / יקר מאוד |
| `estimated_market_value` | AI's estimate of fair market value (₪) |
| `estimated_monthly_rent` | Expected monthly rent (₪) |
| `estimated_yield_pct` | Gross annual yield (%) |
| `negotiation_room_pct` | Estimated discount achievable (%) |
| `risk_level` | נמוך / בינוני / גבוה |

#### What the AI receives

The AI prompt includes ALL of the following per listing:
- Listing data (address, price, rooms, floor, sqm, price/sqm)
- Amenities (elevator, parking, mamad, balcony, AC — from `inProperty`)
- Owner description (Hebrew free text)
- Agent/private seller flag
- Price drop information
- **Comparable sales** — actual nearby closed transactions with price/sqm
- **Location intelligence** — Tavily research on the building, street, and area

The entire prompt is in Hebrew. The AI is explicitly instructed to translate any English content from Tavily into Hebrew.

#### Heuristic Fallback

When no Anthropic API key is configured, the tool uses a heuristic scorer that mirrors the same 5 criteria with city-specific price ranges. Less nuanced but functional and free.


---

### Dashboard

Open [http://localhost:8081](http://localhost:8081)

#### UI Features
- **Score badges** — color-coded circles (🔥 orange 8+, green 6-7, blue 4-5, gray 1-3)
- **Value assessment badges** — מציאה (green) / מחיר הוגן (blue) / יקר (red)
- **Risk badges** — נמוך/בינוני/גבוה with color coding
- **Investment metrics** — estimated rent, yield %, negotiation room, market value
- **Pros/cons** — AI-generated in Hebrew
- **📊 עסקאות שנסגרו באזור** — collapsible comparable sales section per card
- **📡 מודיעין מיקום** — collapsible Tavily location intelligence with summary
- **City filter** — auto-generated buttons based on cities in data
- **Image gallery** — click any image to browse all photos

#### Filters & Sorting
- הכל / 🔥 הזדמנויות (8+) / 🆕 חדשות / 👤 פרטי / 📉 ירידת מחיר
- Sort by: ⭐ ציון / 💰 מחיר / 📐 מחיר למ"ר / 📈 תשואה
- City filter buttons (📍 תל אביב / 📍 חיפה / etc.)
- Free-text search across address, neighborhood, AI summary

#### Auto-refresh
Dashboard refreshes every 60 seconds. Active filters are preserved across refreshes.

---

## Configuration Reference

### Full `config.json` structure

```json
{
  "search": {
    "rooms_min": 2.5,              // minimum rooms
    "rooms_max": 4,                // maximum rooms
    "price_min": 1800000,          // minimum price (₪)
    "price_max": 4000000,          // maximum price (₪)
    "exclude_ground_floor": true,  // skip ground floor apartments
    "min_sqm": 55,                 // minimum apartment size
    "max_listing_age_days": 7      // remove listings older than N days
  },
  "cities": [
    {
      "name": "Tel Aviv",          // display name
      "city_code": "5000",         // Yad2 city code (from URL ?city=XXXX)
      "slug": "tel-aviv-area",     // Yad2 region slug (see table above)
      "filter_areas": true,        // true = keyword filter, false = all areas
      "area_keywords": [           // Hebrew/English keywords to match
        "צפון הישן", "רוטשילד", "dizengoff", ...
      ]
    }
  ],
  "ai": {
    "enabled": true,               // false = heuristic scoring only
    "anthropic_api_key": "",       // or use ANTHROPIC_API_KEY env var
    "model": "claude-haiku-4-5-20251001",
    "score_threshold": 6           // Telegram alert threshold
  },
  "tavily": {
    "enabled": true,               // false = skip web research
    "api_key": ""                  // or use TAVILY_API_KEY env var
  },
  "schedule": {
    "interval_hours": 6,           // scan frequency in continuous mode
    "delay_between_requests_sec": 3,
    "max_pages": 10                // max feed pages per city
  },
  "notifications": {
    "telegram_enabled": false,
    "telegram_bot_token": "",
    "telegram_chat_id": ""
  },
  "dashboard_port": 8081
}
```

---

## Adding a New City

1. Go to [yad2.co.il/realestate/forsale](https://www.yad2.co.il/realestate/forsale)
2. Select your city — note the URL: `yad2.co.il/realestate/forsale/{SLUG}?city={CODE}`
3. Add to `config.json` → `cities` array:

```json
{
    "name": "Herzliya",
    "city_code": "7400",
    "slug": "center-and-sharon",
    "filter_areas": true,
    "area_keywords": ["הרצליה פיתוח", "שבעת הכוכבים", "נוף ים"]
}
```

4. Reset and test:
```bash
python scraper.py --reset
python scraper.py --debug
```

---

## Telegram Notifications

Get alerts for hot opportunities (score ≥ threshold):

1. Create a bot via [@BotFather](https://t.me/botfather)
2. Get your chat ID via [@userinfobot](https://t.me/userinfobot)
3. Configure:

```json
"notifications": {
    "telegram_enabled": true,
    "telegram_bot_token": "123456:ABC-DEF...",
    "telegram_chat_id": "987654321"
}
```

---

## File Structure

```
├── scraper.py          # Main: scraping + enrichment + deals API + Tavily + AI
├── dashboard.html      # Responsive dark-themed RTL Hebrew dashboard
├── server.py           # HTTP server (JSON API + static files)
├── run.py              # Launcher (starts scraper + server together)
├── config.json         # All configuration
├── requirements.txt    # Python dependencies
├── apartments.db       # SQLite database (auto-created)
├── apartments.json     # JSON export for dashboard (auto-created)
└── scraper.log         # Log file (auto-created)
```

---

## Running Alongside the Rental Bot

The sale finder runs on port **8081**, the rental bot on **8080**:

```bash
# Terminal 1
cd rental-bot && python run.py     # → localhost:8080

# Terminal 2
cd sale-finder && python run.py    # → localhost:8081
```

---


## Legal Disclaimer

This tool is for **personal use only**. 

---

## License

Personal use. Not for redistribution or commercial use.
