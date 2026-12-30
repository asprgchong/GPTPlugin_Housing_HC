import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_URL = os.environ.get("RENTCAST_BASE_URL", "https://api.rentcast.io/v1")
RAW_DIR = Path("data/raw")
REQUEST_LOG = RAW_DIR / "requests.log"
FREE_REQUESTS_PER_MONTH = 50

def read_api_key() -> str:
    """Look for the key in the environment first, then in the .env file."""
    key = os.environ.get("RENTCAST_API_KEY", "")
    env_file = Path(".env")
    if not key and env_file.exists():
        for line in env_file.read_text().splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "RENTCAST_API_KEY":
                key = value.strip().strip('"').strip("'")
    if not key or key == "paste-your-key-here":
        sys.exit("No API key found. Put RENTCAST_API_KEY=your-key in the .env file.")
    return key

def requests_this_month() -> int:
    """Count the successful downloads this script has logged this month."""
    if not REQUEST_LOG.exists():
        return 0
    this_month = datetime.now(timezone.utc).strftime("%Y-%m")
    return sum(1 for line in REQUEST_LOG.read_text().splitlines() if line.startswith(this_month))

def summarize(homes: list[dict]) -> None:
    print(f"Homes in file: {len(homes)}")
    for home in homes[:3]:
        price = home.get("price")
        price_text = f"${price:,.0f}" if isinstance(price, (int, float)) else "no price"
        print(f"  {home.get('formattedAddress')} | {price_text} | "
              f"{home.get('bedrooms')} bd | {home.get('bathrooms')} ba")
    if homes:
        print("Fields on each home:", ", ".join(sorted(homes[0].keys())))

def main() -> None:
    if len(sys.argv) != 3:
        sys.exit('Usage: python fetch_homes.py "City Name" ST e.g. python fetch_homes.py Austin TX')
    city, state = sys.argv[1], sys.argv[2].upper()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    out_file = RAW_DIR / f"sale_{city.lower().replace(' ', '_')}_{state.lower()}.json"

    if out_file.exists():
        print(f"Already downloaded: {out_file} (no request spent)")
        summarize(json.loads(out_file.read_text()))
        return

    used = requests_this_month()
    if used >= FREE_REQUESTS_PER_MONTH - 5:
        sys.exit(f"Stopping: this script has logged {used} requests this month, "
                 f"close to the {FREE_REQUESTS_PER_MONTH} free ones.")

    query = urllib.parse.urlencode({"city": city, "state": state, "status": "Active", "limit": 1000})
    request = urllib.request.Request(
        f"{BASE_URL}/listings/sale?{query}",
        headers={"X-Api-Key": read_api_key(), "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            homes = json.loads(response.read())
    except urllib.error.HTTPError as error:
        sys.exit(f"RentCast said no: HTTP {error.code} {error.read().decode(errors='replace')[:300]}")
    except urllib.error.URLError as error:
        sys.exit(f"Could not reach RentCast: {error.reason}")

    if not isinstance(homes, list):
        sys.exit(f"Unexpected answer from RentCast (not a list): {str(homes)[:300]}")

    # A successful answer counts as a request even when it is empty, so log it either way.
    with REQUEST_LOG.open("a") as log:
        log.write(f"{datetime.now(timezone.utc).isoformat()} sale {city} {state} {len(homes)} homes\n")
    print(f"Requests logged this month: {used + 1} of {FREE_REQUESTS_PER_MONTH} free")

    if not homes:
        sys.exit(f'RentCast found 0 homes for "{city}", {state}. City names are case-sensitive '
                 f'(write "Austin", not "austin"). Nothing was saved.')

    out_file.write_text(json.dumps(homes, indent=2))
    print(f"Saved {out_file}")
    summarize(homes)

if __name__ == "__main__":
    main()