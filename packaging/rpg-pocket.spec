# PyInstaller spec for RPG Pocket.
#   Windows: pyinstaller packaging/rpg-pocket.spec            -> dist/RPG-Pocket.exe (one file, windowed)
#   Linux:   RPGP_ONEDIR=1 pyinstaller packaging/rpg-pocket.spec -> dist/rpg-pocket/ (wrapped into an AppImage)
# Run packaging/fetch-tools.py first so rpg_pocket/bin/ holds ffmpeg + 7-Zip.
import os
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
PKG = ROOT / "rpg_pocket"
ONEDIR = os.environ.get("RPGP_ONEDIR") == "1"
WIN = sys.platform == "win32"

bin_files = [p for p in (PKG / "bin").iterdir() if p.is_file() and p.name != "README.txt"]
if not any(p.name.startswith("ffmpeg") for p in bin_files):
    raise SystemExit("rpg_pocket/bin has no ffmpeg: run packaging/fetch-tools.py first")

datas = [
    (str(PKG / "engine" / "EBOOT.PBP"), "rpg_pocket/engine"),
    (str(PKG / "engine" / "engine.json"), "rpg_pocket/engine"),
    (str(PKG / "assets"), "rpg_pocket/assets"),
    (str(PKG / "core" / "data"), "rpg_pocket/core/data"),
    (str(PKG / "runtimes"), "rpg_pocket/runtimes"),   # PSP players + RetroArch cores (+ licences), ~15 MB
] + [(str(p), "rpg_pocket/bin") for p in bin_files if p.suffix in (".txt",)]
binaries = [(str(p), "rpg_pocket/bin") for p in bin_files if p.suffix not in (".txt",)]

# Only QtCore/QtGui/QtWidgets are used; keep the rest of Qt (and other heavy stuff) out.
QT_UNUSED = [
    "Qt3DAnimation", "Qt3DCore", "Qt3DExtras", "Qt3DInput", "Qt3DLogic", "Qt3DRender", "QtBluetooth", "QtCharts",
    "QtConcurrent", "QtDataVisualization", "QtDBus", "QtDesigner", "QtGraphs", "QtHelp", "QtHttpServer",
    "QtLocation", "QtMultimedia", "QtMultimediaWidgets", "QtNetwork", "QtNetworkAuth", "QtNfc", "QtOpenGL",
    "QtOpenGLWidgets", "QtPdf", "QtPdfWidgets", "QtPositioning", "QtPrintSupport", "QtQml", "QtQuick", "QtQuick3D",
    "QtQuickControls2", "QtQuickWidgets", "QtRemoteObjects", "QtScxml", "QtSensors", "QtSerialBus", "QtSerialPort",
    "QtSpatialAudio", "QtSql", "QtStateMachine", "QtSvg", "QtSvgWidgets", "QtTest", "QtTextToSpeech", "QtUiTools",
    "QtWebChannel", "QtWebEngineCore", "QtWebEngineQuick", "QtWebEngineWidgets", "QtWebSockets", "QtWebView", "QtXml",
    "QtAxContainer",
]
excludes = ["PySide6." + m for m in QT_UNUSED] + [
    "tkinter", "unittest", "pytest", "pytestqt", "pydoc", "numpy", "IPython", "matplotlib", "PyInstaller",
]

a = Analysis(
    [str(PKG / "__main__.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=["py7zr", "rarfile"],
    excludes=excludes,
    noarchive=False,
)

# Drop Qt shared libraries / plugins that slipped in for the excluded modules.
DROP = ("Qt6Quick", "Qt6Qml", "Qt6Pdf", "Qt6Network", "Qt6Svg", "Qt6OpenGL", "Qt6VirtualKeyboard", "Qt6WebEngine",
        "Qt6Multimedia", "Qt6Designer", "Qt6Sql", "Qt6Test", "Qt6Positioning", "Qt6ShaderTools", "Qt6LabsAnimation",
        "/qml/", "\\qml\\", "translations", "qtvirtualkeyboard", "networkinformation", "tls/", "tls\\",
        "sqldrivers", "multimedia", "position", "qmltooling", "renderers", "sceneparsers", "assetimporters",
        "opengl32sw", "Qt6Pdf", "qpdf", "qsvg", "geometryloaders", "canbus", "texttospeech", "designer",
        # Qt plugins we don't need (the GTK theme plugin would also drag the whole host GTK stack in)
        "qgtk3", "eglfs", "egldeviceintegrations", "qlinuxfb", "qvnc", "qvkkhrdisplay", "qminimalegl",
        "plugins/generic", "plugins\\generic", "qtiff", "qwebp", "qicns", "qtga", "qwbmp",
        # host GTK/GLib-image stack pulled in only by qgtk3
        "libgtk-3", "libgdk-3", "libgdk_pixbuf", "libglycin", "libcairo", "libpango", "libatk", "libatspi",
        "libepoxy", "librsvg", "libcolord", "libcloudproviders", "libtinysparql", "libxml2", "libicudata.so.78",
        "libicuuc.so.78", "libicui18n.so.78", "libsystemd")


def keep(entry):
    name = entry[0]
    return not any(d.lower() in name.lower() for d in DROP)


a.binaries = [b for b in a.binaries if keep(b)]
a.datas = [d for d in a.datas if keep(d)]

pyz = PYZ(a.pure)
icon = str(PKG / "assets" / "icon.ico")

if ONEDIR:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="rpg-pocket", console=False, strip=False, upx=False)
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="rpg-pocket")
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="RPG-Pocket", console=False, icon=icon,
              strip=False, upx=False, runtime_tmpdir=None)
