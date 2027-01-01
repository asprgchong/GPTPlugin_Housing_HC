import csv
import io
import math
import sqlite3
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

DB_FILE = Path("data/homes.db")

TRAIN_RADIUS_METERS = 2000     # remember train stations up to about a 30 minute walk away
BUS_RADIUS_METERS = 400        # "nearby" for a bus stop: about a 5 minute walk
WALK_METERS_PER_MINUTE = 80    # an ordinary walking pace
DETOUR = 1.3                   # streets are not straight lines, so real walks are longer

# GTFS numbers its vehicle types. 0 = tram, 1 = subway or metro, 2 = rail, 3 = bus.
TRAIN_TYPES = {"0", "1", "2"}
BUS_TYPES = {"3"}


def read_table(archive: zipfile.ZipFile, name: str):
    """Yield the rows of one file inside the zip, as dictionaries."""
    with archive.open(name) as raw:
        for row in csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"), skipinitialspace=True):
            yield {key.strip(): (value or "").strip() for key, value in row.items() if key}


def meters_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Straight-line distance between two points on the earth (the haversine formula)."""
    earth_radius = 6371000
    d_lat, d_lon = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = (math.sin(d_lat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2)
    return 2 * earth_radius * math.asin(math.sqrt(a))


def walk_minutes(meters: float) -> int:
    return max(1, round(meters * DETOUR / WALK_METERS_PER_MINUTE))


def load_feed(zip_path: Path) -> list[tuple]:
    """Read one GTFS zip and return its stops as rows for the transit_stops table."""
    feed = zip_path.stem
    with zipfile.ZipFile(zip_path) as archive:
        files = set(archive.namelist())
        agency = feed
        if "agency.txt" in files:
            agency = next((row.get("agency_name") for row in read_table(archive, "agency.txt")), None) or feed

        # 1. Which routes exist, what to call them, and whether they are trains or buses.
        route_name, route_kind = {}, {}
        for row in read_table(archive, "routes.txt"):
            kind = "train" if row["route_type"] in TRAIN_TYPES else "bus" if row["route_type"] in BUS_TYPES else "other"
            short, long = row.get("route_short_name", ""), row.get("route_long_name", "")
            route_kind[row["route_id"]] = kind
            route_name[row["route_id"]] = (long or short) if kind == "train" else (short or long)

        # 2. Which route each trip belongs to.
        trip_route = {row["trip_id"]: row["route_id"] for row in read_table(archive, "trips.txt")}

        # 3. Which routes stop at each stop. This is the big file, so read it plainly and fast.
        stop_routes = defaultdict(set)
        with archive.open("stop_times.txt") as raw:
            reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8-sig"), skipinitialspace=True)
            header = [name.strip() for name in next(reader)]
            trip_column, stop_column = header.index("trip_id"), header.index("stop_id")
            for count, row in enumerate(reader, start=1):
                stop_routes[row[stop_column].strip()].add(trip_route.get(row[trip_column].strip()))
                if count % 1000000 == 0:
                    print(f"  {feed}: read {count:,} stop times...")

        # 4. The stops themselves. Train platforms are grouped under their station.
        stops = {row["stop_id"]: row for row in read_table(archive, "stops.txt")}
        grouped = defaultdict(set)
        for stop_id, routes in stop_routes.items():
            if stop_id in stops:
                station_id = stops[stop_id].get("parent_station", "") or stop_id
                grouped[station_id if station_id in stops else stop_id] |= routes

    rows = []
    for stop_id, routes in grouped.items():
        routes.discard(None)
        kinds = {route_kind.get(route) for route in routes}
        kind = "train" if "train" in kinds else "bus" if "bus" in kinds else None
        stop = stops[stop_id]
        if kind is None or not stop.get("stop_lat") or not stop.get("stop_lon"):
            continue
        names = sorted({route_name[route] for route in routes if route_kind.get(route) == kind})
        rows.append((f"{feed}:{stop_id}", agency, stop["stop_name"],
                     float(stop["stop_lat"]), float(stop["stop_lon"]), kind, ", ".join(names)))
    print(f"  {agency}: {sum(row[5] == 'train' for row in rows):,} train stations, "
          f"{sum(row[5] == 'bus' for row in rows):,} bus stops")
    return rows


def main() -> None:
    zip_paths = [Path(arg) for arg in sys.argv[1:]]
    if not zip_paths:
        sys.exit("Usage: python load_transit.py data/raw/cta_gtfs.zip [another.zip ...]")
    for path in zip_paths:
        if not path.exists():
            sys.exit(f"File not found: {path}")
    if not DB_FILE.exists():
        sys.exit("data/homes.db is missing. Run load_homes.py first.")

    stop_rows = []
    for path in zip_paths:
        print(f"Reading {path} ...")
        stop_rows += load_feed(path)

    trains = [row for row in stop_rows if row[5] == "train"]
    buses = [row for row in stop_rows if row[5] == "bus"]
    print(f"\nLoaded {len(trains):,} train stations and {len(buses):,} bus stops in total")
    if not stop_rows:
        sys.exit("No stops found. Are these GTFS schedule zips?")

    db = sqlite3.connect(DB_FILE)
    db.executescript("""
        DROP TABLE IF EXISTS transit_stops;
        DROP TABLE IF EXISTS home_stops;
        DROP TABLE IF EXISTS home_transit;
        CREATE TABLE transit_stops (id TEXT PRIMARY KEY, agency TEXT, name TEXT,
            latitude REAL, longitude REAL, kind TEXT, routes TEXT);
        CREATE TABLE home_stops (home_id TEXT, stop_id TEXT, kind TEXT, meters INTEGER, walk_minutes INTEGER);
        CREATE INDEX home_stops_home ON home_stops (home_id, kind, meters);
        CREATE TABLE home_transit (home_id TEXT PRIMARY KEY, train_name TEXT, train_routes TEXT,
            train_agency TEXT, train_meters INTEGER, train_walk_minutes INTEGER,
            bus_stops_nearby INTEGER, bus_routes_nearby TEXT);
    """)
    db.executemany("INSERT OR REPLACE INTO transit_stops VALUES (?, ?, ?, ?, ?, ?, ?)", stop_rows)

    # Put bus stops into a grid of small squares, so each home only checks the squares around it.
    cell = 0.005   # about 500 meters
    grid = defaultdict(list)
    for stop in buses:
        grid[(round(stop[3] / cell), round(stop[4] / cell))].append(stop)

    homes = db.execute("SELECT id, latitude, longitude FROM homes "
                       "WHERE latitude IS NOT NULL AND longitude IS NOT NULL").fetchall()
    for home_id, lat, lon in homes:
        # Train stations: remember every one within the radius, and the single nearest whatever the distance.
        nearest, nearest_meters = None, None
        for stop in trains:
            meters = meters_between(lat, lon, stop[3], stop[4])
            if nearest_meters is None or meters < nearest_meters:
                nearest, nearest_meters = stop, meters
            if meters <= TRAIN_RADIUS_METERS:
                db.execute("INSERT INTO home_stops VALUES (?, ?, 'train', ?, ?)",
                           (home_id, stop[0], round(meters), walk_minutes(meters)))

        # Bus stops: only the ones within a short walk.
        nearby_buses = []
        row_cell, col_cell = round(lat / cell), round(lon / cell)
        for d_row in (-1, 0, 1):
            for d_col in (-1, 0, 1):
                for stop in grid.get((row_cell + d_row, col_cell + d_col), []):
                    meters = meters_between(lat, lon, stop[3], stop[4])
                    if meters <= BUS_RADIUS_METERS:
                        nearby_buses.append(stop)
                        db.execute("INSERT INTO home_stops VALUES (?, ?, 'bus', ?, ?)",
                                   (home_id, stop[0], round(meters), walk_minutes(meters)))
        bus_routes = sorted({name for stop in nearby_buses for name in stop[6].split(", ") if name},
                            key=lambda name: (len(name), name))

        db.execute("INSERT INTO home_transit VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
            home_id,
            nearest[2] if nearest else None,
            nearest[6] if nearest else None,
            nearest[1] if nearest else None,
            round(nearest_meters) if nearest else None,
            walk_minutes(nearest_meters) if nearest else None,
            len(nearby_buses),
            ", ".join(bus_routes),
        ))
    db.commit()

    print(f"Worked out transit for {len(homes):,} homes\n")
    if trains:
        print("Homes by walk to the nearest train station (estimated):")
        for label, low, high in [("10 minutes or less", 0, 10), ("11 to 20 minutes", 11, 20), ("more than 20 minutes", 21, 100000)]:
            count = db.execute("SELECT COUNT(*) FROM home_transit WHERE train_walk_minutes BETWEEN ? AND ?", (low, high)).fetchone()[0]
            print(f"  {label}: {count}")
    no_bus = db.execute("SELECT COUNT(*) FROM home_transit WHERE bus_stops_nearby = 0").fetchone()[0]
    print(f"Homes with no bus stop within {BUS_RADIUS_METERS} meters: {no_bus}")

    # One home from each zip code, then six of those spread across the city.
    samples = db.execute(
        "SELECT h.id, h.address, t.bus_stops_nearby, t.bus_routes_nearby, MIN(h.price) "
        "FROM home_transit t JOIN homes h ON h.id = t.home_id "
        "WHERE h.property_type != 'Land' GROUP BY h.zip_code ORDER BY h.zip_code"
    ).fetchall()
    step = max(1, len(samples) // 6)
    print("\nHomes from different zip codes, to check against what you know:")
    for home_id, address, bus_count, bus_routes, _ in samples[::step][:6]:
        print(f"  {address}")
        stations = db.execute(
            "SELECT s.name, s.routes, s.agency, hs.walk_minutes FROM home_stops hs "
            "JOIN transit_stops s ON s.id = hs.stop_id WHERE hs.home_id = ? AND hs.kind = 'train' "
            "ORDER BY hs.meters LIMIT 3", (home_id,)).fetchall()
        if not stations:
            name, routes, agency, minutes = db.execute(
                "SELECT train_name, train_routes, train_agency, train_walk_minutes FROM home_transit WHERE home_id = ?",
                (home_id,)).fetchone()
            print(f"      no train station within a 30 minute walk; the nearest is {name} ({routes}), about {minutes} min")
        for name, routes, agency, minutes in stations:
            print(f"      train: {name} | {routes} | {agency} | about {minutes} min walk")
        print(f"      buses: {bus_count} {'stop' if bus_count == 1 else 'stops'} nearby, routes {bus_routes or 'none'}")
    db.close()


if __name__ == "__main__":
    main()