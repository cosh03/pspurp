"""PSP clock over the link: automatic correction, the time-zone suggestion, the manual fix."""
import time
from types import SimpleNamespace

from pspurp.core import psp_clock
from pspurp.core.link_state import parse_hello
from pspurp.core.settings import Settings


class FakeClockFS:
    kind = "link"

    def __init__(self, utc, tz=0, dst=False, refuse=0):
        self.c = [utc, tz, dst]
        self.sets = []
        self.refuse = refuse          # the link's own rules: XE_BUSY / XE_OFF

    def get_clock(self):
        return SimpleNamespace(utc=self.c[0], tz_offset_min=self.c[1], dst=self.c[2])

    def set_clock(self, utc=None, tz_offset_min=None, dst=None, manual=False):
        from pspurp.core.psplink_transfer import TransferError
        if self.refuse == psp_clock.XE_BUSY or (self.refuse == psp_clock.XE_OFF and not manual):
            raise TransferError("refused", self.refuse)
        self.sets.append(dict(utc=utc, tz_offset_min=tz_offset_min, dst=dst, manual=manual))
        if utc is not None:
            self.c[0] = utc
        if tz_offset_min is not None:
            self.c[1] = tz_offset_min
        if dst is not None:
            self.c[2] = dst


def hello(running="launcher", clock_sync=1):
    return parse_hello(f"pspurp-hello=1\nrunning={running}\nclock_sync={clock_sync}\ngame=-\n")


PC = (120, False)


def test_auto_fix_only_when_allowed_and_on_the_home_screen(app_home):
    s = Settings()
    now = time.time()
    fs = FakeClockFS(int(now) - 14 * 365 * 86400, *PC)
    st = psp_clock.check(fs, hello(), s, now, PC)
    assert st.corrected and abs(fs.c[0] - now) < 5 and "14 years behind" in st.notice and not st.suggest_zone
    assert st.line == "PSP clock right."
    for h, setting in ((hello(running="game"), True), (hello(clock_sync=0), True), (hello(), False)):
        s.psp_clock_sync = setting
        fs = FakeClockFS(int(now) - 3600, *PC)
        st = psp_clock.check(fs, h, s, now, PC)
        assert not fs.sets and not st.corrected and "1 hour behind" in st.line
    s.psp_clock_sync = True
    fs = FakeClockFS(int(now) + 60, *PC)                   # within 2 minutes: left alone
    assert not psp_clock.check(fs, hello(), s, now, PC).corrected and not fs.sets


def test_zone_suggestion_is_asked_once_per_pc_zone(app_home):
    s = Settings()
    now = time.time()
    fs = FakeClockFS(int(now), 0, False)
    st = psp_clock.check(fs, hello(), s, now, PC)
    assert st.suggest_zone and "UTC+2" in st.suggestion and "UTC+0" in st.suggestion and not fs.sets
    psp_clock.remember(s, PC, False)
    assert not psp_clock.check(fs, hello(), s, now, PC).suggest_zone          # "no" is remembered
    assert psp_clock.check(fs, hello(), s, now, (60, True)).suggest_zone      # the PC's zone changed: ask again
    psp_clock.remember(s, PC, True)
    st = psp_clock.check(fs, hello(), s, now, PC)                              # "yes": kept in line
    assert st.corrected and fs.c[1:] == [120, False] and not st.suggest_zone
    assert Settings.load().extra[psp_clock.ZONE_KEY]["answer"] == "yes"


def test_manual_fix_ignores_clock_sync_but_needs_the_home_screen(app_home):
    s = Settings()
    s.psp_clock_sync = False
    fs = FakeClockFS(1300000000, 0, False)
    st = psp_clock.fix(fs, hello(clock_sync=0), s, zone=True, pc=PC)
    assert st.corrected and abs(fs.c[0] - time.time()) < 5 and fs.c[1:] == [120, False]
    fs = FakeClockFS(1300000000)
    st = psp_clock.fix(fs, hello(running="game"), s, pc=PC)
    assert st.error and not fs.sets


def test_model_checks_the_clock_on_link_connect_with_the_fake_psp(lib, card, app_home):
    from pspurp.core import cardfs, psplink_transfer as pt
    from pspurp.core.pending import PendingChanges
    from pspurp.core.psplink_fake import FakePsp
    (card / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
    fake = FakePsp(card)
    seen = []
    m = PendingChanges(lib, Settings(), on_change=seen.append)
    t = pt.PspTransfer.connect(fake.connector)
    try:
        m.link_connected(cardfs.link_cardfs(t), hello())
        assert m.wait_idle(30)
        assert "clock" in seen and m.clock.corrected and abs(fake.clock[0] - time.time()) < 5
        assert m.fix_clock(zone=True)
        deadline = time.time() + 10
        while seen.count("clock") < 2 and time.time() < deadline:
            time.sleep(0.02)
        assert m.clock.notice and not m.clock.error
    finally:
        m.close()
        t.close()


def test_link_refusals_become_friendly_texts(app_home):
    s = Settings()
    now = time.time()
    fs = FakeClockFS(int(now) - 3600, *PC, refuse=psp_clock.XE_OFF)       # launcher's clock_sync=0: quiet
    st = psp_clock.check(fs, hello(), s, now, PC)
    assert not st.error and not st.corrected and "1 hour behind" in st.line
    st = psp_clock.fix(fs, hello(), s, pc=PC)                              # the Fix button goes through
    assert st.corrected and fs.sets[-1]["manual"] is True
    fs = FakeClockFS(int(now) - 3600, *PC, refuse=psp_clock.XE_BUSY)
    st = psp_clock.fix(fs, hello(), s, pc=PC)
    assert st.error == psp_clock.ERRORS[psp_clock.XE_BUSY] and not st.can_fix
    assert parse_hello("pspurp-hello=1\nrunning=launcher\n").clock_sync          # missing line = on
