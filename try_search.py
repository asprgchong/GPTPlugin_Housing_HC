import json
import sys
import urllib.error
import urllib.request

SERVER_URL = "http://localhost:8787/mcp"

def main() -> None:
    try:
        filters = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    except json.JSONDecodeError as error:
        sys.exit(f"The filters are not valid JSON: {error}")

    body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "search_homes", "arguments": filters},
    }).encode()
    request = urllib.request.Request(
        SERVER_URL,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    # Talk to the local server directly, even if this machine uses a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=30) as response:
            answer = json.loads(response.read())
    except urllib.error.URLError as error:
        sys.exit(f"Could not reach the server at {SERVER_URL}. Is it running? ({error})")

    result = answer.get("result", {})
    if "error" in answer or result.get("isError"):
        sys.exit(f"The server rejected the request: {json.dumps(answer.get('error') or result, indent=2)[:800]}")

    data = result["structuredContent"]
    if "error" in data:
        sys.exit(data["error"])

    print(f"Filters:         {json.dumps(filters)}")
    print(f"Total matches:   {data['total_matches']}  (showing {data['showing']})")
    print(f"Could not check: {data['could_not_check'] or 'nothing'}")
    if data.get("next_offset") is not None:
        print(f"More homes:      yes, add \"offset\": {data['next_offset']} to see the next batch")
    if data.get("note"):
        print(f"Note:            {data['note']}")
    print()
    for home in data["homes"]:
        def show(value, suffix=""):
            return "?" if value is None else f"{value:g}{suffix}"
        print(f"  ${home['price']:>10,} | {show(home['bedrooms'])} bd | {show(home['bathrooms'])} ba | "
              f"{show(home['square_footage'])} sqft | {show(home['days_on_market'])} days | "
              f"{home['property_type']} | {home['listing_type']} | {home['address']}")

if __name__ == "__main__":
    main()
