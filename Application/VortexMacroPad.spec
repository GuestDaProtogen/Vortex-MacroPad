# -*- mode: python ; coding: utf-8 -*-
# PyInstaller recipe for "Vortex Macro Pad.exe". Run build_exe.bat (or:
#   python -m PyInstaller --noconfirm --clean VortexMacroPad.spec)
import os
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

HERE = os.path.dirname(os.path.abspath(SPEC))

datas = [(os.path.join(HERE, "Assets"), "Assets"), *collect_data_files("soundcard")]
binaries = []
hiddenimports = collect_submodules("discord")
# winrt loads winrt.windows.foundation from C++, so PyInstaller can't see it by itself
w_datas, w_bins, w_hidden = collect_all("winrt")
datas += w_datas
binaries += w_bins
hiddenimports += w_hidden

# Parts the app never uses. Qt pulls them in through optional plugins
# (touch input, virtual keyboard, network/TLS, PDF images), so they only cost size and start-up time.
EXCLUDES = ["tkinter", "cryptography", "PySide6.QtNetwork", "PySide6.QtQml", "PySide6.QtQuick",
            "PySide6.QtPdf", "PySide6.QtOpenGL", "PIL._avif", "PIL.AvifImagePlugin"]
DROP_FILES = ("opengl32sw.dll", "qt6network", "qt6quick", "qt6qml", "qt6pdf", "qt6virtualkeyboard",
              "qt6opengl", "qt6sensors")
DROP_DIRS = ("pyside6/translations/", "pyside6/qml/", "pyside6/plugins/generic/",
             "pyside6/plugins/networkinformation/", "pyside6/plugins/tls/",
             "pyside6/plugins/platforminputcontexts/", "pyside6/plugins/sensors/",
             "pyside6/plugins/imageformats/qpdf")


def keep(entry):
    dest = entry[0].replace("\\", "/").lower()
    name = dest.rsplit("/", 1)[-1]
    return not (name.startswith(DROP_FILES) or dest.startswith(DROP_DIRS))


a = Analysis(
    [os.path.join(HERE, "App.py")],
    pathex=[HERE],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=EXCLUDES,
    noarchive=False,
)
a.binaries = [e for e in a.binaries if keep(e)]
a.datas = [e for e in a.datas if keep(e)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="Vortex Macro Pad",
    icon=[os.path.join(HERE, "Assets", "icon.ico")],
    console=False,
    upx=False,
    debug=False,
    strip=False,
)
