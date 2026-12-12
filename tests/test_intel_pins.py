"""Intel Mission screen reading (ksbot/rewards/intel_pins.py), validated on the real private captures
(never committed; tests skip when an image is absent, KSBOT_REQUIRE_FIXTURES=1 turns that into a failure):
intel_mission_claim_all_native (8 pins, one with the finished tick, the top-right counter, the timer, the
"a/b" progress), intel_rewards_popup_native and city_intel_bubble_native (not the Intel screen).

What the capture shows is asserted; what it does not show (the glyph of a pin, what the top-right counter
means) is asserted to be NOT claimed: a pin has no kind and the counter is only `counter_top_right`."""
from datetime import timedelta

from ksbot import intel_deploy as D
from ksbot.rewards import intel_pins as IP
from test_rewards import native

NATIVE = ["intel_mission_claim_all_native", "intel_rewards_popup_native", "city_intel_bubble_native"]


def read():
    return IP.parse_intel_screen(native("intel_mission_claim_all_native"))


def test_counters_timer_and_progress_are_read():
    scr = read()
    assert scr is not None
    assert scr.counter_top_right == 343
    assert scr.progress == (16, 70)
    assert scr.refreshes_in == timedelta(minutes=57, seconds=55)


def test_all_eight_pins_are_found_by_colour():
    pins = read().pins
    assert len(pins) == 8
    assert sorted(p.colour for p in pins) == ["blue"] * 4 + ["purple"] * 4 or \
        sorted(p.colour for p in pins).count("blue") == 5
    assert sum(p.colour == "blue" for p in pins) == 5 and sum(p.colour == "purple" for p in pins) == 3


def test_exactly_one_pin_has_the_finished_tick_and_it_is_the_blue_tent_pin():
    done = [p for p in read().pins if p.done]
    assert len(done) == 1 and done[0].colour == "blue"
    x, y, w, h = done[0].box
    assert abs(x + w // 2 - 167) < 12 and abs(y - 479) < 12  # the pin left of the castle


def test_two_pins_are_reported_as_partly_covered():
    covered = [p for p in read().pins if p.occluded]
    assert len(covered) == 2
    assert all(not p.done for p in covered)


def test_tap_target_is_a_small_intel_pin_nav_box_inside_the_pin():
    frame = native("intel_mission_claim_all_native")
    for p in read().pins:
        t = p.tap_target(frame.id)
        assert (t.kind, t.name, t.frame_id) == ("nav", "intel_pin", frame.id)
        x, y, w, h = t.box
        px, py, pw, ph = p.box
        assert px <= x and x + w <= px + pw and py <= y and y + h <= py + ph


def test_pins_carry_no_kind():
    """The glyph (bear, tent, crossed swords) is not read: IntelPin has no such field."""
    assert not hasattr(read().pins[0], "glyph") and not hasattr(read().pins[0], "kind")


def test_other_screens_are_not_read_as_the_intel_screen():
    assert IP.parse_intel_screen(native("intel_rewards_popup_native")) is None
    assert IP.parse_intel_screen(native("city_intel_bubble_native")) is None


def test_the_only_shipped_reader_knows_no_pin_kind_and_no_stamina_so_nothing_is_eligible_to_deploy():
    reader = D.MapOnlyReader()
    fields = reader.read(native("intel_mission_claim_all_native"))
    assert fields.kind is D.Kind.INTEL_MAP and len(fields.pins) == 8 and fields.stamina is None
    assert all(p.glyph is None for p in fields.pins) and not any(D.pin_eligible(p) for p in fields.pins)
    assert reader.read(native("intel_rewards_popup_native")).kind is D.Kind.UNKNOWN
