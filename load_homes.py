import json
import sqlite3
import sys
from pathlib import Path

RAW_DIR = Path("data/raw")
DB_FILE = Path("data/homes.db")

COLUMNS = {
    "id": ("TEXT PRIMARY KEY", "id"),
    "address": ("TEXT", "formattedAddress"),
    "city": ("TEXT", "city"),
    "state": ("TEXT", "state"),
    "zip_code": ("TEXT", "zipCode"),
    "county": ("TEXT", "county"),
    "latitude": ("REAL", "latitude"),
    "longitude": ("REAL", "longitude"),
    "property_type": ("TEXT", "propertyType"),
    "bedrooms": ("REAL", "bedrooms"),
    "bathrooms": ("REAL", "bathrooms"),
    "square_footage": ("INTEGER", "squareFootage"),
    "lot_size": ("INTEGER", "lotSize"),
    "year_built": ("INTEGER", "yearBuilt"),
    "hoa_fee": ("REAL", "hoa.fee"),
    "price": ("INTEGER", "price"),
    "status": ("TEXT", "status"),
    "listing_type": ("TEXT", "listingType"),
    "listed_date": ("TEXT", "listedDate"),
    "days_on_market": ("INTEGER", "daysOnMarket"),
    "listing_office": ("TEXT", "listingOffice.name"),
}

def pick(home: dict, path: str):
    """Follow a dotted path into a home. Returns None if any part is missing."""
    value = home
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value

def main() -> None:
    files = sorted(RAW_DIR.glob("sale_*.json"))
    if not files:
        sys.exit("No downloaded files found in data/raw/. Run fetch_homes.py first.")

    db = sqlite3.connect(DB_FILE)
    column_sql = ", ".join(f"{name} {kind}" for name, (kind, _) in COLUMNS.items())
    db.execute(f"CREATE TABLE IF NOT EXISTS homes ({column_sql}, raw_json TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS homes_place ON homes (state, city)")
    db.execute("CREATE INDEX IF NOT EXISTS homes_price ON homes (price)")

    names = list(COLUMNS) + ["raw_json"]
    insert_sql = (f"INSERT OR REPLACE INTO homes ({', '.join(names)}) "
                  f"VALUES ({', '.join('?' for _ in names)})")

    for file in files:
        homes = json.loads(file.read_text())
        rows = [
            [pick(home, path) for _, path in COLUMNS.values()] + [json.dumps(home)]
            for home in homes
            if home.get("id")
        ]
        db.executemany(insert_sql, rows)
        print(f"{file.name}: {len(rows)} homes")
    db.commit()

    total = db.execute("SELECT COUNT(*) FROM homes").fetchone()[0]
    low, high = db.execute("SELECT MIN(price), MAX(price) FROM homes").fetchone()
    print(f"\nDatabase {DB_FILE} now holds {total} homes")
    print(f"Price range: ${low:,} to ${high:,}" if low is not None else "No prices found")

    print("\nHomes by type:")
    for kind, count in db.execute(
        "SELECT COALESCE(property_type, 'unknown'), COUNT(*) FROM homes GROUP BY 1 ORDER BY 2 DESC"
    ):
        print(f"  {kind}: {count}")

    print("\nHomes missing each value (real data has gaps):")
    for name in ["price", "bedrooms", "bathrooms", "square_footage", "lot_size",
                 "year_built", "hoa_fee", "latitude"]:
        missing = db.execute(f"SELECT COUNT(*) FROM homes WHERE {name} IS NULL").fetchone()[0]
        print(f"  {name}: {missing}")

    print("\nThree cheapest homes with 3 or more bedrooms:")
    for address, price, beds, baths in db.execute(
        "SELECT address, price, bedrooms, bathrooms FROM homes "
        "WHERE bedrooms >= 3 AND price IS NOT NULL ORDER BY price LIMIT 3"
    ):
        print(f"  {address} | ${price:,} | {beds:g} bd | {baths if baths is None else format(baths, 'g')} ba")
    db.close()


if __name__ == "__main__":
    main()