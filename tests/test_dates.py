"""Month names stay English whatever the process locale is (Qt sets it from the environment)."""
import locale
from datetime import datetime

import pytest

from pspurp.core import dates, game_updates


@pytest.fixture
def romanian_time_locale():
    old = locale.setlocale(locale.LC_TIME)
    for name in ("ro_RO.UTF-8", "ro_RO.utf8", "de_DE.UTF-8", "de_DE.utf8", "fr_FR.UTF-8"):
        try:
            locale.setlocale(locale.LC_TIME, name)
            break
        except locale.Error:
            continue
    else:
        pytest.skip("no non-English locale installed")
    yield
    locale.setlocale(locale.LC_TIME, old)


def test_month_names_ignore_the_locale(romanian_time_locale):
    assert dates.mon(datetime(2026, 2, 1)) == "Feb"
    assert "Feb 2026" in game_updates.nice_date("2026-02-01T12:00:00Z")


def test_local_stamps_read_like_the_library_rows():
    assert dates.local_text("2025-06-11T14:02:33") == "11 Jun 2025"
    assert dates.local_text("2025-06-11T14:02:33", with_time=True) == "11 Jun 2025, 14:02"
    assert dates.local_text("") == "" and dates.local_text(None) == "" and dates.local_text("soon") == ""


def test_c_build_dates_parse_under_any_locale(romanian_time_locale):
    assert dates.parse_c_date("Dec  1 2026 12:34:17") == datetime(2026, 12, 1, 12, 34, 17)
    assert dates.parse_c_date("Foo 1 2026 12:34:17") is None and dates.parse_c_date("") is None
