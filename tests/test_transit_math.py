"""The arithmetic behind "about N min walk". Walk times are estimates, and this is the whole estimate."""

import pytest

import load_transit


def test_distance_between_two_points():
    # One degree of latitude is about 111 km anywhere on earth.
    assert load_transit.meters_between(41.0, -87.6, 42.0, -87.6) == pytest.approx(111_195, rel=0.001)
    assert load_transit.meters_between(41.8, -87.6, 41.8, -87.6) == 0


def test_walk_minutes_add_a_detour_and_assume_a_steady_pace():
    # Streets are not straight lines: distance is multiplied by 1.3, then walked at 80 metres a minute.
    assert load_transit.walk_minutes(800) == 13
    assert load_transit.walk_minutes(400) == round(400 * load_transit.DETOUR / load_transit.WALK_METERS_PER_MINUTE)
    assert load_transit.walk_minutes(5) == 1          # never "0 minutes"
