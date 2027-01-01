"""How load_county.py matches a listing to a county parcel, without talking to the county.
The county's answers are replaced by the small table below."""

import pytest

import load_county

# What the pretend county has on file: (pin, address as the county writes it, zip code).
ON_FILE = [
    ("25162090380000", "15 W 104TH PL HSE", "60628"),          # a house: the county adds "HSE"
    ("25162090390000", "15 W 104TH PLACE", "60628"),           # a different street that starts the same way
    ("17032220231003", "260 E CHESTNUT ST 303", "60611"),      # a condo: the unit follows the street
    ("17032220231200", "260 E CHESTNUT ST 3030", "60611"),
    ("17032220239001", "260 E CHESTNUT ST PU-1", "60611"),     # a parking space in the same building
    ("26083250380000", "10414 S AVENUE F", "60617"),
    ("20223250210000", "7010 S DR MARTIN LUTHER KING DR 1", "60637"),
    ("17100000010000", "100 N MAIN ST", "60601"),              # the same street address in two towns
    ("03290000020000", "100 N MAIN ST", "60004"),
    ("14324140140000", "1839 N DAYTON ST", "60614"),           # three separate parcels, no units yet
    ("14324140150000", "1839 N DAYTON ST", "60614"),
    ("11321040050000", "1535 W ESTES AVE", "60626"),
]


@pytest.fixture
def county(monkeypatch):
    """Answer address questions from ON_FILE, and remember what was asked."""
    asked = []

    def ask(dataset, select, where=None, limit=5000, keep=True):
        asked.append((select, where))
        start = where.split("like '")[1].split("%'")[0].replace("''", "'")
        return [{"pin": pin, "prop_address_full": address, "prop_address_zipcode_1": zip_code}
                for pin, address, zip_code in ON_FILE if address.startswith(start)]

    monkeypatch.setattr(load_county, "ask", ask)
    return asked


def home(address: str, zip_code: str) -> dict:
    return {"address": f"{address}, Chicago, IL {zip_code}", "zip_code": zip_code, "raw_json": "{}"}


def test_a_house_matches_its_one_parcel(county):
    found = load_county.find_in_county(home("15 W 104th Pl", "60628"), 2026)
    assert (found["match"], found["pin"], found["county_address"]) == ("exact", "25162090380000", "15 W 104TH PL HSE")


def test_a_condo_matches_by_unit_and_ignores_similar_units_and_parking(county):
    found = load_county.find_in_county(home("260 E Chestnut St, Apt 303", "60611"), 2026)
    assert (found["match"], found["pin"]) == ("exact", "17032220231003")


def test_a_unit_the_county_does_not_list_matches_the_building_only(county):
    found = load_county.find_in_county(home("260 E Chestnut St, Apt 9Z", "60611"), 2026)
    assert (found["match"], found["pin"], found["building"]) == ("building", None, "1703222023")


def test_the_zip_code_tells_two_towns_apart(county):
    assert load_county.find_in_county(home("100 N Main St", "60601"), 2026)["pin"] == "17100000010000"


def test_several_parcels_at_one_address_are_left_unmatched(county):
    assert load_county.find_in_county(home("1839 N Dayton St, Unit 204", "60614"), 2026)["match"] == "unclear"


def test_an_address_the_county_does_not_have(county):
    assert load_county.find_in_county(home("1409 E 71st Pl", "60619"), 2026)["match"] == "none"


def test_lettered_avenues_and_king_drive_are_tried_the_way_the_county_writes_them(county):
    assert load_county.find_in_county(home("10414 S Ave F", "60617"), 2026)["pin"] == "26083250380000"
    assert load_county.find_in_county(home("7010 S King Dr", "60637"), 2026)["pin"] == "20223250210000"


def test_a_unit_stuck_to_the_street_is_split_off(county):
    assert load_county.street_and_unit(home("1535 W Estes Ave Apt G", "60626")) == ("1535 W ESTES AVE", "G")
    assert load_county.find_in_county(home("1535 W Estes Ave Apt G", "60626"), 2026)["match"] == "building"


def test_owner_names_are_never_asked_for(county):
    load_county.find_in_county(home("15 W 104th Pl", "60628"), 2026)
    for select, _ in county:
        assert "owner" not in select and "mail" not in select


def test_a_quote_in_a_street_name_cannot_break_the_question(county):
    load_county.find_in_county(home("5 O'Brien Ct", "60607"), 2026)
    assert "like '5 O''BRIEN CT%'" in county[-1][1]


@pytest.mark.parametrize("listing, street, unit", [
    ("260 E. Chestnut St, Apt 303", "260 E CHESTNUT ST", "303"),
    ("1 E 8th St, Unit 1003", "1 E 8TH ST", "1003"),
    ("111 E Chestnut St, Ph Ab", "111 E CHESTNUT ST", "PHAB"),
    ("5149 S Wood St", "5149 S WOOD ST", ""),
])
def test_addresses_are_put_in_the_county_style(listing, street, unit):
    assert load_county.street_and_unit(home(listing, "60601")) == (street, unit)


def test_the_listing_service_own_address_parts_are_used_when_present():
    listing = {"address": "anything", "zip_code": "60622", "raw_json": '{"addressLine1": "1900 W. Fake St", "addressLine2": "Unit B"}'}
    assert load_county.street_and_unit(listing) == ("1900 W FAKE ST", "B")


@pytest.mark.parametrize("text, spaces", [("2 cars", 2.0), ("2.5 cars", 2.5), ("0 cars", 0.0), (None, None), ("", None)])
def test_garage_text_becomes_a_number(text, spaces):
    assert load_county.garage_spaces(text) == spaces


@pytest.mark.parametrize("text, answer", [("Central A/C", 1), ("No Central A/C", 0), (None, None), ("", None)])
def test_central_air_text_becomes_yes_no_or_unknown(text, answer):
    assert load_county.central_air(text) == answer


def test_numbers_arrive_as_text(county):
    assert load_county.number("1062.0") == 1062 and load_county.number("2026") == 2026
    assert load_county.number(None) is None and load_county.number("n/a") is None


def test_with_two_buildings_on_a_parcel_the_first_is_always_taken(monkeypatch):
    """The county sends one row per building, in no promised order. The answer must not depend on that order."""
    house = {"pin": "19031000010000", "year": "2026.0", "card": "1.0", "char_bsmt": "Full"}
    coach_house = {"pin": "19031000010000", "year": "2026.0", "card": "2.0", "char_bsmt": "Slab"}
    last_year = {"pin": "19031000010000", "year": "2025.0", "card": "1.0", "char_bsmt": "Old"}
    for order in ([house, coach_house, last_year], [coach_house, last_year, house], [last_year, coach_house, house]):
        monkeypatch.setattr(load_county, "ask", lambda *args, rows=order, **kwargs: rows)
        assert load_county.latest_rows("x54s-btds", "pin", "pin", ["19031000010000"], 2026)["19031000010000"]["char_bsmt"] == "Full"


def test_condo_facts_leave_out_parking_spaces(county):
    found = {"match": "exact", "pin": "17271290231027", "building": "1727129023", "county_address": "345 E EASTGATE PL 306"}
    condo = {"pin": "17271290231027", "year": "2026", "char_yrblt": "1966.0", "char_building_pins": "60", "char_building_non_units": "20"}
    facts = load_county.facts_for("home-1", found, houses={}, condos={"17271290231027": condo}, condo_buildings={})
    assert facts["year_built"] == 1966 and facts["units_in_building"] == 40 and facts["building_sqft"] is None
