# PyInstaller spec for PSPURP.
#   Windows: pyinstaller packaging/pspurp.spec            -> dist/PSPURP.exe (one file, windowed)
#   Linux:   PSPURP_ONEDIR=1 pyinstaller packaging/pspurp.spec -> dist/pspurp/ (wrapped into an AppImage)
# Run packaging/fetch-tools.py first so pspurp/bin/ holds ffmpeg + 7-Zip.
import os
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
PKG = ROOT / "pspurp"
ONEDIR = os.environ.get("PSPURP_ONEDIR") == "1"
WIN = sys.platform == "win32"

bin_files = [p for p in (PKG / "bin").iterdir() if p.is_file() and p.name != "README.txt"]
if not any(p.name.startswith("ffmpeg") for p in bin_files):
    raise SystemExit("pspurp/bin has no ffmpeg: run packaging/fetch-tools.py first")

datas = [
    (str(PKG / "engine" / "EBOOT.PBP"), "pspurp/engine"),
    (str(PKG / "engine" / "engine.json"), "pspurp/engine"),
    (str(PKG / "assets"), "pspurp/assets"),
    (str(PKG / "core" / "data"), "pspurp/core/data"),
    (str(PKG / "runtimes"), "pspurp/runtimes"),   # PSP players + RetroArch cores (+ licences), ~15 MB
    # the pinned Ren'Py converter + unrpyc: run as source by the worker process (PSPURP --renpy-worker)
    (str(PKG / "third_party" / "renpy_converter"), "pspurp/third_party/renpy_converter"),
] + [(str(p), "pspurp/bin") for p in bin_files if p.suffix in (".txt",)]
binaries = [(str(p), "pspurp/bin") for p in bin_files if p.suffix not in (".txt",)]

# Only QtCore/QtGui/QtWidgets plus QtNetwork/QtWebSockets (community chat) are used; keep the rest of Qt
# (and other heavy stuff) out.
QT_UNUSED = [
    "Qt3DAnimation", "Qt3DCore", "Qt3DExtras", "Qt3DInput", "Qt3DLogic", "Qt3DRender", "QtBluetooth", "QtCharts",
    "QtConcurrent", "QtDataVisualization", "QtDBus", "QtDesigner", "QtGraphs", "QtHelp", "QtHttpServer",
    "QtLocation", "QtMultimedia", "QtMultimediaWidgets", "QtNetworkAuth", "QtNfc", "QtOpenGL",
    "QtOpenGLWidgets", "QtPdf", "QtPdfWidgets", "QtPositioning", "QtPrintSupport", "QtQml", "QtQuick", "QtQuick3D",
    "QtQuickControls2", "QtQuickWidgets", "QtRemoteObjects", "QtScxml", "QtSensors", "QtSerialBus", "QtSerialPort",
    "QtSpatialAudio", "QtSql", "QtStateMachine", "QtSvg", "QtSvgWidgets", "QtTest", "QtTextToSpeech", "QtUiTools",
    "QtWebChannel", "QtWebEngineCore", "QtWebEngineQuick", "QtWebEngineWidgets", "QtWebView", "QtXml",
    "QtAxContainer",
]
excludes = ["PySide6." + m for m in QT_UNUSED] + [
    "tkinter", "unittest", "pytest", "pytestqt", "pydoc", "IPython", "matplotlib", "PyInstaller",
]

# UTF-8 mode: the Ren'Py converter (run by this exe as its worker) writes report.txt with the default encoding
UTF8 = [("X utf8", None, "OPTION")]

a = Analysis(
    [str(PKG / "__main__.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=["py7zr", "rarfile", "numpy", "pickletools", "codecs", "ast", "argparse", "concurrent.futures",
                   "multiprocessing", "inspect", "glob", "pspurp.core.renpy_worker"],
    excludes=excludes,
    noarchive=False,
)

# Drop Qt shared libraries / plugins that slipped in for the excluded modules.
DROP = ("Qt6Quick", "Qt6Qml", "Qt6Pdf", "Qt6NetworkAuth", "Qt6Svg", "Qt6OpenGL", "Qt6VirtualKeyboard", "Qt6WebEngine",
        "Qt6Multimedia", "Qt6Designer", "Qt6Sql", "Qt6Test", "Qt6Positioning", "Qt6ShaderTools", "Qt6LabsAnimation",
        "/qml/", "\\qml\\", "translations", "qtvirtualkeyboard", "networkinformation",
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
    exe = EXE(pyz, a.scripts, UTF8, exclude_binaries=True, name="pspurp", console=False, strip=False, upx=False)
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="pspurp")
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, UTF8, name="PSPURP", console=False, icon=icon,
              strip=False, upx=False, runtime_tmpdir=None)
