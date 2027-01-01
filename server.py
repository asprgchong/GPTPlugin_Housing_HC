import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import PlainTextResponse

DB_FILE = Path(__file__).parent / "data" / "homes.db"

# Saved homes live in their own file, so reloading the listings never touches them.
SHORTLIST_FILE = Path(__file__).parent / "data" / "shortlist.db"

# Requirements people asked for that we could not check, one per line with the date.
# No names or ids. It shows which data would be worth adding next.
UNMET_FILE = Path(__file__).parent / "data" / "unmet_criteria.log"

PANEL_FILE = Path(__file__).parent / "panel.html"
# ChatGPT keeps a saved copy of the panel, and of its description, under this
# address. Change the number at the end whenever either one changes.
PANEL_URI = "ui://panel/home-results-v12.html"
PANEL_DESCRIPTION = (
    "A panel that already shows the user every home in this result, on a map and in "
    "a list: price, address, "
    "bedrooms, bathrooms, size, home type, HOA fee, listing type, days listed, the nearest "
    "train stations with walk times and the nearby bus routes. It also shows which "
    "criteria were applied, marks homes that could not be fully checked, and says "
    "how many homes could not be checked. It also names anything the user asked for "
    "that this search has no data to check. The user can turn pages and choose how many "
    "homes show at a time in the panel itself. The user can also select one home, and "
    "you are then told which: \"this home\" or \"this one\" means that selected home. "
    "Each home has a Save button that adds it to the user's shortlist; on a saved home the same button removes it. "
    "Where county records exist, each home also shows a County line (garage, basement, central air, "
    "parcel number) and marks values filled from county records. Each home has a link that searches "
    "its address on the web, which is where the user can find photos. "
    "Do not list the homes again, and do not add "
    "your own cards, table or map of them. Reply in two or three sentences: say what "
    "stands out, mention anything that could not be checked, and suggest one way to "
    "narrow or widen the search."
)

log = logging.getLogger("house-plugin")

ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "").strip()
if PUBLIC_HOST:
    ALLOWED_HOSTS.append(PUBLIC_HOST)

mcp = FastMCP(
    "house-plugin",
    instructions=(
        "Searches real US homes for sale. Coverage is limited to the cities loaded into "
        "the database. A null value means the listing did not say, so report it as "
        "unknown and never guess. Listings come with no photos, map pins or reviews. "
        "Photos and place details found elsewhere often belong to a different unit or "
        "building, so do not attach them to these listings."
    ),
    host="127.0.0.1",
    port=8787,
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=ALLOWED_HOSTS,
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
    ),
)

PropertyType = Literal["Single Family", "Condo", "Townhouse", "Multi-Family", "Manufactured", "Land"]

# A quarter of the listings are empty lots, so a home search leaves it out unless asked for it.
DEFAULT_TYPES = ["Single Family", "Condo", "Townhouse", "Multi-Family", "Manufactured"]

# Sort choices are looked up here, so nothing the caller sends is pasted into SQL.
SORTS = {
    "price_low": "price ASC",
    "price_high": "price DESC",
    "newest": "days_on_market IS NULL, days_on_market ASC",  # unknown ages go last
    "nearest_train": (
        "(SELECT train_walk_minutes FROM home_transit t WHERE t.home_id = homes.id) IS NULL, "
        "(SELECT train_walk_minutes FROM home_transit t WHERE t.home_id = homes.id) ASC"
    ),
}

SORT_WORDS = {"price_low": "lowest price", "price_high": "highest price",
              "newest": "newest listing", "nearest_train": "shortest walk to a train"}

# Short names for the panel and for ChatGPT. Any agency not listed keeps its full name.
AGENCY_SHORT = {"Chicago Transit Authority": "CTA"}

# With a train line but no walk limit, "near the Red Line" is taken to mean this many minutes.
DEFAULT_LINE_WALK_MINUTES = 15

# How a line name is matched: ignoring capitals and spaces, because agencies are not
# consistent. Metra's own file says "MilwaukeeWest", and people type "Milwaukee West".
LINE_MATCH = "REPLACE(LOWER(s.routes), ' ', '') LIKE '%' || REPLACE(LOWER(?), ' ', '') || '%'"


def who_is_asking(ctx: Context | None) -> tuple[str, str]:
    """Whose shortlist a request belongs to.

    There is no login. ChatGPT sends an anonymous user id with each request, and an
    anonymous conversation id. We use the first if it is there, then the second.
    Returns the key to store under, and a word saying which kind it is.
    """
    meta = ctx.request_context.meta if ctx is not None else None
    extra = (meta.model_extra or {}) if meta is not None else {}
    if extra.get("openai/subject"):
        return f"user:{extra['openai/subject']}", "user"
    if extra.get("openai/session"):
        return f"chat:{extra['openai/session']}", "conversation"
    return "anonymous", "nobody"


def shortlist_db() -> sqlite3.Connection:
    db = sqlite3.connect(SHORTLIST_FILE)
    db.execute("CREATE TABLE IF NOT EXISTS saved_homes (user_key TEXT, home_id TEXT, saved_at TEXT, "
               "PRIMARY KEY (user_key, home_id))")
    return db


def saved_ids(user_key: str) -> list[str]:
    """The ids of the homes this person has saved, most recent first."""
    db = shortlist_db()
    try:
        return [row[0] for row in db.execute(
            "SELECT home_id FROM saved_homes WHERE user_key = ? ORDER BY saved_at DESC", (user_key,))]
    finally:
        db.close()


def transit_for(db: sqlite3.Connection, home_id: str, train_line: str | None) -> dict[str, Any] | None:
    """What load_transit.py worked out for one home, or None if it has no transit row."""
    summary = db.execute(
        "SELECT train_name, train_routes, train_agency, train_walk_minutes, bus_stops_nearby, bus_routes_nearby "
        "FROM home_transit WHERE home_id = ?", (home_id,)).fetchone()
    if summary is None:
        return None

    # The nearest station of each agency within about a 30 minute walk.
    stations = [dict(row) for row in db.execute(
        "SELECT s.name, s.routes AS lines, s.agency, hs.walk_minutes, s.latitude, s.longitude, "
        "MIN(hs.meters) AS meters "
        "FROM home_stops hs JOIN transit_stops s ON s.id = hs.stop_id "
        "WHERE hs.home_id = ? AND hs.kind = 'train' GROUP BY s.agency ORDER BY meters", (home_id,))]

    # If the search asked for a line, put the nearest station on that line first.
    if train_line:
        on_line = db.execute(
            "SELECT s.name, s.routes AS lines, s.agency, hs.walk_minutes, s.latitude, s.longitude, hs.meters "
            "FROM home_stops hs JOIN transit_stops s ON s.id = hs.stop_id "
            f"WHERE hs.home_id = ? AND hs.kind = 'train' AND {LINE_MATCH} "
            "ORDER BY hs.meters LIMIT 1", (home_id, train_line)).fetchone()
        if on_line:
            stations = [dict(on_line)] + [s for s in stations if s["name"] != on_line["name"]]

    # Nothing within a 30 minute walk: still say where the nearest station is.
    if not stations and summary["train_name"]:
        stations = [{"name": summary["train_name"], "lines": summary["train_routes"],
                     "agency": summary["train_agency"], "walk_minutes": summary["train_walk_minutes"]}]

    for station in stations:
        station.pop("meters", None)
        station["agency"] = AGENCY_SHORT.get(station["agency"], station["agency"])
    return {
        "train_stations": stations,
        "bus_stops_nearby": summary["bus_stops_nearby"],
        "bus_routes_nearby": summary["bus_routes_nearby"],
    }

def county_value(column: str) -> str:
    """SQL for one county fact about the home in the current row. NULL when the county has none."""
    return f"(SELECT c.{column} FROM home_county c WHERE c.home_id = homes.id)"


def add_county_facts(db: sqlite3.Connection, home: dict[str, Any]) -> None:
    """Attach what Cook County's public records say about a home, and fill the listing's gaps from them.

    The county fills gaps. It never replaces what the listing says, and every filled field is
    named in from_county so it can be labelled. County bedroom and bathroom counts are left out
    on purpose: they disagreed with the listing on about half of the homes we compared.
    """
    row = db.execute("SELECT * FROM home_county WHERE home_id = ?", (home["id"],)).fetchone()
    if row is None:
        return
    pin = row["pin"]
    county = {
        "matched": "this home" if row["match"] == "exact" else "the building only",
        "parcel": f"{pin[0:2]}-{pin[2:4]}-{pin[4:7]}-{pin[7:10]}-{pin[10:14]}" if pin else None,
        "tax_year": row["tax_year"],
        "year_built": row["year_built"],
        "square_feet": row["building_sqft"],
        "lot_square_feet": row["land_sqft"],
        "garage_spaces": row["garage_spaces"],
        "basement": row["basement"],
        "central_air": None if row["central_air"] is None else bool(row["central_air"]),
        "units_in_building": row["units_in_building"],
        # Only worth saying when there is more than one: the facts then describe the first building.
        "buildings_on_parcel": row["buildings_on_parcel"]
        if "buildings_on_parcel" in row.keys() and (row["buildings_on_parcel"] or 0) > 1 else None,
    }
    home["county"] = {name: value for name, value in county.items() if value is not None}
    filled = []
    for listing_field, county_field in (("square_footage", "square_feet"), ("year_built", "year_built")):
        if home.get(listing_field) is None and county[county_field] is not None:
            home[listing_field] = county[county_field]
            filled.append(listing_field)
    if filled:
        home["from_county"] = filled


RESULT_COLUMNS = (
    "id, address, city, state, zip_code, price, bedrooms, bathrooms, "
    "square_footage, lot_size, year_built, hoa_fee, property_type, "
    "listing_type, days_on_market, latitude, longitude"
)

@mcp.resource(
    PANEL_URI,
    name="home-results",
    title="Home results",
    description="A list of the homes that search_homes found.",
    mime_type="text/html;profile=mcp-app",
    meta={
        "ui": {
            "prefersBorder": True,
            # The only outside addresses the panel may load from: the map
            # library, and the map images. Everything else stays blocked.
            "csp": {
                "resourceDomains": ["https://unpkg.com", "https://tile.openstreetmap.org"],
                "connectDomains": [],
            },
        },
        "openai/widgetDescription": PANEL_DESCRIPTION,
    },
)
def home_results_widget() -> str:
    """Hand ChatGPT the panel's HTML when it asks for it."""
    return PANEL_FILE.read_text()

@mcp.tool(
    title="Search homes",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    meta={
        "ui": {"resourceUri": PANEL_URI},
        "openai/toolInvocation/invoking": "Searching homes",
        "openai/toolInvocation/invoked": "Searched homes",
    },
)
def search_homes(
    city: str | None = None,
    state: str | None = None,
    zip_code: str | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    min_bedrooms: float | None = None,
    min_bathrooms: float | None = None,
    min_square_feet: int | None = None,
    property_types: list[PropertyType] | None = None,
    max_walk_minutes_to_train: int | None = None,
    train_line: str | None = None,
    min_garage_spaces: int | None = None,
    has_basement: bool | None = None,
    has_central_air: bool | None = None,
    other_criteria: list[str] | None = None,
    include_unknown: bool = False,
    sort: Literal["price_low", "price_high", "newest", "nearest_train"] = "price_low",
    limit: int = 10,
    offset: int = 0,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Search real homes for sale. Use this whenever the user is looking for a home.

    Pass every requirement the user states. Use a filter when one fits, and
    put anything no filter covers into other_criteria. Never drop a requirement
    silently, and do not add filters the user did not ask for.

    Fetch one page per request, starting at offset 0. The panel shows only the
    last page you fetched and has its own controls for other pages and for how
    many homes show at a time, so do not fetch further pages unless the user asks.

    The user sees every returned home in a panel next to your reply. Do not
    list the homes again and do not add your own cards, table or map. Reply in
    two or three sentences: say what stands out, mention anything in
    could_not_check, and suggest one way to narrow or widen the search.

    The panel reports which page it shows and which home the user has selected.
    When the user says "this home", "this house" or "this one", they mean the
    selected home, and "the second one" means the second home on the page shown.

    Show only what this tool returns. It has no photos, map pins, ratings or
    business details. Images and place information from other sources often
    show a different unit or building, so do not attach them to these listings.
    If the user asks for photos, say this search does not have them, and that
    each home in the panel has a link that searches its address on the web.

    city: city name, for example "Chicago".
    state: two-letter state code, for example "IL".
    zip_code: five-digit zip code.
    min_price, max_price: listing price in US dollars.
    min_bedrooms, min_bathrooms: the fewest the user will accept.
    min_square_feet: smallest living area in square feet. Where a listing gives
        no size, the size in county records is used.
    property_types: leave empty for all home types. Vacant land is left out
        unless "Land" is listed here.
    max_walk_minutes_to_train: only homes with a train station within this
        many minutes on foot. Covers CTA 'L' and Metra stations.
    train_line: only count stations on this line, for example "Red Line",
        "Blue Line" or "Metra Electric". Without a walk limit, 15 minutes is used.
    min_garage_spaces: 1 for any garage, 2 for a two-car garage, and so on.
    has_basement: true for a full or partial basement, false for none.
    has_central_air: true or false.
        These three come from county records. They are known for most houses,
        townhouses and small multi-family buildings, and not for condos. Homes
        where the answer is unknown are counted in could_not_check.
    other_criteria: requirements that none of the filters above can express,
        one short phrase each in the user's words, for example ["quiet street",
        "good schools", "in-unit laundry"]. They do not filter anything. The
        panel shows them as things this search cannot check.
    include_unknown: set to true to also return homes that pass every filter
        they can be checked against but are missing a value for one of them,
        for example no square footage listed. They come after the fully checked
        homes and each one says what is unknown. Use it when the user wants to
        see everything that might fit, or when there are few matches.
    sort: "price_low", "price_high", "newest" or "nearest_train".
    limit: how many homes to show at a time, from 1 to 25. Use the number the
        user asks for ("show me 5 at a time"); otherwise use 10.
    offset: how many homes to skip. To get the next batch, repeat the same
        search with offset set to the next_offset from the last result.

    In the result, total_matches counts every home that passed the filters and
    homes holds one batch of them. next_offset is null when there are no more.
    A null field means the value is not known.
    could_not_check counts homes that passed the other filters but have no
    value for a filtered field, so nobody knows whether they qualify. Tell the
    user about them instead of treating them as non-matches.

    cannot_check lists the requirements this search has no data for. Tell the
    user plainly that the homes were not checked for them, and never say or
    imply that a home meets one. The web link on each home is where the user
    can look for themselves.

    criteria lists, in plain words, every filter that was applied. With
    include_unknown, total_matches already counts the unknown homes:
    unknown_matches of them are unconfirmed and the rest are confirmed, so
    never add the two numbers. A home's unknown field lists what could not
    be checked for it.

    Many homes have a county field: facts from Cook County Assessor public
    records, such as garage spaces, basement, central air, year built and the
    parcel number. from_county names the fields (square_footage, year_built)
    that were empty in the listing and were filled from those records. When
    you mention a county fact, say it comes from county records. County sizes
    leave out some space that listings count, so they can run smaller. A home
    with no county field was not matched to a county record.

    Each home has a transit field: the nearest train station of each agency
    with its lines, and the bus routes that stop within a 5 minute walk. Walk
    times are estimates from straight-line distance, so say "about".
    """
    # Remember exactly what the caller sent, for the log line at the end.
    asked = {name: value for name, value in locals().items() if value is not None and name != "ctx"}

    # Requirements we have no data for. They change nothing in the search. They are carried
    # through so that the user is told, plainly, what was not checked.
    cannot_check: list[str] = []
    for phrase in other_criteria or []:
        phrase = " ".join(str(phrase).split())[:60]
        if phrase and phrase.lower() not in [known.lower() for known in cannot_check]:
            cannot_check.append(phrase)
    cannot_check = cannot_check[:8]
    if other_criteria is not None:
        asked["other_criteria"] = cannot_check

    if not DB_FILE.exists():
        return {"error": "The homes database is missing. Run load_homes.py first."}

    # criteria collects, in plain words, every filter applied. The panel shows them.
    criteria: list[dict[str, Any]] = []
    where = ["price IS NOT NULL"]
    params: list[Any] = []
    if city:
        where.append("city = ? COLLATE NOCASE")
        params.append(city.strip())
    if state:
        where.append("state = ? COLLATE NOCASE")
        params.append(state.strip())
    if city or state:
        place = [city.strip().title()] if city else []
        criteria.append({"label": "In " + ", ".join(place + ([state.strip().upper()] if state else []))})
    if zip_code:
        where.append("zip_code = ?")
        params.append(zip_code.strip())
        criteria.append({"label": f"Zip code {zip_code.strip()}"})
    if min_price is not None:
        where.append("price >= ?")
        params.append(min_price)
    if max_price is not None:
        where.append("price <= ?")
        params.append(max_price)
    if min_price is not None and max_price is not None:
        criteria.append({"label": f"${min_price:,} to ${max_price:,}"})
    elif max_price is not None:
        criteria.append({"label": f"Up to ${max_price:,}"})
    elif min_price is not None:
        criteria.append({"label": f"From ${min_price:,}"})
    types = list(property_types) if property_types else DEFAULT_TYPES
    where.append(f"property_type IN ({', '.join('?' for _ in types)})")
    params.extend(types)
    if property_types:
        criteria.append({"label": " or ".join(types)})

    db = sqlite3.connect(DB_FILE)
    db.row_factory = sqlite3.Row
    has_transit = db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ('home_transit', 'home_stops', 'transit_stops')"
    ).fetchone()[0] == 3

    has_county = db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'home_county'").fetchone()[0] == 1
    if not has_county and (min_garage_spaces is not None or has_basement is not None or has_central_air is not None):
        db.close()
        return {"error": "County facts are not loaded. Run load_county.py first."}

    # The train filter. Everything above it is kept aside, to count homes that have no transit facts.
    notes: list[str] = []
    before_train_sql, before_train_params = " AND ".join(where), list(params)
    train_line = (train_line or "").strip() or None
    wants_train = max_walk_minutes_to_train is not None or train_line is not None or sort == "nearest_train"
    if wants_train and not has_transit:
        db.close()
        return {"error": "Transit facts are not loaded. Run load_transit.py first."}
    if train_line:
        if max_walk_minutes_to_train is None:
            max_walk_minutes_to_train = DEFAULT_LINE_WALK_MINUTES
            notes.append(f"No walk limit was given for {train_line}, so {DEFAULT_LINE_WALK_MINUTES} minutes was used.")
        if max_walk_minutes_to_train > 30:
            max_walk_minutes_to_train = 30
            notes.append("Stations on a named line are only known up to a 30 minute walk, so 30 was used.")
        where.append("id IN (SELECT hs.home_id FROM home_stops hs JOIN transit_stops s ON s.id = hs.stop_id "
                     f"WHERE hs.kind = 'train' AND hs.walk_minutes <= ? AND {LINE_MATCH})")
        params.extend([max_walk_minutes_to_train, train_line])
    elif max_walk_minutes_to_train is not None:
        where.append("id IN (SELECT home_id FROM home_transit WHERE train_walk_minutes <= ?)")
        params.append(max_walk_minutes_to_train)
    if max_walk_minutes_to_train is not None:
        line_label = (train_line.title() if train_line.islower() else train_line) if train_line else "Train"
        criteria.append({"label": f"{line_label} within about {max_walk_minutes_to_train} min walk"})

    # Filters on values that many homes are missing. Each one names the value it tests
    # (which is NULL when nobody knows), the test, and the numbers the test needs.
    gappy: list[dict[str, Any]] = []

    def add_gappy(field: str, value: str, test: str, test_params: list[Any], label: str) -> None:
        gappy.append({"field": field, "value": value, "test": test.format(value=value), "params": test_params})
        criteria.append({"label": label, "field": field})

    if min_bedrooms is not None:
        add_gappy("bedrooms", "bedrooms", "{value} >= ?", [min_bedrooms], f"{min_bedrooms:g}+ bedrooms")
    if min_bathrooms is not None:
        add_gappy("bathrooms", "bathrooms", "{value} >= ?", [min_bathrooms], f"{min_bathrooms:g}+ bathrooms")
    if min_square_feet is not None:
        # The listing's size if it has one, otherwise the county's.
        size = f"COALESCE(square_footage, {county_value('building_sqft')})" if has_county else "square_footage"
        add_gappy("square_footage", size, "{value} >= ?", [min_square_feet], f"{min_square_feet:,}+ sq ft")
    if min_garage_spaces is not None:
        add_gappy("garage", county_value("garage_spaces"), "{value} >= ?", [min_garage_spaces],
                  "Has a garage" if min_garage_spaces <= 1 else f"Garage for {min_garage_spaces}+ cars")
    if has_basement is not None:
        add_gappy("basement", county_value("basement"),
                  "{value} IN ('Full', 'Partial')" if has_basement else "{value} NOT IN ('Full', 'Partial')", [],
                  "Has a basement" if has_basement else "No basement")
    if has_central_air is not None:
        add_gappy("central_air", county_value("central_air"), "{value} = ?", [1 if has_central_air else 0],
                  "Has central air" if has_central_air else "No central air")

    criteria.extend({"label": phrase, "status": "cannot_check"} for phrase in cannot_check)

    # Two ways to apply those filters. Strict: the value must be known and pass.
    # Lenient: a missing value is let through, because nobody knows whether it would pass.
    gappy_params = [param for item in gappy for param in item["params"]]
    solid_sql = " AND ".join(where)
    strict_sql = " AND ".join([solid_sql] + [item["test"] for item in gappy])
    lenient_sql = " AND ".join([solid_sql] + [f"({item['test']} OR {item['value']} IS NULL)" for item in gappy])
    full_sql = lenient_sql if include_unknown else strict_sql
    full_params = params + gappy_params
    # With unknowns included, fully checked homes come first.
    unknown_order = (" + ".join(f"({item['value']} IS NULL)" for item in gappy) + ", ") if include_unknown and gappy else ""
    # Each tested value is also read back with the home, to say which ones are unknown for it.
    tested = "".join(f", {item['value']} AS tested_{number}" for number, item in enumerate(gappy))
    limit = max(1, min(limit, 25))
    offset = max(0, offset)

    try:
        total = db.execute(f"SELECT COUNT(*) FROM homes WHERE {full_sql}", full_params).fetchone()[0]
        # "id" breaks ties, so homes with the same price keep one fixed order
        # and no home is repeated or skipped between batches.
        rows = db.execute(
            f"SELECT {RESULT_COLUMNS}{tested} FROM homes WHERE {full_sql} "
            f"ORDER BY {unknown_order}{SORTS.get(sort, SORTS['price_low'])}, id LIMIT ? OFFSET ?",
            full_params + [limit, offset],
        ).fetchall()

        # Homes that pass everything they can be checked against, but are missing this value.
        could_not_check = {}
        for item in gappy:
            missing = db.execute(
                f"SELECT COUNT(*) FROM homes WHERE {lenient_sql} AND {item['value']} IS NULL", full_params
            ).fetchone()[0]
            if missing:
                could_not_check[item["field"]] = missing
        strict_total = db.execute(f"SELECT COUNT(*) FROM homes WHERE {strict_sql}", full_params).fetchone()[0]
        if max_walk_minutes_to_train is not None:
            missing = db.execute(
                f"SELECT COUNT(*) FROM homes WHERE {before_train_sql} "
                "AND id NOT IN (SELECT home_id FROM home_transit)", before_train_params
            ).fetchone()[0]
            if missing:
                could_not_check["transit"] = missing

        homes = [dict(row) for row in rows]
        saved = set(saved_ids(who_is_asking(ctx)[0]))
        for home in homes:
            home["saved"] = home["id"] in saved
            checked = [home.pop(f"tested_{number}") for number in range(len(gappy))]
            if include_unknown:
                home["unknown"] = [item["field"] for item, value in zip(gappy, checked) if value is None]
            if has_county:
                add_county_facts(db, home)
            if has_transit:
                home["transit"] = transit_for(db, home["id"], train_line)

        result: dict[str, Any] = {
            "total_matches": total,
            "showing": len(rows),
            "offset": offset,
            "next_offset": offset + len(rows) if offset + len(rows) < total else None,
            # The search exactly as it was asked, so the panel can ask for another batch of it.
            "query": {**asked, "limit": limit, "offset": offset},
            "criteria": criteria,
            "land_left_out": not property_types,
            "sorted_by": SORT_WORDS.get(sort, SORT_WORDS["price_low"]),
            "unknown_included": include_unknown,
            "unknown_matches": total - strict_total if include_unknown else 0,
            "homes": homes,
            "could_not_check": could_not_check,
            "cannot_check": cannot_check,
        }
        if cannot_check and offset == 0:
            try:      # keeping this note must never break a search
                with UNMET_FILE.open("a") as file:
                    file.writelines(f"{datetime.now(timezone.utc):%Y-%m-%d}\t{phrase}\n" for phrase in cannot_check)
            except OSError:
                pass
        if total == 0:
            places = db.execute(
                "SELECT city || ', ' || state FROM homes GROUP BY city, state ORDER BY COUNT(*) DESC"
            ).fetchall()
            notes.append("No matches. This database only covers: " + "; ".join(p[0] for p in places) + ".")
            if train_line:
                lines = sorted({line for (routes,) in db.execute(
                    "SELECT DISTINCT routes FROM transit_stops WHERE kind = 'train'") for line in routes.split(", ") if line})
                squash = lambda text: text.lower().replace(" ", "")
                if not any(squash(train_line) in squash(line) for line in lines):
                    notes.append(f'No train line matches "{train_line}". Known lines: ' + ", ".join(lines))
        if notes:
            result["note"] = " ".join(notes)

        log.info(">>> search_homes got %s -> %s matches, showing %s, next_offset %s",
                 asked, total, len(rows), result["next_offset"])
        return result
    finally:
        db.close()

@mcp.tool(
    title="Save a home",
    annotations=ToolAnnotations(
        readOnlyHint=False,      # this one changes something: it adds to the user's shortlist
        destructiveHint=False,   # it only adds, and never deletes or overwrites
        idempotentHint=True,     # saving the same home twice leaves one copy
        openWorldHint=False,
    ),
    meta={
        "openai/toolInvocation/invoking": "Saving home",
        "openai/toolInvocation/invoked": "Saved home",
    },
)
def save_home(home_id: str, ctx: Context | None = None) -> dict[str, Any]:
    """Save a home to the user's shortlist.

    Use this when the user asks to save, shortlist, bookmark or remember a home.

    home_id: the id of the home, taken from a search result or from the panel's
        note about the selected home. Never make one up.
    """
    user_key, kind = who_is_asking(ctx)
    homes_db = sqlite3.connect(DB_FILE)
    try:
        found = homes_db.execute("SELECT address FROM homes WHERE id = ?", (home_id,)).fetchone()
    finally:
        homes_db.close()
    if found is None:
        log.info(">>> save_home got %r for %s %s -> no such home", home_id, kind, user_key[:14])
        return {"saved": False, "error": f"No home has the id {home_id!r}. Use an id from a search result."}

    db = shortlist_db()
    try:
        db.execute("INSERT OR IGNORE INTO saved_homes VALUES (?, ?, ?)",
                   (user_key, home_id, datetime.now(timezone.utc).isoformat()))
        db.commit()
        count = db.execute("SELECT COUNT(*) FROM saved_homes WHERE user_key = ?", (user_key,)).fetchone()[0]
    finally:
        db.close()
    log.info(">>> save_home got %r for %s %s... -> saved, shortlist now has %s", home_id, kind, user_key[:14], count)
    return {"saved": True, "home_id": home_id, "address": found[0], "saved_count": count, "kept_for": kind}


@mcp.tool(
    title="Remove a saved home",
    annotations=ToolAnnotations(
        readOnlyHint=False,      # it changes the user's shortlist
        destructiveHint=True,    # it deletes something, even though saving again puts it back
        idempotentHint=True,     # removing the same home twice leaves the same result
        openWorldHint=False,
    ),
    meta={
        "openai/toolInvocation/invoking": "Removing home",
        "openai/toolInvocation/invoked": "Removed home",
    },
)
def remove_saved_home(home_id: str, ctx: Context | None = None) -> dict[str, Any]:
    """Remove one home from the user's shortlist.

    Use this when the user asks to remove, unsave or drop a home from their shortlist.
    It removes only that one home. Saving it again puts it back.

    home_id: the id of the home, taken from a search result, the saved homes list,
        or the panel's note about the selected home. Never make one up.
    """
    user_key, kind = who_is_asking(ctx)
    db = shortlist_db()
    try:
        removed = db.execute("DELETE FROM saved_homes WHERE user_key = ? AND home_id = ?",
                             (user_key, home_id)).rowcount
        db.commit()
        count = db.execute("SELECT COUNT(*) FROM saved_homes WHERE user_key = ?", (user_key,)).fetchone()[0]
    finally:
        db.close()

    homes_db = sqlite3.connect(DB_FILE)
    try:
        found = homes_db.execute("SELECT address FROM homes WHERE id = ?", (home_id,)).fetchone()
    finally:
        homes_db.close()

    result: dict[str, Any] = {"removed": bool(removed), "home_id": home_id, "saved_count": count, "kept_for": kind}
    if found is not None:
        result["address"] = found[0]
    if not removed:
        result["note"] = "That home was not in the shortlist, so nothing changed."
    log.info(">>> remove_saved_home got %r for %s %s... -> %s, shortlist now has %s",
             home_id, kind, user_key[:14], "removed" if removed else "was not saved", count)
    return result


@mcp.tool(
    title="Show saved homes",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    meta={
        "ui": {"resourceUri": PANEL_URI},
        "openai/toolInvocation/invoking": "Opening shortlist",
        "openai/toolInvocation/invoked": "Opened shortlist",
    },
)
def list_saved_homes(ctx: Context | None = None) -> dict[str, Any]:
    """Show the user's shortlist of saved homes, most recently saved first.

    Use this when the user asks for their saved homes, shortlist or bookmarks.
    The homes appear in the same panel as search results, so do not list them again.
    """
    user_key, kind = who_is_asking(ctx)
    ids = saved_ids(user_key)
    db = sqlite3.connect(DB_FILE)
    db.row_factory = sqlite3.Row
    try:
        has_transit = db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ('home_transit', 'home_stops', 'transit_stops')"
        ).fetchone()[0] == 3
        has_county = db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'home_county'").fetchone()[0] == 1
        homes = []
        for home_id in ids:
            row = db.execute(f"SELECT {RESULT_COLUMNS} FROM homes WHERE id = ?", (home_id,)).fetchone()
            if row is None:
                continue   # saved earlier, no longer in the listings
            home = dict(row)
            home["saved"] = True
            if has_county:
                add_county_facts(db, home)
            if has_transit:
                home["transit"] = transit_for(db, home_id, None)
            homes.append(home)
    finally:
        db.close()

    result: dict[str, Any] = {
        "title": "1 saved home" if len(homes) == 1 else f"{len(homes)} saved homes",
        "total_matches": len(homes),
        "showing": len(homes),
        "offset": 0,
        "next_offset": None,
        "criteria": [],
        "land_left_out": False,
        "sorted_by": "most recently saved",
        "unknown_included": False,
        "unknown_matches": 0,
        "homes": homes,
        "could_not_check": {},
        "view": "shortlist",
        "kept_for": kind,
    }
    notes = []
    if not ids:
        notes.append("Nothing is saved yet. Use the Save button on a home, or ask to save one.")
    if len(homes) < len(ids):
        gone = len(ids) - len(homes)
        notes.append(f"{gone} saved {'home is' if gone == 1 else 'homes are'} no longer listed.")
    if kind == "conversation":
        notes.append("This shortlist is kept for this conversation only.")
    if kind == "nobody":
        notes.append("No user id arrived with this request, so this shortlist is shared by everyone using this server.")
    if notes:
        result["note"] = " ".join(notes)
    log.info(">>> list_saved_homes for %s %s... -> %s homes", kind, user_key[:14], len(homes))
    return result


@mcp.custom_route("/", methods=["GET"])
async def health(request: Request) -> PlainTextResponse:
    return PlainTextResponse(f"house-plugin server is running\n")

if __name__ == "__main__":
    log.info(">>> Starting house-plugin server")
    mcp.run(transport="streamable-http")
