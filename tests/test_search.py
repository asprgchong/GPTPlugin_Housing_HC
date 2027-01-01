"""What search_homes returns. Expected answers are read off the tables in conftest.py."""

import sqlite3

from conftest import ids


# ---------------------------------------------------------------- the basics

def test_land_is_left_out_unless_asked_for(plugin):
    result = plugin.search_homes()
    assert result["total_matches"] == 7 and "h8" not in ids(result)
    assert result["land_left_out"] is True
    assert ids(plugin.search_homes(property_types=["Land"])) == ["h8"]


def test_cheapest_first_by_default(plugin):
    assert ids(plugin.search_homes()) == ["h1", "h4", "h2", "h5", "h3", "h7", "h6"]
    assert ids(plugin.search_homes(sort="price_high"))[0] == "h6"
    assert ids(plugin.search_homes(sort="newest"))[:2] == ["h3", "h7"]       # 1 and 2 days listed


def test_price_zip_and_type_filters(plugin):
    assert ids(plugin.search_homes(max_price=250000)) == ["h1", "h4", "h2", "h5"]
    assert ids(plugin.search_homes(min_price=300000)) == ["h3", "h7", "h6"]
    assert ids(plugin.search_homes(zip_code="60602")) == ["h4", "h5", "h6"]
    assert ids(plugin.search_homes(property_types=["Condo", "Townhouse"])) == ["h4", "h5", "h7"]
    assert ids(plugin.search_homes(city="chicago", state="il")) == ids(plugin.search_homes())   # case does not matter


def test_a_city_we_do_not_cover_says_so(plugin):
    result = plugin.search_homes(city="Austin", state="TX")
    assert result["total_matches"] == 0
    assert "only covers: Chicago, IL" in result["note"]


def test_criteria_are_described_in_plain_words(plugin):
    result = plugin.search_homes(city="Chicago", state="IL", max_price=400000, min_bedrooms=3, min_garage_spaces=2)
    assert [item["label"] for item in result["criteria"]] == ["In Chicago, IL", "Up to $400,000", "3+ bedrooms", "Garage for 2+ cars"]


# ---------------------------------------------------------------- pages

def test_pages_never_repeat_or_skip_a_home(plugin):
    seen, offset = [], 0
    while offset is not None:
        page = plugin.search_homes(limit=3, offset=offset)
        seen += ids(page)
        offset = page["next_offset"]
    assert seen == ["h1", "h4", "h2", "h5", "h3", "h7", "h6"]


def test_page_size_is_kept_between_1_and_25(plugin):
    assert plugin.search_homes(limit=500)["query"]["limit"] == 25
    assert plugin.search_homes(limit=0)["showing"] == 1


def test_the_result_repeats_the_search_so_the_panel_can_turn_pages(plugin):
    query = plugin.search_homes(max_price=300000, min_garage_spaces=1, other_criteria=["quiet street"], limit=2)["query"]
    assert query == {"max_price": 300000, "min_garage_spaces": 1, "other_criteria": ["quiet street"],
                     "include_unknown": False, "sort": "price_low", "limit": 2, "offset": 0}


# ---------------------------------------------------------------- unknown is not the same as no

def test_a_missing_value_is_counted_not_treated_as_a_no(plugin):
    result = plugin.search_homes(min_bedrooms=3)
    assert ids(result) == ["h1", "h2", "h7", "h6"]
    assert result["could_not_check"] == {"bedrooms": 1}          # h3 lists no bedroom count


def test_unknown_homes_can_be_included_and_come_last_marked(plugin):
    result = plugin.search_homes(min_bedrooms=3, include_unknown=True)
    assert ids(result) == ["h1", "h2", "h7", "h6", "h3"]          # h3 is cheaper than h7 but comes last
    assert result["total_matches"] == 5 and result["unknown_matches"] == 1
    assert result["homes"][-1]["unknown"] == ["bedrooms"]
    assert all(home["unknown"] == [] for home in result["homes"][:-1])


def test_no_helper_columns_leak_into_a_home(plugin):
    home = plugin.search_homes(min_bedrooms=3, min_square_feet=1000, min_garage_spaces=1)["homes"][0]
    assert not [name for name in home if name.startswith("tested_")]


# ---------------------------------------------------------------- transit

def test_walk_to_any_train(plugin):
    result = plugin.search_homes(max_walk_minutes_to_train=10)
    assert ids(result) == ["h1", "h2", "h5"]
    assert result["could_not_check"] == {"transit": 1}            # h4 has no transit facts


def test_walk_to_a_named_line(plugin):
    assert ids(plugin.search_homes(train_line="red line", max_walk_minutes_to_train=15)) == ["h1", "h2"]
    # Metra names run together in its own data ("MetraElectric"), so spaces and capitals are ignored.
    assert ids(plugin.search_homes(train_line="metraelectric", max_walk_minutes_to_train=15)) == ["h2", "h5"]


def test_a_line_with_no_walk_limit_uses_15_minutes_and_says_so(plugin):
    result = plugin.search_homes(train_line="Red Line")
    assert ids(result) == ["h1", "h2"]
    assert "15 minutes was used" in result["note"]


def test_an_unknown_line_lists_the_real_ones(plugin):
    result = plugin.search_homes(train_line="Purple Line")
    assert result["total_matches"] == 0
    assert "Known lines: Metra Electric, Red Line" in result["note"]


def test_nearest_train_first(plugin):
    assert ids(plugin.search_homes(sort="nearest_train")) == ["h2", "h1", "h5", "h6", "h7", "h3", "h4"]   # h4 unknown, so last


def test_each_home_says_what_is_near_it(plugin):
    home = next(home for home in plugin.search_homes()["homes"] if home["id"] == "h2")
    stations = home["transit"]["train_stations"]
    assert [(station["name"], station["agency"], station["walk_minutes"]) for station in stations] == [("Beta", "Metra", 5), ("Alpha", "CTA", 12)]
    assert home["transit"]["bus_routes_nearby"] == "10"


def test_a_train_filter_without_transit_data_is_an_error_not_a_silent_pass(plugin):
    db = sqlite3.connect(plugin.DB_FILE)
    db.execute("DROP TABLE home_transit")
    db.commit()
    assert "load_transit.py" in plugin.search_homes(max_walk_minutes_to_train=10)["error"]


# ---------------------------------------------------------------- county records

def test_size_uses_the_county_where_the_listing_has_none(plugin):
    result = plugin.search_homes(min_square_feet=2000)
    assert ids(result) == ["h2", "h3", "h6"]                      # h2 and h6 only through their county size
    assert result["could_not_check"] == {"square_footage": 1}    # h4: no size anywhere
    by_id = {home["id"]: home for home in result["homes"]}
    assert by_id["h2"]["square_footage"] == 2400 and by_id["h2"]["from_county"] == ["square_footage"]
    assert by_id["h6"]["from_county"] == ["square_footage", "year_built"]
    assert by_id["h3"]["square_footage"] == 2500 and by_id["h3"]["from_county"] == ["year_built"]   # its own size is kept


def test_the_county_never_replaces_what_the_listing_says(plugin):
    h1 = plugin.search_homes(zip_code="60601")["homes"][0]
    assert h1["square_footage"] == 1200                           # the county says 1,100
    assert h1["county"]["square_feet"] == 1100
    assert "from_county" not in h1


def test_garage_filter(plugin):
    result = plugin.search_homes(min_garage_spaces=1)
    assert ids(result) == ["h1", "h2", "h7"]                      # h6 is known to have none
    assert result["could_not_check"] == {"garage": 3}            # h3, h4, h5: nobody knows
    assert ids(plugin.search_homes(min_garage_spaces=2)) == ["h1", "h7"]


def test_basement_filter(plugin):
    assert ids(plugin.search_homes(has_basement=True)) == ["h1", "h3"]           # full and partial
    assert ids(plugin.search_homes(has_basement=False)) == ["h2", "h7", "h6"]    # slab and crawl space
    assert plugin.search_homes(has_basement=True)["could_not_check"] == {"basement": 2}


def test_central_air_filter(plugin):
    assert ids(plugin.search_homes(has_central_air=True)) == ["h2", "h7"]
    assert ids(plugin.search_homes(has_central_air=False)) == ["h1", "h6"]
    assert plugin.search_homes(has_central_air=True)["could_not_check"] == {"central_air": 3}


def test_county_facts_on_a_home(plugin):
    homes = {home["id"]: home for home in plugin.search_homes()["homes"]}
    assert homes["h1"]["county"] == {"matched": "this home", "parcel": "11-11-111-111-0000", "tax_year": 2026, "year_built": 1950,
                                     "square_feet": 1100, "garage_spaces": 2.0, "basement": "Full", "central_air": False}
    assert homes["h4"]["county"] == {"matched": "the building only", "tax_year": 2026, "year_built": 1970, "units_in_building": 12}
    assert homes["h6"]["county"]["buildings_on_parcel"] == 2
    assert "county" not in homes["h5"]                            # never matched to a county record


def test_county_bedroom_counts_are_never_used(plugin):
    # The county table holds 9 bedrooms for every home. None of that may show up.
    for home in plugin.search_homes()["homes"]:
        assert home["bedrooms"] != 9 and "bedrooms" not in home.get("county", {})
    assert plugin.search_homes(min_bedrooms=9)["total_matches"] == 0


def test_without_county_data_the_new_filters_are_an_error_and_the_old_ones_still_work(plugin):
    db = sqlite3.connect(plugin.DB_FILE)
    db.execute("DROP TABLE home_county")
    db.commit()
    assert "load_county.py" in plugin.search_homes(min_garage_spaces=1)["error"]
    result = plugin.search_homes(min_square_feet=2000)
    assert ids(result) == ["h3"] and result["could_not_check"] == {"square_footage": 3}


# ---------------------------------------------------------------- things we cannot check

def test_requirements_we_cannot_check_are_carried_not_dropped(plugin):
    plain = plugin.search_homes(max_price=300000)
    result = plugin.search_homes(max_price=300000, other_criteria=["quiet street", "  Good   schools ", "QUIET STREET", ""])
    assert result["cannot_check"] == ["quiet street", "Good schools"]          # tidied, no repeats
    assert ids(result) == ids(plain)                                            # and they filter nothing
    assert result["criteria"][-2:] == [{"label": "quiet street", "status": "cannot_check"},
                                       {"label": "Good schools", "status": "cannot_check"}]


def test_they_are_kept_short_and_few(plugin):
    result = plugin.search_homes(other_criteria=["x" * 200] + [f"wish {number}" for number in range(20)])
    assert len(result["cannot_check"]) == 8 and len(result["cannot_check"][0]) == 60


def test_they_are_noted_once_per_search_with_no_ids(plugin):
    plugin.search_homes(other_criteria=["quiet street"], limit=3)
    plugin.search_homes(other_criteria=["quiet street"], limit=3, offset=3)     # turning the page is not a new ask
    lines = plugin.UNMET_FILE.read_text().splitlines()
    assert len(lines) == 1 and lines[0].split("\t")[1] == "quiet street"
