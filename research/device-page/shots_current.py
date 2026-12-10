"""Offscreen screenshots of the current PSP page (hub + embedded 'Your PSP' panel) in several states.
Usage: QT_QPA_PLATFORM=offscreen python research/device-page/shots_current.py <outdir>"""
import os, sys, tempfile, time
from pathlib import Path
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
out = Path(sys.argv[1] if len(sys.argv) > 1 else "shots"); out.mkdir(parents=True, exist_ok=True)
tmp = Path(tempfile.mkdtemp()); os.environ["PSPURP_HOME"] = str(tmp / "home")
from PySide6.QtWidgets import QApplication
app = QApplication([])
from pspurp.core import Library, Settings, import_game
from pspurp.core.psp_device import PspInfo, DeviceReport, Connection, MODELS
from pspurp.ui import theme
from pspurp.ui.context import AppContext
from pspurp.ui import main_window as mw
from pspurp.ui.psp_model import FakePspModel, PspStatus, LINK, USB, demo_changes, HistoryEntry, OnPspRow
from conftest import make_game
GB = 1024 ** 3
STATE = {}
def model_for():
    m = FakePspModel(STATE["status"], STATE.get("changes", []), auto_timer=False) if "auto_timer" in FakePspModel.__init__.__code__.co_varnames else FakePspModel(STATE["status"], STATE.get("changes", []))
    m.set_dev_link = lambda *_a: None
    for k, v in STATE.get("extra", {}).items():
        setattr(m, k, v)
    return m
mw.MainWindow._make_psp_model = lambda self: model_for()
def shoot(name, dark, status, changes=(), extra=None, prep=None, size=(1180, 860)):
    if (out / f"{name}-{'dark' if dark else 'light'}.png").exists(): return
    theme.apply(app, dark=dark)
    s = Settings(); s.library_dir = str(tmp / "lib"); s.check_updates = False; s.save()
    ctx = AppContext(s, Library(tmp / "lib"))
    if not list((tmp / "lib").glob("*")):
        for t in ("Yume Nikki", "The Mountain"):
            import_game(make_game(tmp / ("src-" + t), t), ctx.library)
    STATE.clear(); STATE.update(status=status, changes=list(changes), extra=extra or {})
    win = mw.MainWindow(ctx); win.resize(*size); win.show(); win.show_page(2)
    if prep: prep(win)
    for _ in range(10): app.processEvents(); time.sleep(0.03)
    win.grab().save(str(out / f"{name}-{'dark' if dark else 'light'}.png"))
    # whole scrolled page too
    page = win.psp_hub; page.resize(page.width(), max(page.height(), page.sizeHint().height()))
    win.close(); win.deleteLater(); app.processEvents()
def panel(win, kind="usb"):
    rep = DeviceReport(model_code=2, model_name="PSP-2000 (Slim)", ram_mb=64, firmware="6.61", cfw_name="ARK-4",
                       cfw_family="ark", permanent=True, how="cIPL", battery_percent=72, ac_power=False,
                       user_free_kb=821 * 1024, unix_time=int(time.time()) - 600)
    model = MODELS[1]
    info = PspInfo(model, "6.61", rep, False)
    win.psp.psp_panel.show_info(Path("/media/PSP"), info, Connection(kind=kind, product="PSP Type A", detail="Sony PSP (054c:01c8)"))
linked = lambda **kw: PspStatus(**{**dict(connection=LINK, ever_connected=True, battery=72, free_bytes=821 * 1024**2,
                                          total_bytes=3826 * 1024**2, card_label="PSPURP"), **kw})
for dark in (True, False):
    shoot("01-never", dark, PspStatus())
    if not dark: continue
    shoot("02-offline-pending", dark, PspStatus(ever_connected=True, last_seen=time.time() - 7200), demo_changes()[:3])
    shoot("03-link", dark, linked(running="Yume Nikki"), demo_changes(), prep=panel)
    shoot("04-usb", dark, linked(connection=USB, battery=None, card_folder="/media/PSP"), demo_changes(), prep=lambda w: panel(w, "usb"))
    shoot("05-plugged-closed", dark, PspStatus(ever_connected=True, storage_closed=True))
    shoot("06-link-nolink", dark, linked(connection=USB, no_link=True, card_folder="/media/PSP"), demo_changes()[:2])
    def syncing(win):
        panel(win); win.psp_model.sync()
        for _ in range(3): win.psp_model.step()
    shoot("07-syncing", dark, linked(), demo_changes(), prep=syncing)
    shoot("08-error", dark, linked(), demo_changes()[:2], prep=lambda w: w.psp_model.set_error("The PSP stopped answering (link timeout)."))
    shoot("09-tall-link", dark, linked(), demo_changes(), prep=panel, size=(1180, 1800))
print("ok", sorted(p.name for p in out.iterdir()))
