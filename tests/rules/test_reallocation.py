"""Where an unexposed finding moves seats."""
from rules import reallocation

PAYLOAD = {"add_channel": "lowest_commission_unallocated",
           "exclude_integration_depth": "partial", "seats_pct_of_capacity": 20}
DIRECT = {"channel_id": "d", "name": "Direct website", "quota_seats": 14}


def _ch(id_, name, pct, depth="full", active=True):
    return {"id": id_, "name": name, "commission_pct": pct,
            "integration_depth": depth, "active": active}


CHANNELS = [_ch("d", "Direct website", 0), _ch("h", "Berlin hotel desk", 15),
            _ch("g", "GetYourGuide", 22), _ch("v", "Viator", 25, depth="partial")]


def test_seats_move_from_the_sole_channel_to_the_cheapest_new_one():
    out = reallocation.unexposed(PAYLOAD, [DIRECT], CHANNELS, 14)
    assert out["add_channel"] == "Berlin hotel desk"
    assert out["from_channel"] == "Direct website"
    assert out["seats"] == 3                     # 20% of 14 is 2.8, rounded up
    assert out["allocations"] == [
        {"channel_id": "d", "channel": "Direct website", "quota_seats": 11},
        {"channel_id": "h", "channel": "Berlin hotel desk", "quota_seats": 3}]


def test_a_switched_off_channel_is_never_proposed():
    channels = [c if c["id"] != "h" else {**c, "active": False} for c in CHANNELS]
    assert reallocation.unexposed(PAYLOAD, [DIRECT], channels, 14)["add_channel"] == "GetYourGuide"


def test_a_partly_integrated_channel_is_never_proposed():
    channels = [c for c in CHANNELS if c["id"] not in ("h", "g")]
    assert reallocation.unexposed(PAYLOAD, [DIRECT], channels, 14) is None


def test_no_move_without_exactly_one_channel_to_take_seats_from():
    hotel = {"channel_id": "h", "name": "Berlin hotel desk", "quota_seats": 4}
    assert reallocation.unexposed(PAYLOAD, [], CHANNELS, 14) is None
    assert reallocation.unexposed(PAYLOAD, [DIRECT, hotel], CHANNELS, 14) is None


def test_no_move_that_would_empty_the_source():
    assert reallocation.unexposed(PAYLOAD, [{**DIRECT, "quota_seats": 3}], CHANNELS, 14) is None


def test_an_unknown_selector_is_not_guessed():
    assert reallocation.unexposed({**PAYLOAD, "add_channel": "Viator"}, [DIRECT], CHANNELS, 14) is None
