# Home search for ChatGPT

A ChatGPT plugin that finds real homes for sale in Chicago and accurately provides information from real sources. 
Main features include a panel inside the chat that shows
the matches on a map and in a list, with the train stations nearby, facts from county records, and a clear mark on anything that could not be checked.

**Demo video:**[link](https://www.veed.io/view/8869124e-d8fe-4272-b2e3-c9e9ff7988ea?panel=share)

## How it works

```mermaid
flowchart LR
    subgraph offline ["Run once, offline"]
        A["fetch_homes.py<br/>RentCast listings"] --> D[("SQLite<br/>data/homes.db")]
        B["load_transit.py<br/>CTA and Metra schedules"] --> D
        C["load_county.py<br/>Cook County Assessor"] --> D
    end
    D --> S["server.py<br/>MCP server with 4 tools"]
    S <--> G["ChatGPT"]
    G <--> P["panel.html<br/>map and list in the chat"]
    P -. "page turns, save, remove" .-> S
```

- Data is stored on SQLite and the server never calls an outside service during any tool calls so a user can always get the same answer.  
- `server.py` is an MCP server with four tools: search, save, remove, and show saved homes.
- `panel.html` is one self-contained page that ChatGPT shows inside the chat. It draws the map and list, calls the server directly for page turns and saves, and tells ChatGPT which page is on screen and which home is selected.

### The tools

| Tool | What it does | How it is labelled for ChatGPT |
|---|---|---|
| `search_homes` | Filters, sorting, paging, unknown handling | Read-only |
| `list_saved_homes` | Shows the shortlist in the same panel | Read-only |
| `save_home` | Adds a home to the shortlist | Changes data, not destructive |
| `remove_saved_home` | Removes one home from the shortlist | Changes data, destructive |

What `search_homes` can filter on: city, state, zip code, price range, bedrooms, bathrooms, size,
home type, walk to any train, walk to a named line, garage, basement and central air. Anything
else goes in `other_criteria` and comes back as "cannot check".

## Where the data comes from

| What | Source | Notes |
|---|---|---|
| Listings (price, rooms, size, type, HOA fee, days listed) | [RentCast](https://www.rentcast.io/) API | 500 active Chicago listings, downloaded Dec 30, 2026. 132 are vacant land, which a home search leaves out unless asked, so 368 homes |
| Train stations and bus stops | CTA and Metra published schedules (GTFS) | 382 train stations and 10,658 bus stops. Walk times are estimated from straight-line distance |
| Year built, size, garage, basement, central air | [Cook County Assessor open data](https://datacatalog.cookcountyil.gov/) | Tax year 2026. Matched by address, unit and zip code |
| Map | OpenStreetMap, drawn with Leaflet | Credited in the panel |

The listing data is not in this repository. You download your own copy with a free RentCast key
(see "Run it yourself").

## Decisions and trade-offs

I chose to focus on the Chicago area because of time restraints and that extracting all of the data from RentCast across the US would have been too much data for me to reliably build a prototype around quickly.  

The main focus was to ensure that a user didn't feel like they were clicking filters and manually adjusting the criteria. Instead, they could articulate their needs in natural language and chatgpt would translate that into something that the custom mcp server would be able to use reliably sourced information / data to produce an accurate response. 

When I first tried searchign for homes on chatgpt, I noticed that all lists were decorated results with its own map and several photos of the wrong units. Creating a plugin panel for this plugin, I have full control over the sources cited, the way information is displayed, and not a need for heavy and live queries for already stored info (of course as coverage and features grow, this must change). 

I wanted to include sources like CTA transit times and county records to enrich the information / data that could be provided to a user. By adding county records, the plugin now has more information about missing sqft, garage, and central AC on listings.

More on ensuring accuracy, a home is matched to a county parcel only when street address, unit and zip code point to exactly one parcel. Buildings the county files under a
different street number, or with differently numbered units, are left unmatched on purpose.

As Hiring Cafe scrapes job listings from company websites, I wanted to try to include Zillow and Redfin data but their terms forbid automated collection. 

## Run it yourself

Need Python 3.11 or later. Tested on Linux with Python 3.14.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q          # 74 tests, under a second, no keys or downloads needed
```

To run it with real data:

1. **Listings.** Create a free key at rentcast.io, then:

   ```bash
   cp .env.example .env     # put your key in .env
   python fetch_homes.py Chicago IL
   python load_homes.py
   ```

   The free plan allows 50 requests a month and bills for more. `fetch_homes.py` uses one
   request, logs it, and refuses to download the same city twice.

2. **Transit.** Download the schedule files and accept each agency's terms: CTA's
   `google_transit.zip` from transitchicago.com/downloads/sch_data and Metra's from
   metra.com/developers. Save them as `data/raw/cta_gtfs.zip` and `data/raw/metra_gtfs.zip`.

   ```bash
   python load_transit.py data/raw/cta_gtfs.zip data/raw/metra_gtfs.zip
   ```

3. **County records.** No key needed.

   ```bash
   python load_county.py
   ```

   This makes a few hundred small requests to a free public service that is sometimes busy. It
   saves every answer as it goes, so if it stops, run it again and it carries on.

4. **Start the server and try a search from the terminal.**

   ```bash
   python server.py
   python try_search.py '{"min_garage_spaces": 1, "max_price": 300000, "limit": 3}'
   ```

5. **Connect it to ChatGPT.** Open a tunnel, restart the server with the tunnel's hostname, and
   add it as a plugin.

   ```bash
   ngrok http 8787
   PUBLIC_HOST=<your-tunnel-hostname> python server.py
   ```

   In ChatGPT, open chatgpt.com/plugins, choose "Add custom MCP server", enter
   `https://<your-tunnel-hostname>/mcp`, and create it as a plugin. In a new chat, mention the
   plugin and ask for a home. This was built and tested on a Free ChatGPT account.

## Tests

`python -m pytest -q` runs 74 tests against a made-up city of eight homes written out as tables
in `tests/conftest.py`, so each expected answer can be checked by eye. They cover search and
paging, unknown handling, transit and county filters, requirements that cannot be checked, the
shortlist (including that two people never see each other's list, tested through the real MCP
protocol), how tools are labelled, and the county matching rules. The test names read as the
rules, for example `test_a_missing_value_is_counted_not_treated_as_a_no`.

## What I would do next
1. **"Near a..." criteria.** Parks, grocery stores and schools from OpenStreetMap, reusing the walk-time code built for train stations. This would also include the ability to add a pin or point data. 
2. **All of Chicago, then more cities.** Page through every listing, and ask the county for records in bulk instead of one home at a time.
3. **Use the "cannot check" log.** It is a list of criteria that was queried on but data was not found for it.
4. **Licensed listing photos and descriptions.** With an MLS license, photos could be shown, and descriptions could be read into structured facts such as "in-unit laundry".
5. **Travel time, not just walk time.** Door-to-door transit time to a place the user names like using r5py engine to simulate travels
6. **Hosting**
7. and more
