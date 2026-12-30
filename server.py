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
}

RESULT_COLUMNS = (
    "id, address, city, state, zip_code, price, bedrooms, bathrooms, "
    "square_footage, lot_size, year_built, hoa_fee, property_type, "
    "listing_type, days_on_market, latitude, longitude"
)

@mcp.tool(
    title="Search homes",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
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
    sort: Literal["price_low", "price_high", "newest"] = "price_low",
    limit: int = 10,
    offset: int = 0,
) -> dict[str, Any]:
    """Search real homes for sale. Use this whenever the user is looking for a home.

    Only pass the filters the user actually asked for.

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
    sort: "price_low", "price_high" or "newest".
    limit: how many homes to return, from 1 to 25.
    offset: how many homes to skip. To get the next batch, repeat the same
        search with offset set to the next_offset from the last result.

    In the result, total_matches counts every home that passed the filters and
    homes holds one batch of them. next_offset is null when there are no more.
    A null field means the listing did not say.
    could_not_check counts homes that passed the other filters but have no
    value for a filtered field, so nobody knows whether they qualify. Tell the
    user about them instead of treating them as non-matches.
    """
    # Remember exactly what the caller sent, for the log line at the end.
    asked = {name: value for name, value in locals().items() if value is not None}

    if not DB_FILE.exists():
        return {"error": "The homes database is missing. Run load_homes.py first."}

    where = ["price IS NOT NULL"]
    params: list[Any] = []
    if city:
        where.append("city = ? COLLATE NOCASE")
        params.append(city.strip())
    if state:
        where.append("state = ? COLLATE NOCASE")
        params.append(state.strip())
    if zip_code:
        where.append("zip_code = ?")
        params.append(zip_code.strip())
    if min_price is not None:
        where.append("price >= ?")
        params.append(min_price)
    if max_price is not None:
        where.append("price <= ?")
        params.append(max_price)
    types = list(property_types) if property_types else DEFAULT_TYPES
    where.append(f"property_type IN ({', '.join('?' for _ in types)})")
    params.extend(types)

    # Filters on values that many listings are missing
    gappy: list[tuple[str, str, Any]] = []
    if min_bedrooms is not None:
        gappy.append(("bedrooms", "bedrooms >= ?", min_bedrooms))
    if min_bathrooms is not None:
        gappy.append(("bathrooms", "bathrooms >= ?", min_bathrooms))
    if min_square_feet is not None:
        gappy.append(("square_footage", "square_footage >= ?", min_square_feet))

    solid_sql = " AND ".join(where)
    full_sql = " AND ".join([solid_sql] + [condition for _, condition, _ in gappy])
    full_params = params + [value for _, _, value in gappy]
    limit = max(1, min(limit, 25))
    offset = max(0, offset)

    db = sqlite3.connect(DB_FILE)
    db.row_factory = sqlite3.Row
    try:
        total = db.execute(f"SELECT COUNT(*) FROM homes WHERE {full_sql}", full_params).fetchone()[0]
        # "id" breaks ties, so homes with the same price keep one fixed order
        # and no home is repeated or skipped between batches.
        rows = db.execute(
            f"SELECT {RESULT_COLUMNS} FROM homes WHERE {full_sql} "
            f"ORDER BY {SORTS.get(sort, SORTS['price_low'])}, id LIMIT ? OFFSET ?",
            full_params + [limit, offset],
        ).fetchall()

        could_not_check = {}
        for column, _, _ in gappy:
            missing = db.execute(
                f"SELECT COUNT(*) FROM homes WHERE {solid_sql} AND {column} IS NULL", params
            ).fetchone()[0]
            if missing:
                could_not_check[column] = missing

        result: dict[str, Any] = {
            "total_matches": total,
            "showing": len(rows),
            "next_offset": offset + len(rows) if offset + len(rows) < total else None,
            "homes": [dict(row) for row in rows],
            "could_not_check": could_not_check,
        }
        if total == 0:
            places = db.execute(
                "SELECT city || ', ' || state FROM homes GROUP BY city, state ORDER BY COUNT(*) DESC"
            ).fetchall()
            result["note"] = "No matches. This database only covers: " + "; ".join(p[0] for p in places)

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