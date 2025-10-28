# main.py
import os
import io
import random
import requests
from datetime import datetime, timezone
from typing import List, Optional
import uvicorn

from fastapi import FastAPI, Depends, HTTPException, Query, Path
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from PIL import Image, ImageDraw, ImageFont

from database import SessionLocal, engine
from models import Base, Country, Metadata
from schemas import CountryOut, StatusOut, ErrorResponse

# Ensure DB tables exist
Base.metadata.create_all(bind=engine)

app = FastAPI(title="Country Currency & Exchange API")

# Config (use .env in production; here we assume DB details are in database.py)
CACHE_DIR = os.getenv("CACHE_DIR", "cache")
SUMMARY_IMAGE_PATH = os.path.join(CACHE_DIR, "summary.png")
COUNTRIES_API = "https://restcountries.com/v2/all?fields=name,capital,region,population,flag,currencies"
RATES_API = "https://open.er-api.com/v6/latest/USD"
REQUESTS_TIMEOUT = 60 # seconds

# Dependency
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ---------- Helpers ----------
def fetch_countries_external():
    try:
        r = requests.get(COUNTRIES_API, timeout=REQUESTS_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        raise RuntimeError(f"Could not fetch countries: {e}")

def fetch_rates_external():
    try:
        r = requests.get(RATES_API, timeout=REQUESTS_TIMEOUT)
        r.raise_for_status()
        data = r.json()
        rates = data.get("rates")
        if rates is None:
            raise RuntimeError("Rates response missing 'rates' field")
        return rates
    except Exception as e:
        raise RuntimeError(f"Could not fetch exchange rates: {e}")

def generate_estimated_gdp(population: int, exchange_rate: Optional[float]) -> float:
    if not exchange_rate or exchange_rate == 0:
        return 0.0
    multiplier = random.randint(1000, 2000)
    return (population * multiplier) / exchange_rate

def upsert_country_row(db: Session, rec: dict, rates: dict, now_ts: datetime):
    """
    rec: dict for a single country from restcountries API.
    rates: mapping currency_code -> rate
    now_ts: current refresh timestamp (UTC)
    """
    # extract fields with fallbacks
    name = rec.get("name")
    if not name:
        return None
    population = rec.get("population") or 0
    capital = rec.get("capital")
    region = rec.get("region")
    flag = rec.get("flag")
    # currencies is a list; take first if exists
    currency_code = None
    currencies_list = rec.get("currencies") or []
    if isinstance(currencies_list, list) and len(currencies_list) > 0:
        first = currencies_list[0]
        if isinstance(first, dict):
            currency_code = first.get("code")
    # currency_code may be None

    exchange_rate = None
    estimated_gdp = 0.0
    if currency_code:
        # match code exactly
        rate = rates.get(currency_code)
        if rate is None:
            # try upper-case lookup just in case
            rate = rates.get(currency_code.upper())
        if rate is not None:
            exchange_rate = float(rate)
            estimated_gdp = generate_estimated_gdp(population, exchange_rate)
        else:
            exchange_rate = None
            estimated_gdp = 0.0
    else:
        exchange_rate = None
        estimated_gdp = 0.0

    # case-insensitive name match
    existing = db.query(Country).filter(func.lower(Country.name) == name.lower()).one_or_none()
    if existing:
        existing.capital = capital
        existing.region = region
        existing.population = population
        existing.currency_code = currency_code
        existing.exchange_rate = exchange_rate
        existing.estimated_gdp = estimated_gdp
        existing.flag_url = flag
        existing.last_refreshed_at = now_ts
        db.add(existing)
        return existing
    else:
        new = Country(
            name=name,
            capital=capital,
            region=region,
            population=population,
            currency_code=currency_code,
            exchange_rate=exchange_rate,
            estimated_gdp=estimated_gdp,
            flag_url=flag,
            last_refreshed_at=now_ts
        )
        db.add(new)
        return new

def set_global_last_refreshed(db: Session, now_iso: str):
    """
    store in Metadata key 'last_refreshed_at'
    """
    key = "last_refreshed_at"
    meta = db.query(Metadata).filter(Metadata.key == key).one_or_none()
    if meta:
        meta.value = now_iso
        db.add(meta)
    else:
        meta = Metadata(key=key, value=now_iso)
        db.add(meta)
    db.flush()

def get_global_last_refreshed(db: Session) -> Optional[str]:
    meta = db.query(Metadata).filter(Metadata.key == "last_refreshed_at").one_or_none()
    return meta.value if meta else None

def generate_summary_image(db: Session, now_iso: str):
    os.makedirs(CACHE_DIR, exist_ok=True)
    total = db.query(func.count(Country.id)).scalar() or 0
    top5 = db.query(Country).order_by(Country.estimated_gdp.desc()).limit(5).all()

    # Create image (simple)
    width, height = 900, 400
    img = Image.new("RGB", (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)

    # Try to load a TTF
    try:
        font_title = ImageFont.truetype("DejaVuSans-Bold.ttf", 28)
        font_body = ImageFont.truetype("DejaVuSans.ttf", 18)
    except Exception:
        font_title = ImageFont.load_default()
        font_body = ImageFont.load_default()

    draw.text((20, 20), "Countries Summary", font=font_title, fill=(0, 0, 0))
    draw.text((20, 60), f"Total countries cached: {int(total)}", font=font_body, fill=(0, 0, 0))
    draw.text((20, 90), f"Last refresh: {now_iso}", font=font_body, fill=(0, 0, 0))
    draw.text((20, 130), "Top 5 countries by estimated_gdp:", font=font_body, fill=(0, 0, 0))
    y = 160
    for i, c in enumerate(top5, start=1):
        line = f"{i}. {c.name} — {c.currency_code or 'N/A'} — est_gdp: {c.estimated_gdp:,.2f}"
        draw.text((30, y), line, font=font_body, fill=(0, 0, 0))
        y += 26

    img.save(SUMMARY_IMAGE_PATH)

# ---------- API endpoints ----------
@app.post("/countries/refresh")
def refresh_countries(db: Session = Depends(get_db)):
    """
    Fetch countries and rates, then upsert into DB. If external fetch fails, return 503 and do nothing.
    """
    # Fetch external APIs first
    try:
        external_countries = fetch_countries_external()
    except RuntimeError as e:
        return JSONResponse(status_code=503, content={"error": "External data source unavailable", "details": str(e)})

    try:
        rates = fetch_rates_external()
    except RuntimeError as e:
        return JSONResponse(status_code=503, content={"error": "External data source unavailable", "details": str(e)})

    # At this point, both external calls succeeded. We'll upsert in DB.
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    processed = 0
    try:
        # Do operations inside a transaction — if something fails during DB operations we can rollback.
        for entry in external_countries:
            upsert_country_row(db, entry, rates, now_dt)
            processed += 1
        # update global metadata
        set_global_last_refreshed(db, now_iso)
        db.commit()

        # generate image and save
        try:
            generate_summary_image(db, now_iso)
        except Exception as e:
            # image generation failure shouldn't break overall refresh, but log it
            print("Warning: failed to generate image:", e)

        return {"message": "Refreshed", "countries_processed": processed, "last_refreshed_at": now_iso}
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": "Internal server error", "details": str(e)})

@app.get("/countries", response_model=List[CountryOut])
def get_countries(
    region: Optional[str] = Query(None),
    currency: Optional[str] = Query(None),
    sort: Optional[str] = Query(None, description="gdp_desc or gdp_asc"),
    db: Session = Depends(get_db)
):
    q = db.query(Country)
    if region:
        q = q.filter(Country.region == region)
    if currency:
        q = q.filter(Country.currency_code == currency.upper())

    if sort == "gdp_desc":
        q = q.order_by(Country.estimated_gdp.desc())
    elif sort == "gdp_asc":
        q = q.order_by(Country.estimated_gdp.asc())
    else:
        q = q.order_by(Country.name.asc())

    results = q.all()
    return results


@app.get("/countries/image")
def get_summary_image():
    print("SUMMARY_IMAGE_PATH =>" ,SUMMARY_IMAGE_PATH)
    if not os.path.exists(SUMMARY_IMAGE_PATH):
        return JSONResponse(status_code=404, content={"error": "Summary image not found"})
    return FileResponse(SUMMARY_IMAGE_PATH, media_type="image/png")

@app.get("/countries/{name}", response_model=CountryOut)
def get_country(name: str = Path(..., description="Country name"), db: Session = Depends(get_db)):
    c = db.query(Country).filter(func.lower(Country.name) == name.lower()).one_or_none()
    if not c:
        return JSONResponse(status_code=404, content={"error": "Country not found"})
    return c



@app.delete("/countries/{name}")
def delete_country(name: str, db: Session = Depends(get_db)):
    c = db.query(Country).filter(func.lower(Country.name) == name.lower()).one_or_none()
    if not c:
        return JSONResponse(status_code=404, content={"error": "Country not found"})
    db.delete(c)
    db.commit()
    return JSONResponse(status_code=200, content={"message": "Deleted"})

@app.get("/status", response_model=StatusOut)
def status(db: Session = Depends(get_db)):
    total = db.query(func.count(Country.id)).scalar() or 0
    last = get_global_last_refreshed(db)
    # convert to datetime if present
    last_dt = None
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
        except Exception:
            last_dt = None
    return {"total_countries": int(total), "last_refreshed_at": last_dt}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))  # Use Railway’s port if available
    uvicorn.run("main:app", host="0.0.0.0",port=port)