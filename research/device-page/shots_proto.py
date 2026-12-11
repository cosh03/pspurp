"""Offscreen renders of the device page prototype (pspurp/ui/device_page.py) in every demo state.
Usage: QT_QPA_PLATFORM=offscreen python research/device-page/shots_proto.py <outdir> [state...]"""
import os, sys, time
from pathlib import Path
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
out = Path(sys.argv[1] if len(sys.argv) > 1 else "shots/proto"); out.mkdir(parents=True, exist_ok=True)
only = set(sys.argv[2:])
from PySide6.QtWidgets import QApplication
app = QApplication([])
from pspurp.ui import theme
from pspurp.ui.device_page import DevicePage, OtherContentDialog
from pspurp.ui.device_model import DEMO_STATES, FakeDeviceModel


def settle(n=12):
    for _ in range(n):
        app.processEvents(); time.sleep(0.02)


def page_for(state, dark=True, size=(1180, 860)):
    theme.apply(app, dark=dark)
    dev = FakeDeviceModel(state)
    dev.psp.timer.stop(); dev.psp.auto_timer = False
    if state == "syncing":
        dev.psp.timer.stop()
        for _ in range(7): dev.psp.step()
    pg = DevicePage(dev); pg.resize(*size); pg.show(); settle()
    return dev, pg


def save(w, name):
    w.grab().save(str(out / f"{name}.png")); print(name)


for st in DEMO_STATES:
    if only and st not in only: continue
    dev, pg = page_for(st)
    save(pg, f"{st}-dark")
    if st == "usb-link":
        # full page (tall), details open, light theme, narrow window, each tab
        pg.resize(1180, 1500); settle(); save(pg, "usb-link-tall-dark")
        pg.resize(1180, 1500); pg.hero._toggle_details(); settle(); save(pg, "usb-link-details-dark")
        pg.hero._toggle_details()
        pg.tabs.setCurrentIndex(1); settle(); save(pg, "usb-link-tab-onpsp-dark")
        pg.tabs.setCurrentIndex(2); settle(); save(pg, "usb-link-tab-activity-dark")
        pg.tabs.setCurrentIndex(0)
        pg.resize(900, 1300); settle(); save(pg, "usb-link-narrow900-dark")
        pg.hero._fill_menu(); pg.hero.menu.popup(pg.mapToGlobal(pg.rect().center())); settle(); save(pg.hero.menu, "usb-link-more-menu-dark"); pg.hero.menu.hide()
        pg.close()
        d2, p2 = page_for(st, dark=False, size=(1180, 1300)); save(p2, "usb-link-tall-light"); p2.close()
    if st == "low-space":
        pg.resize(1180, 1100); settle(); save(pg, "low-space-tall-dark")
        dlg = OtherContentDialog(dev, pg); dlg.show(); settle()
        dlg.tree.topLevelItem(0).setCheckState(0, dlg.tree.topLevelItem(0).checkState(0).__class__.Checked); settle()
        save(dlg, "low-space-other-content-dark"); dlg.close()
    if st == "error":
        pg.tabs.setCurrentIndex(2); settle(); save(pg, "error-tab-activity-dark")
    pg.close(); pg.deleteLater(); settle(2)
print("done")
