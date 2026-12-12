"""The PSP's battery around a sync (core/battery.py): warn at <= 20 % on battery power, stop at <= 5 %."""
import time

from pspurp.core import battery
from pspurp.core.jobs import CancelToken
from pspurp.core.link_state import Hello


def test_warning_levels():
    assert battery.low_warning(None) == "" and battery.low_warning(-1) == ""       # unknown: no warning
    assert battery.low_warning(21) == ""
    w = battery.low_warning(20)
    assert "20%" in w and "charger" in w and "5%" in w
    assert battery.low_warning(12, charging=True) == "" and battery.low_warning(12, ac=True) == ""
    assert "right away" in battery.low_warning(5)
    assert battery.hello_warning(Hello(battery=15)) and not battery.hello_warning(Hello(battery=15, charging=True))
    assert battery.hello_warning(None) == "" and battery.hello_warning(Hello()) == ""


def test_stop_levels():
    assert battery.too_low(5) and battery.too_low(0)
    assert not battery.too_low(6) and not battery.too_low(None) and not battery.too_low(-1)
    assert not battery.too_low(3, charging=True) and not battery.too_low(3, ac=True)
    assert "4%" in battery.stop_message(4)


def test_watch_stops_when_the_level_drops_during_the_sync():
    levels = [Hello(battery=9), None, Hello(battery=6), Hello(battery=5)]
    tok = CancelToken()
    with battery.BatteryWatch(lambda: levels.pop(0) if len(levels) > 1 else levels[0], tok, every=0.01) as w:
        end = time.monotonic() + 5
        while not tok.cancelled and time.monotonic() < end:
            time.sleep(0.01)
    assert tok.cancelled and "5%" in w.reason


def test_watch_stops_at_once_and_never_on_the_charger():
    tok = CancelToken()
    with battery.BatteryWatch(lambda: Hello(battery=3), tok, every=60) as w:
        assert tok.cancelled and w.reason      # before the sync writes anything
    tok = CancelToken()

    def bad():
        raise OSError("torn")
    for read in (lambda: Hello(battery=2, charging=True), lambda: Hello(battery=2, ac=True), bad, lambda: None):
        with battery.BatteryWatch(read, tok, every=0.01) as w:
            time.sleep(0.05)
        assert not tok.cancelled and not w.reason


def test_big_wifi_sync_warns_above_the_low_level():
    """A WiFi sync that would run the battery down to STOP_PCT before it ends warns even at 50 %; the same size over
    USB, a small one, or on the charger doesn't."""
    big = 120 << 20                                   # ~14 min over WiFi: ~35 %
    need = battery.wifi_need_pct(big)
    assert 30 <= need <= 40 and battery.wifi_need_pct(0) == 0
    w = battery.low_warning(need + battery.STOP_PCT, nbytes=big, wifi=True)
    assert "WiFi" in w and f"{need}%" in w and "charger" in w
    assert battery.low_warning(need + battery.STOP_PCT + 1, nbytes=big, wifi=True) == ""
    assert battery.low_warning(30, nbytes=big) == ""                         # USB link: only the 20 % rule
    assert battery.low_warning(30, nbytes=1 << 20, wifi=True) == ""
    assert battery.low_warning(30, ac=True, nbytes=big, wifi=True) == ""
    assert "20%" in battery.low_warning(20, nbytes=big, wifi=True)           # the low-level text stays
    wifi = Hello(battery=30, raw={"link_via": "wifi"})
    assert "WiFi" in battery.hello_warning(wifi, big) and battery.hello_warning(wifi) == ""
    assert battery.hello_warning(Hello(battery=30), big) == ""
