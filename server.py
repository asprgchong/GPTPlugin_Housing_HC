import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import PlainTextResponse

DB_FILE = Path(__file__).parent / "data" / "homes.db"

PANEL_FILE = Path(__file__).parent / "panel.html"
# ChatGPT keeps a saved copy of the panel, and of its description, under this
# address. Change the number at the end whenever either one changes.
PANEL_URI = "ui://panel/home-results-v8.html"
PANEL_DESCRIPTION = (
    "A panel that already shows the user every home in this result, on a map and in "
    "a list: price, address, "
    "bedrooms, bathrooms, size, home type, HOA fee, listing type, days listed, the nearest "
    "train stations with walk times and the nearby bus routes. It also shows which "
    "criteria were applied, marks homes that could not be fully checked, and says "
    "how many homes could not be checked. The user can turn pages and choose how many "
    "homes show at a time in the panel itself. The user can also select one home, and "
    "you are then told which: \"this home\" or \"this one\" means that selected home. "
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
    include_unknown: bool = False,
    sort: Literal["price_low", "price_high", "newest", "nearest_train"] = "price_low",
    limit: int = 10,
    offset: int = 0,
) -> dict[str, Any]:
    """Search real homes for sale. Use this whenever the user is looking for a home.

    Only pass the filters the user actually asked for.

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
    If the user asks for photos, say this search does not have them.

    city: city name, for example "Chicago".
    state: two-letter state code, for example "IL".
    zip_code: five-digit zip code.
    min_price, max_price: listing price in US dollars.
    min_bedrooms, min_bathrooms: the fewest the user will accept.
    min_square_feet: smallest living area in square feet.
    property_types: leave empty for all home types. Vacant land is left out
        unless "Land" is listed here.
    max_walk_minutes_to_train: only homes with a train station within this
        many minutes on foot. Covers CTA 'L' and Metra stations.
    train_line: only count stations on this line, for example "Red Line",
        "Blue Line" or "Metra Electric". Without a walk limit, 15 minutes is used.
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
    A null field means the listing did not say.
    could_not_check counts homes that passed the other filters but have no
    value for a filtered field, so nobody knows whether they qualify. Tell the
    user about them instead of treating them as non-matches.

    criteria lists, in plain words, every filter that was applied. With
    include_unknown, a home's unknown field lists what could not be checked
    for it, and unknown_matches counts such homes.

    Each home has a transit field: the nearest train station of each agency
    with its lines, and the bus routes that stop within a 5 minute walk. Walk
    times are estimates from straight-line distance, so say "about".
    """
    # Remember exactly what the caller sent, for the log line at the end.
    asked = {name: value for name, value in locals().items() if value is not None}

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

    # Filters on values that many listings are missing
    gappy: list[tuple[str, str, Any]] = []
    if min_bedrooms is not None:
        gappy.append(("bedrooms", "bedrooms >= ?", min_bedrooms))
        criteria.append({"label": f"{min_bedrooms:g}+ bedrooms", "field": "bedrooms"})
    if min_bathrooms is not None:
        gappy.append(("bathrooms", "bathrooms >= ?", min_bathrooms))
        criteria.append({"label": f"{min_bathrooms:g}+ bathrooms", "field": "bathrooms"})
    if min_square_feet is not None:
        gappy.append(("square_footage", "square_footage >= ?", min_square_feet))
        criteria.append({"label": f"{min_square_feet:,}+ sq ft", "field": "square_footage"})

    # Two ways to apply those filters. Strict: the value must be known and pass.
    # Lenient: a missing value is let through, because nobody knows whether it would pass.
    gappy_params = [value for _, _, value in gappy]
    solid_sql = " AND ".join(where)
    strict_sql = " AND ".join([solid_sql] + [condition for _, condition, _ in gappy])
    lenient = [f"({condition} OR {column} IS NULL)" for column, condition, _ in gappy]
    lenient_sql = " AND ".join([solid_sql] + lenient)
    full_sql = lenient_sql if include_unknown else strict_sql
    full_params = params + gappy_params
    # With unknowns included, fully checked homes come first.
    unknown_order = (" + ".join(f"({column} IS NULL)" for column, _, _ in gappy) + ", ") if include_unknown and gappy else ""
    limit = max(1, min(limit, 25))
    offset = max(0, offset)

    try:
        total = db.execute(f"SELECT COUNT(*) FROM homes WHERE {full_sql}", full_params).fetchone()[0]
        # "id" breaks ties, so homes with the same price keep one fixed order
        # and no home is repeated or skipped between batches.
        rows = db.execute(
            f"SELECT {RESULT_COLUMNS} FROM homes WHERE {full_sql} "
            f"ORDER BY {unknown_order}{SORTS.get(sort, SORTS['price_low'])}, id LIMIT ? OFFSET ?",
            full_params + [limit, offset],
        ).fetchall()

        # Homes that pass everything they can be checked against, but are missing this value.
        could_not_check = {}
        for column, _, _ in gappy:
            missing = db.execute(
                f"SELECT COUNT(*) FROM homes WHERE {lenient_sql} AND {column} IS NULL", full_params
            ).fetchone()[0]
            if missing:
                could_not_check[column] = missing
        strict_total = db.execute(f"SELECT COUNT(*) FROM homes WHERE {strict_sql}", full_params).fetchone()[0]
        if max_walk_minutes_to_train is not None:
            missing = db.execute(
                f"SELECT COUNT(*) FROM homes WHERE {before_train_sql} "
                "AND id NOT IN (SELECT home_id FROM home_transit)", before_train_params
            ).fetchone()[0]
            if missing:
                could_not_check["transit"] = missing

        homes = [dict(row) for row in rows]
        for home in homes:
            if include_unknown:
                home["unknown"] = [column for column, _, _ in gappy if home[column] is None]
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
        }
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

@mcp.custom_route("/", methods=["GET"])
async def health(request: Request) -> PlainTextResponse:
    return PlainTextResponse(f"house-plugin server is running\n")

if __name__ == "__main__":
    log.info(">>> Starting house-plugin server")
    mcp.run(transport="streamable-http")