"""Load Cook County's public records for our homes into the database.

Run it from the project folder, after load_homes.py:

    python load_county.py
    python load_county.py "104th Pl" Eastgate     (also prints what was stored for those addresses)
    python load_county.py --fresh                 (forget the saved answers and ask the county again)

What it does
    1. Looks up every home (not land) by address in the Cook County Assessor's open data.
    2. For each home that matches exactly one parcel, fetches the county's facts about it.
    3. Rebuilds the table home_county in data/homes.db.

It is safe to run again. Every answer from the county is saved in data/raw/county_answers.jsonl,
so a second run asks only for what is missing. If the county's service is busy and the run stops,
run it again and it carries on where it stopped.

Rules this file follows
    - The county fills gaps. It never replaces what the listing says.
    - A home is matched only when its street address, unit and zip code point to exactly one
      parcel. When in doubt it stays unmatched: a wrong match is worse than no match.
    - Privacy: the county's address data also holds owner and taxpayer names and mailing
      addresses. We never ask for those. Every request names the exact columns it wants.

Where the data comes from (all public, no key needed): https://datacatalog.cookcountyil.gov
    "Assessor - Parcel Addresses"                                        3723-97qp
    "Assessor - Single and Multi-Family Improvement Characteristics"     x54s-btds
    "Assessor - Residential Condominium Unit Characteristics"            3r7i-mrz4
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

HERE = Path(__file__).parent
DB_FILE = HERE / "data" / "homes.db"
ANSWERS_FILE = HERE / "data" / "raw" / "county_answers.jsonl"
API = os.environ.get("COUNTY_API", "https://datacatalog.cookcountyil.gov/resource")
ADDRESSES, HOUSES, CONDOS = "3723-97qp", "x54s-btds", "3r7i-mrz4"

PAUSE_SECONDS = 0.3                       # be polite to a free public service
RETRY_WAITS = [3, 8, 15]                  # seconds to wait before the 2nd, 3rd and 4th try
BUSY_CODES = {429, 500, 502, 503, 504}    # answers that mean "busy, try again", not "your question is wrong"

saved: dict[str, list[dict]] = {}         # answers we already have, by question
requests_made = 0
answered_from_saved = 0


class CountyError(Exception):
    """The county's service could not answer."""


# ---------------------------------------------------------------- talking to the county

def load_saved_answers() -> None:
    if ANSWERS_FILE.exists():
        for line in ANSWERS_FILE.read_text().splitlines():
            if line.strip():
                entry = json.loads(line)
                saved[entry["question"]] = entry["rows"]


def ask(dataset: str, select: str, where: str | None = None, limit: int = 5000, keep: bool = True) -> list[dict]:
    """One question to the county's data service. Returns a list of rows.

    Answers are saved to a file, so the same question is never sent twice.
    A free public service is sometimes busy. When it says so, wait and ask again, a few times.
    """
    global requests_made, answered_from_saved
    question = f"{dataset} | {select} | {where} | {limit}"
    if keep and question in saved:
        answered_from_saved += 1
        return saved[question]

    params = {"$select": select, "$limit": limit}
    if where:
        params["$where"] = where
    url = f"{API}/{dataset}.json?" + urllib.parse.urlencode(params, safe="$,()'*", quote_via=urllib.parse.quote)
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
                rows = json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:200]
            problem = f"error {error.code}"
            if error.code not in BUSY_CODES:
                raise CountyError(f"The county data service refused the question (error {error.code}): {detail}\n{url}")
            continue
        except (urllib.error.URLError, TimeoutError) as error:
            problem = f"no answer: {getattr(error, 'reason', error)}"
            continue
        if keep:
            saved[question] = rows
            ANSWERS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with ANSWERS_FILE.open("a") as file:
                file.write(json.dumps({"question": question, "rows": rows}) + "\n")
        return rows
    raise CountyError(f"The county data service is still not answering after {len(RETRY_WAITS) + 1} tries ({problem}).\n{url}")


# ---------------------------------------------------------------- matching a home to a parcel

def number(value) -> int | None:
    """The service sends numbers as text such as "1062.0". Turn them into whole numbers."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def clean(text: str) -> str:
    """Upper case, no punctuation, single spaces: '260 E. Chestnut St' -> '260 E CHESTNUT ST'."""
    return re.sub(r"\s+", " ", re.sub(r"[.,#]", " ", text or "").upper()).strip()


UNIT_WORD = r"(?:APT|APARTMENT|UNIT|STE|SUITE)"


def street_and_unit(home: sqlite3.Row) -> tuple[str, str]:
    """Split a listing's address into the street part and the unit, in the county's style."""
    raw = json.loads(home["raw_json"] or "{}")
    street, unit = raw.get("addressLine1"), raw.get("addressLine2")
    if not street:                                   # fall back to "street, unit, city, state zip"
        parts = [part.strip() for part in (home["address"] or "").split(",")]
        street = parts[0]
        unit = parts[1] if len(parts) >= 4 else None
    street, unit = clean(street), clean(unit or "")
    if not unit:                                     # "1535 W ESTES AVE APT G": the unit is stuck to the street
        stuck = re.match(rf"^(.*\S)\s+({UNIT_WORD}\s+\S+)$", street)
        if stuck:
            street, unit = stuck.group(1), stuck.group(2)
    unit = re.sub(rf"^{UNIT_WORD}\s*", "", unit)
    return street, unit.replace(" ", "")


def ways_to_write(street: str) -> list[str]:
    """Other ways the county writes the same street. A short list, each one checked by hand."""
    ways = [street]
    lettered = re.sub(r"\bAVE ([A-Z])$", r"AVENUE \1", street)          # "10414 S AVE F" is "10414 S AVENUE F"
    king = re.sub(r"\b(?:DR )?(?:MARTIN LUTHER |M L |ML )?KING (?:JR )?DR$", "DR MARTIN LUTHER KING DR", street)
    for other in (lettered, king):                                       # "7010 S KING DR" is "7010 S DR MARTIN LUTHER KING DR"
        if other not in ways:
            ways.append(other)
    return ways


def find_in_county(home: sqlite3.Row, year: int) -> dict:
    """Look one home up by address. Says how sure the match is: exact, building, unclear or none."""
    street, unit = street_and_unit(home)
    found = {"match": "none", "pin": None, "building": None, "county_address": None}
    if not street:
        return found
    here: list[tuple[str, str, str]] = []
    for way in ways_to_write(street):
        rows = ask(ADDRESSES, "pin,prop_address_full,prop_address_zipcode_1",
                   f"prop_address_full like '{way.replace(chr(39), chr(39) * 2)}%' AND year={year}")
        # Keep rows at exactly this street address (so "15 W 104TH PL" does not pick up "15 W 104TH PLACE"),
        # and in the same zip code (the county covers many towns that reuse street names).
        for row in rows:
            address = clean(row.get("prop_address_full", ""))
            same_zip = (row.get("prop_address_zipcode_1") or "")[:5] in ("", home["zip_code"] or "")
            if same_zip and (address == way or address.startswith(way + " ")):
                here.append((row["pin"], address[len(way):].strip().replace(" ", ""), address))
        if here:
            break
    if not here:
        return found

    buildings = {pin[:10] for pin, _, _ in here}
    wanted = [(pin, address) for pin, rest, address in here if not unit or rest == unit]
    pins = sorted({pin for pin, _ in wanted})
    if len(pins) == 1:
        found.update(match="exact", pin=pins[0], building=pins[0][:10], county_address=wanted[0][1])
    elif len(buildings) == 1:
        # We found the building but not the one unit (or the listing gave no unit).
        found.update(match="building", building=next(iter(buildings)))
    else:
        found["match"] = "unclear"
    return found


def latest_rows(dataset: str, select: str, column: str, values: list[str], year: int) -> dict[str, dict]:
    """The most recent row for each pin (or building), asked for in groups of 40.

    A parcel can hold more than one building, and then it has one row per building ("card").
    We always take the first building, so the same run gives the same answer every time.
    """
    def order(row: dict) -> tuple:
        return (-(number(row.get("year")) or 0), number(row.get("card")) or 0, row.get("pin", ""))

    best: dict[str, dict] = {}
    for start in range(0, len(values), 40):
        group = "(" + ",".join(f"'{value}'" for value in values[start:start + 40]) + ")"
        for row in ask(dataset, select, f"{column} in{group} AND year>={year - 1}", limit=50000):
            key = row[column]
            if key not in best or order(row) < order(best[key]):
                best[key] = row
    return best


# ---------------------------------------------------------------- turning county rows into facts

def garage_spaces(text: str | None) -> float | None:
    """'2.5 cars' -> 2.5, '0 cars' -> 0 (no garage). Anything without a number -> unknown."""
    found = re.match(r"\s*(\d+(?:\.\d+)?)", text or "")
    return float(found.group(1)) if found else None


def central_air(text: str | None) -> int | None:
    """'Central A/C' -> 1, 'No Central A/C' -> 0, anything else -> unknown."""
    if not text or "central" not in text.lower():
        return None
    return 0 if text.lower().startswith("no") else 1


COLUMNS = ["home_id", "match", "pin", "county_address", "tax_year", "year_built", "building_sqft", "land_sqft",
           "bedrooms", "full_baths", "half_baths", "garage", "garage_spaces", "basement", "central_air",
           "units_in_building", "buildings_on_parcel"]


def facts_for(home_id: str, found: dict, houses: dict, condos: dict, condo_buildings: dict) -> dict | None:
    """One row for the home_county table, or None if the county told us nothing."""
    facts = dict.fromkeys(COLUMNS)
    facts.update(home_id=home_id, match=found["match"], pin=found["pin"], county_address=found["county_address"])
    pin, row = found["pin"], None
    if pin in houses:
        row = houses[pin]
        facts.update(year_built=number(row.get("char_yrblt")), building_sqft=number(row.get("char_bldg_sf")),
                     land_sqft=number(row.get("char_land_sf")), bedrooms=number(row.get("char_beds")),
                     full_baths=number(row.get("char_fbath")), half_baths=number(row.get("char_hbath")),
                     garage=row.get("char_gar1_size"), garage_spaces=garage_spaces(row.get("char_gar1_size")),
                     basement=row.get("char_bsmt"), central_air=central_air(row.get("char_air")),
                     buildings_on_parcel=number(row.get("pin_num_cards")))
    elif pin in condos or found["building"] in condo_buildings:
        row = condos.get(pin) or condo_buildings[found["building"]]
        facts["year_built"] = number(row.get("char_yrblt"))
        parcels, other = number(row.get("char_building_pins")), number(row.get("char_building_non_units"))
        if parcels is not None:
            facts["units_in_building"] = parcels - (other or 0)     # leave out parking spaces and storage
        if pin in condos:                                           # only when we matched the unit itself
            facts.update(building_sqft=number(row.get("char_unit_sf")), bedrooms=number(row.get("char_bedrooms")))
    if row is None:
        return None
    facts["tax_year"] = number(row.get("year"))
    return facts


# ---------------------------------------------------------------- the run

def main() -> None:
    words = [word for word in sys.argv[1:] if word != "--fresh"]
    if not DB_FILE.exists():
        sys.exit(f"{DB_FILE} is missing. Run load_homes.py first.")
    if "--fresh" in sys.argv[1:] and ANSWERS_FILE.exists():
        ANSWERS_FILE.unlink()
    load_saved_answers()

    db = sqlite3.connect(DB_FILE)
    db.row_factory = sqlite3.Row
    homes = db.execute("SELECT * FROM homes WHERE property_type != 'Land' ORDER BY property_type, id").fetchall()
    if not homes:
        sys.exit("No homes found in the database.")

    try:
        year = number(ask(ADDRESSES, "max(year) as latest", keep=False)[0]["latest"])
    except CountyError as error:
        sys.exit(f"{error}\n\nNothing was changed. Try again in a few minutes.")
    print(f"County records: {len(homes)} homes to look up, county tax year {year}")
    print(f"{len(saved)} answers are already saved from earlier runs.\n")

    found: dict[str, dict] = {}
    no_answer = in_a_row = 0
    for count, home in enumerate(homes, start=1):
        try:
            found[home["id"]] = find_in_county(home, year)
            in_a_row = 0
        except CountyError as error:
            no_answer += 1
            in_a_row += 1
            if in_a_row == 3:      # three homes in a row: the service is down, so stop asking
                sys.exit(f"\n{error}\n\nThe county's service stopped answering, so the database was not changed.\n"
                         f"Nothing is lost: {len(saved)} answers are saved. Run the same command again later.")
        if count % 50 == 0 or count == len(homes):
            print(f"  looked up {count} of {len(homes)} homes")

    pins = sorted({match["pin"] for match in found.values() if match["pin"]})
    buildings = sorted({match["building"] for match in found.values() if match["match"] == "building"})
    try:
        houses = latest_rows(HOUSES, "pin,year,card,pin_num_cards,class,char_yrblt,char_bldg_sf,char_land_sf,char_beds,"
                                     "char_fbath,char_hbath,char_gar1_size,char_bsmt,char_air", "pin", pins, year)
        condos = latest_rows(CONDOS, "pin,pin10,year,card,char_yrblt,char_unit_sf,char_bedrooms,char_building_pins,"
                                     "char_building_non_units", "pin", pins, year)
        # For homes where we only found the building, any unit's row tells us when the building went up.
        condo_buildings = latest_rows(CONDOS, "pin10,pin,year,char_yrblt,char_building_pins,char_building_non_units",
                                      "pin10", buildings, year)
    except CountyError as error:
        sys.exit(f"\n{error}\n\nThe county's service stopped answering, so the database was not changed.\n"
                 f"Nothing is lost: {len(saved)} answers are saved. Run the same command again later.")

    rows = [facts for home in homes if home["id"] in found
            and (facts := facts_for(home["id"], found[home["id"]], houses, condos, condo_buildings))]
    db.execute("DROP TABLE IF EXISTS home_county")
    db.execute("CREATE TABLE home_county (home_id TEXT PRIMARY KEY, match TEXT, pin TEXT, county_address TEXT, "
               "tax_year INTEGER, year_built INTEGER, building_sqft INTEGER, land_sqft INTEGER, bedrooms INTEGER, "
               "full_baths INTEGER, half_baths INTEGER, garage TEXT, garage_spaces REAL, basement TEXT, "
               "central_air INTEGER, units_in_building INTEGER, buildings_on_parcel INTEGER)")
    db.executemany(f"INSERT INTO home_county VALUES ({','.join('?' * len(COLUMNS))})",
                   [[facts[column] for column in COLUMNS] for facts in rows])
    db.commit()

    # ------------------------------------------------------------ report
    print(f"\n{'Type':<15} {'Homes':>5} {'Exact':>6} {'Building':>9} {'No match':>9}")
    for kind in sorted({home["property_type"] for home in homes}):
        matches = [found[home["id"]]["match"] for home in homes if home["property_type"] == kind and home["id"] in found]
        total = sum(1 for home in homes if home["property_type"] == kind)
        print(f"{kind:<15} {total:>5} {matches.count('exact'):>6} {matches.count('building'):>9} "
              f"{total - matches.count('exact') - matches.count('building'):>9}")

    def count(where: str) -> int:
        return db.execute("SELECT COUNT(*) FROM homes h LEFT JOIN home_county c ON c.home_id = h.id "
                          f"WHERE h.property_type != 'Land' AND {where}").fetchone()[0]

    no_size = count("h.square_footage IS NULL")
    size_filled = count("h.square_footage IS NULL AND c.building_sqft IS NOT NULL")
    no_year = count("h.year_built IS NULL")
    year_filled = count("h.year_built IS NULL AND c.year_built IS NOT NULL")
    with_garage = count("c.garage_spaces > 0")
    with_basement = count("c.basement IN ('Full', 'Partial')")
    with_air = count("c.central_air = 1")
    print(f"\nStored county facts for {len(rows)} homes in the table home_county.")
    print(f"  Listing has no size:        {no_size}  -> county has one for {size_filled}")
    print(f"  Listing has no year built:  {no_year}  -> county has one for {year_filled}")
    print(f"  Garage known:               {count('c.garage_spaces IS NOT NULL')}  (with a garage: {with_garage})")
    print(f"  Basement known:             {count('c.basement IS NOT NULL')}  (full or partial: {with_basement})")
    print(f"  Central air known:          {count('c.central_air IS NOT NULL')}  (with central air: {with_air})")
    print(f"  More than one building on the parcel: {count('c.buildings_on_parcel > 1')}  (facts are for the first building)")
    if no_answer:
        print(f"  Homes with no answer from the county: {no_answer}. Run the same command again to fill them in.")
    print(f"  Requests made: {requests_made}  (answered from saved copies: {answered_from_saved})")

    for word in words:
        for home in db.execute("SELECT h.id, h.address, h.property_type, c.* FROM homes h LEFT JOIN home_county c ON c.home_id = h.id "
                               "WHERE h.property_type != 'Land' AND h.address LIKE ? ORDER BY h.id LIMIT 3", (f"%{word}%",)):
            print(f"\n{home['address']}  ({home['property_type']})")
            if home["home_id"] is None:
                print(f"    no county facts stored (match: {found.get(home['id'], {}).get('match', 'no answer')})")
                continue
            for column in COLUMNS[1:]:
                if home[column] is not None:
                    print(f"    {column:<20} {home[column]}")


if __name__ == "__main__":
    main()