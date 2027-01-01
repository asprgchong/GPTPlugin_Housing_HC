"""A small experiment: can Cook County's public records fill the gaps in our listings?

Run it from the project folder:

    python try_county.py                      (looks up about 30 homes: up to 10 of each type)
    python try_county.py 5                    (up to 5 of each type)
    python try_county.py 5 Chestnut Eastgate  (the same, plus homes whose address contains those words)

It changes nothing. It reads homes from data/homes.db, looks each one up by address in the
Cook County Assessor's open data, and prints what the county has next to what the listing has.

Where the data comes from (all public, no key needed):
    https://datacatalog.cookcountyil.gov   "Assessor - Parcel Addresses"                 3723-97qp
                                           "Assessor - Single and Multi-Family
                                            Improvement Characteristics"                 x54s-btds
                                           "Assessor - Residential Condominium
                                            Unit Characteristics"                        3r7i-mrz4

Privacy: the address data also holds owner and taxpayer names and mailing addresses.
We never ask for those. Every request names the exact columns it wants.
"""

import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DB_FILE = Path(__file__).parent / "data" / "homes.db"
API = os.environ.get("COUNTY_API", "https://datacatalog.cookcountyil.gov/resource")
ADDRESSES, HOUSES, CONDOS = "3723-97qp", "x54s-btds", "3r7i-mrz4"
TYPES = ["Single Family", "Condo", "Multi-Family", "Townhouse"]
PAUSE_SECONDS = 0.3     # be polite to a free public service
RETRY_WAITS = [3, 8, 15]                  # seconds to wait before the 2nd, 3rd and 4th try
BUSY_CODES = {429, 500, 502, 503, 504}    # answers that mean "busy, try again", not "your question is wrong"

requests_made = 0


class CountyError(Exception):
    """The county's service could not answer. Carries the address we asked, for checking in a browser."""

    def __init__(self, message: str, url: str):
        super().__init__(message)
        self.url = url


def ask(dataset: str, select: str, where: str | None = None, limit: int = 1000) -> list[dict]:
    """One question to the county's data service. Returns a list of rows.

    A free public service is sometimes busy. When it says so, wait and ask again, a few times.
    """
    global requests_made
    question = {"$select": select, "$limit": limit}
    if where:
        question["$where"] = where
    url = f"{API}/{dataset}.json?" + urllib.parse.urlencode(question, safe="$,()'*", quote_via=urllib.parse.quote)
    request = urllib.request.Request(url, headers={"User-Agent": "house-plugin take-home (county records lookup)"})
    problem = ""
    for attempt, wait in enumerate([0] + RETRY_WAITS, start=1):
        if wait:
            print(f"    The county service is busy ({problem}). Waiting {wait} seconds, then try {attempt} of {len(RETRY_WAITS) + 1}.")
            time.sleep(wait)
        time.sleep(PAUSE_SECONDS)
        requests_made += 1
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:200]
            problem = f"error {error.code}"
            if error.code not in BUSY_CODES:
                raise CountyError(f"The county data service refused the question (error {error.code}): {detail}", url)
        except (urllib.error.URLError, TimeoutError) as error:
            problem = f"no answer: {getattr(error, 'reason', error)}"
    raise CountyError(f"The county data service is still not answering after {len(RETRY_WAITS) + 1} tries ({problem}).", url)


def give_up(error: CountyError) -> None:
    sys.exit(f"\n{error}\n\nTo check whether the service is up, open this address in your browser.\n"
             f"Rows of text mean it is up; an error page means it is down and we try again later.\n\n{error.url}")


def number(value) -> int | None:
    """The service sends numbers as text such as "1062.0". Turn them into whole numbers."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def clean(text: str) -> str:
    """Upper case, no punctuation, single spaces: '260 E. Chestnut St' -> '260 E CHESTNUT ST'."""
    return re.sub(r"\s+", " ", re.sub(r"[.,#]", " ", text or "").upper()).strip()


def street_and_unit(home: sqlite3.Row) -> tuple[str, str]:
    """Split a listing's address into the street part and the unit, in the county's style."""
    raw = json.loads(home["raw_json"] or "{}")
    street, unit = raw.get("addressLine1"), raw.get("addressLine2")
    if not street:                                   # fall back to "street, unit, city, state zip"
        parts = [part.strip() for part in (home["address"] or "").split(",")]
        street = parts[0]
        unit = parts[1] if len(parts) >= 4 else None
    unit = re.sub(r"^(APT|APARTMENT|UNIT|STE|SUITE)\s*", "", clean(unit or ""))
    return clean(street), unit.replace(" ", "")


def find_in_county(home: sqlite3.Row, year: int) -> dict:
    """Look one home up by address. Says how sure the match is."""
    street, unit = street_and_unit(home)
    found = {"street": street, "unit": unit, "match": "none", "pins": [], "building": None}
    if not street:
        return found
    try:
        rows = ask(ADDRESSES, "pin,prop_address_full,prop_address_zipcode_1",
                   f"prop_address_full like '{street.replace(chr(39), chr(39) * 2)}%' AND year={year}")
    except CountyError as error:
        found.update(match="failed", error=error)
        return found
    # Keep rows at exactly this street address (so "15 W 104TH PL" does not pick up "15 W 104TH PLACE"),
    # and in the same zip code (the county covers many towns that reuse street names).
    here = []
    for row in rows:
        address = clean(row.get("prop_address_full", ""))
        same_zip = (row.get("prop_address_zipcode_1") or "")[:5] in ("", home["zip_code"] or "")
        if same_zip and (address == street or address.startswith(street + " ")):
            here.append((row["pin"], address[len(street):].strip().replace(" ", "")))
    if not here:
        return found

    buildings = {pin[:10] for pin, _ in here}
    if unit:
        pins = sorted({pin for pin, rest in here if rest == unit})
    else:
        pins = sorted({pin for pin, _ in here})
    if len(pins) == 1:
        found.update(match="exact", pins=pins, building=pins[0][:10])
    elif len(buildings) == 1:
        # We found the building but not the one unit (or the listing gave no unit).
        found.update(match="building", building=next(iter(buildings)))
    else:
        found["match"] = "unclear"
    return found


def in_list(values: list[str]) -> str:
    return "(" + ",".join(f"'{value}'" for value in values) + ")"


def latest_rows(dataset: str, select: str, column: str, values: list[str], year: int) -> dict[str, dict]:
    """The most recent row for each pin (or building), asked for in groups of 40."""
    best: dict[str, dict] = {}
    for start in range(0, len(values), 40):
        group = values[start:start + 40]
        for row in ask(dataset, select, f"{column} in{in_list(group)} AND year>={year - 1}", limit=50000):
            key = row[column]
            if key not in best or number(row.get("year")) > number(best[key].get("year")):
                best[key] = row
    return best


def describe(size, built, beds) -> str:
    parts = [f"{size:,} sqft" if size else "no size", f"built {built}" if built else "no year", f"{beds:g} bd" if beds else "no beds"]
    return ", ".join(parts)


def main() -> None:
    per_type = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    if not DB_FILE.exists():
        sys.exit(f"{DB_FILE} is missing. Run load_homes.py first.")
    db = sqlite3.connect(DB_FILE)
    db.row_factory = sqlite3.Row

    # For each type, take homes with no size listed first, then homes that have one (so we can compare).
    homes = []
    for kind in TYPES:
        half = per_type // 2
        missing = db.execute("SELECT * FROM homes WHERE property_type = ? AND square_footage IS NULL ORDER BY id LIMIT ?",
                             (kind, half)).fetchall()
        listed = db.execute("SELECT * FROM homes WHERE property_type = ? AND square_footage IS NOT NULL ORDER BY id LIMIT ?",
                            (kind, per_type - len(missing))).fetchall()
        homes += missing + listed
    # Also look up any homes the user named, so there are known answers to check against.
    for word in sys.argv[2:]:
        named = db.execute("SELECT * FROM homes WHERE property_type != 'Land' AND address LIKE ? ORDER BY id LIMIT 3",
                           (f"%{word}%",)).fetchall()
        homes = named + homes
    seen: set[str] = set()
    homes = [home for home in homes if not (home["id"] in seen or seen.add(home["id"]))]
    if not homes:
        sys.exit("No homes found in the database.")

    try:
        year = number(ask(ADDRESSES, "max(year) as latest")[0]["latest"])
    except CountyError as error:
        give_up(error)
    print(f"County records experiment: {len(homes)} homes, county tax year {year}")
    print("Looking up each address. This takes about a minute.\n")

    found = {}
    failed_in_a_row = 0
    for home in homes:
        match = found[home["id"]] = find_in_county(home, year)
        failed_in_a_row = failed_in_a_row + 1 if match["match"] == "failed" else 0
        if failed_in_a_row == 3:      # three homes in a row: the service is down, so stop asking
            give_up(match["error"])
    exact_pins = [pin for match in found.values() for pin in match["pins"]]
    buildings = sorted({match["building"] for match in found.values() if match["building"]})

    try:
        houses = latest_rows(HOUSES, "pin,year,class,char_yrblt,char_bldg_sf,char_land_sf,char_beds,char_fbath,"
                                     "char_hbath,char_gar1_size,char_bsmt,char_air", "pin", exact_pins, year) if exact_pins else {}
        condos = latest_rows(CONDOS, "pin,pin10,year,char_yrblt,char_unit_sf,char_bedrooms,char_building_pins,"
                                     "char_building_non_units", "pin", exact_pins, year) if exact_pins else {}
        # For homes where we only found the building, any unit's row tells us when the building went up.
        condo_buildings = latest_rows(CONDOS, "pin10,year,char_yrblt,char_building_pins,char_building_non_units",
                                      "pin10", buildings, year) if buildings else {}
    except CountyError as error:
        give_up(error)

    tally = {"exact": 0, "building": 0, "unclear": 0, "none": 0, "failed": 0}
    size_gap = size_filled = year_gap = year_filled = both = close = 0
    extras = 0
    print(f"{'Address':<40} {'Type':<14} {'Match':<9} {'County says':<36} Listing says")
    for home in homes:
        match = found[home["id"]]
        tally[match["match"]] += 1
        short = (home["address"] or "").split(", Chicago")[0][:39]
        if match["match"] == "failed":      # the service never answered for this one: leave it out of the counts
            print(f"{short:<40} {home['property_type']:<14} {'failed':<9} (no answer from the county service)")
            continue
        size = built = beds = None
        note = ""
        pin = match["pins"][0] if match["pins"] else None
        if pin in houses:
            row = houses[pin]
            size, built, beds = number(row.get("char_bldg_sf")), number(row.get("char_yrblt")), number(row.get("char_beds"))
            details = [row.get("char_gar1_size"), row.get("char_bsmt"), row.get("char_air")]
            if any(details):
                extras += 1
                note = "  + garage: {}, basement: {}, air: {}".format(*[detail or "?" for detail in details])
        elif pin in condos:
            row = condos[pin]
            size, built, beds = number(row.get("char_unit_sf")), number(row.get("char_yrblt")), number(row.get("char_bedrooms"))
        elif match["building"] in condo_buildings:
            built = number(condo_buildings[match["building"]].get("char_yrblt"))

        if home["square_footage"] is None:
            size_gap += 1
            size_filled += bool(size)
        elif size:
            both += 1
            close += abs(size - home["square_footage"]) <= 0.10 * home["square_footage"]
        if home["year_built"] is None:
            year_gap += 1
            year_filled += bool(built)

        county = describe(size, built, beds) if match["match"] in ("exact", "building") else f"(looked for {match['street']})"
        listing = describe(home["square_footage"], home["year_built"], home["bedrooms"])
        print(f"{short:<40} {home['property_type']:<14} {match['match']:<9} {county:<36} {listing}{note}")

    print("\nSummary")
    answered = len(homes) - tally["failed"]
    print(f"  Found the exact home:        {tally['exact']} of {answered}")
    print(f"  Found the building only:     {tally['building']}")
    print(f"  Not found or unclear:        {tally['none'] + tally['unclear']}")
    print(f"  Listing has no size:         {size_gap}  -> county has one for {size_filled}")
    print(f"  Listing has no year built:   {year_gap}  -> county has one for {year_filled}")
    print(f"  Both give a size:            {both}  -> within 10% of each other: {close}")
    print(f"  Homes with garage, basement or air details from the county: {extras}")
    if tally["failed"]:
        print(f"  Lookups with no answer:      {tally['failed']}  (left out of every count above; run again later to fill them in)")
    print(f"  Requests made: {requests_made}")


if __name__ == "__main__":
    main()