"""A tiny made-up city for the tests: eight homes, three transit stops, six county records.

Every address is fake. Each test reads its expected answer straight off the tables below,
so when a test fails you can check the arithmetic by eye. No API key, no downloads.
"""

import sqlite3

import pytest

import server

#   id    address              zip      type             price   beds  baths  sqft  year  hoa  listing type        days
HOMES = [
    ("h1", "1 Test St",        "60601", "Single Family", 100000, 3,    1,     1200, 1950, None, "Standard",         5),
    ("h2", "2 Test St",        "60601", "Single Family", 200000, 4,    2,     None, 1960, None, "Standard",         10),
    ("h3", "3 Test St",        "60601", "Single Family", 300000, None, 2,     2500, None, None, "Foreclosure",      1),
    ("h4", "4 Test St, Apt 1", "60602", "Condo",         150000, 1,    1,     None, 1970, 300,  "Standard",         20),
    ("h5", "5 Test St, Apt 2", "60602", "Condo",         250000, 2,    2,     900,  1980, 450,  "Standard",         30),
    ("h6", "6 Test St",        "60602", "Multi-Family",  400000, 6,    3,     None, None, None, "Standard",         40),
    ("h7", "7 Test St",        "60603", "Townhouse",     350000, 3,    2.5,   1800, 2005, 200,  "New Construction", 2),
    ("h8", "8 Test Lot",       "60603", "Land",          50000,  None, None,  None, None, None, "Standard",         60),
]

#   home  match       pin               built sqft  garage        spaces basement   air   units  buildings
COUNTY = [
    ("h1", "exact",    "11111111110000", 1950, 1100, "2 cars",     2.0,   "Full",    0,    None,  1),
    ("h2", "exact",    "22222222220000", 1961, 2400, "1 cars",     1.0,   "Slab",    1,    None,  1),
    ("h3", "exact",    "33333333330000", 1999, 2450, None,         None,  "Partial", None, None,  1),
    ("h4", "building", None,             1970, None, None,         None,  None,      None, 12,    None),
    ("h6", "exact",    "66666666660000", 1920, 3000, "0 cars",     0.0,   "Crawl",   0,    None,  2),
    ("h7", "exact",    "77777777770000", 2005, 1750, "2 cars",     2.0,   "Slab",    1,    None,  1),
]   # h5 has no county record at all.

#   id    agency                       name     kind     lines
STOPS = [
    ("s1", "Chicago Transit Authority", "Alpha", "train", "Red Line"),
    ("s2", "Metra",                     "Beta",  "train", "Metra Electric"),
    ("b1", "Chicago Transit Authority", "Gamma", "bus",   "10, 20"),
]

#   home  stop  kind     meters  walk minutes
HOME_STOPS = [
    ("h1", "s1", "train", 430,   7),
    ("h2", "s1", "train", 740,   12),
    ("h2", "s2", "train", 300,   5),
    ("h5", "s2", "train", 550,   9),
    ("h7", "s1", "train", 1540,  25),
]

#   home  nearest train, its lines, its agency, meters, walk minutes, bus stops nearby, bus routes nearby
HOME_TRANSIT = [
    ("h1", "Alpha", "Red Line",       "Chicago Transit Authority", 430,  7,  2, "10, 20"),
    ("h2", "Beta",  "Metra Electric", "Metra",                     300,  5,  1, "10"),
    ("h3", "Alpha", "Red Line",       "Chicago Transit Authority", 2460, 40, 0, ""),
    ("h5", "Beta",  "Metra Electric", "Metra",                     550,  9,  0, ""),
    ("h6", "Alpha", "Red Line",       "Chicago Transit Authority", 1100, 18, 1, "20"),
    ("h7", "Alpha", "Red Line",       "Chicago Transit Authority", 1540, 25, 0, ""),
]   # h4 has no transit facts at all.


def build_database(path) -> None:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE homes (id TEXT PRIMARY KEY, address TEXT, city TEXT, state TEXT, zip_code TEXT, county TEXT, "
               "latitude REAL, longitude REAL, property_type TEXT, bedrooms REAL, bathrooms REAL, square_footage INTEGER, "
               "lot_size INTEGER, year_built INTEGER, hoa_fee REAL, price INTEGER, status TEXT, listing_type TEXT, "
               "listed_date TEXT, days_on_market INTEGER, listing_office TEXT, raw_json TEXT)")
    for number, (home_id, address, zip_code, kind, price, beds, baths, sqft, year, hoa, listing_type, days) in enumerate(HOMES):
        db.execute("INSERT INTO homes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (home_id, f"{address}, Chicago, IL {zip_code}", "Chicago", "IL", zip_code, "Cook", 41.8 + number / 100, -87.6,
                    kind, beds, baths, sqft, None, year, hoa, price, "Active", listing_type, None, days, None, "{}"))

    db.execute("CREATE TABLE home_county (home_id TEXT PRIMARY KEY, match TEXT, pin TEXT, county_address TEXT, tax_year INTEGER, "
               "year_built INTEGER, building_sqft INTEGER, land_sqft INTEGER, bedrooms INTEGER, full_baths INTEGER, "
               "half_baths INTEGER, garage TEXT, garage_spaces REAL, basement TEXT, central_air INTEGER, "
               "units_in_building INTEGER, buildings_on_parcel INTEGER)")
    for home_id, match, pin, built, sqft, garage, spaces, basement, air, units, buildings in COUNTY:
        db.execute("INSERT INTO home_county VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (home_id, match, pin, "COUNTY ADDRESS", 2026, built, sqft, None, 9, 9, 9, garage, spaces, basement, air, units, buildings))

    db.execute("CREATE TABLE transit_stops (id TEXT PRIMARY KEY, agency TEXT, name TEXT, latitude REAL, longitude REAL, kind TEXT, routes TEXT)")
    db.executemany("INSERT INTO transit_stops VALUES (?,?,?,41.8,-87.6,?,?)", STOPS)
    db.execute("CREATE TABLE home_stops (home_id TEXT, stop_id TEXT, kind TEXT, meters INTEGER, walk_minutes INTEGER)")
    db.executemany("INSERT INTO home_stops VALUES (?,?,?,?,?)", HOME_STOPS)
    db.execute("CREATE TABLE home_transit (home_id TEXT PRIMARY KEY, train_name TEXT, train_routes TEXT, train_agency TEXT, "
               "train_meters INTEGER, train_walk_minutes INTEGER, bus_stops_nearby INTEGER, bus_routes_nearby TEXT)")
    db.executemany("INSERT INTO home_transit VALUES (?,?,?,?,?,?,?,?)", HOME_TRANSIT)
    db.commit()
    db.close()


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    """The server, pointed at a fresh copy of the made-up city. Nothing touches your real data."""
    build_database(tmp_path / "homes.db")
    monkeypatch.setattr(server, "DB_FILE", tmp_path / "homes.db")
    monkeypatch.setattr(server, "SHORTLIST_FILE", tmp_path / "shortlist.db")
    monkeypatch.setattr(server, "UNMET_FILE", tmp_path / "unmet_criteria.log")
    return server


@pytest.fixture
def anyio_backend():
    return "asyncio"


def ids(result: dict) -> list[str]:
    """The ids of the homes in a search result, in the order they came back."""
    return [home["id"] for home in result["homes"]]
