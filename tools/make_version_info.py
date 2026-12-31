# -*- coding: utf-8 -*-
"""
Writes the Windows "file properties" resource (name, version, description) that build_exe.ps1
embeds into MagnetDownloader.exe.  The version comes from APP_VERSION in torrent_downloader.py.

Run:  python tools/make_version_info.py <output file>
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TEMPLATE = """# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=({a}, {b}, {c}, 0),
    prodvers=({a}, {b}, {c}, 0),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [StringStruct('CompanyName', ''),
         StringStruct('FileDescription', 'Magnet Downloader'),
         StringStruct('FileVersion', '{a}.{b}.{c}.0'),
         StringStruct('InternalName', 'MagnetDownloader'),
         StringStruct('OriginalFilename', 'MagnetDownloader.exe'),
         StringStruct('ProductName', 'Magnet Downloader'),
         StringStruct('ProductVersion', '{a}.{b}.{c}.0')])
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


def app_version() -> tuple:
    text = (ROOT / "torrent_downloader.py").read_text(encoding="utf-8")
    m = re.search(r'^APP_VERSION\s*=\s*"(\d+)\.(\d+)\.(\d+)"', text, re.M)
    return tuple(int(x) for x in m.groups()) if m else (1, 0, 0)


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: make_version_info.py <output file>")
    a, b, c = app_version()
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(TEMPLATE.format(a=a, b=b, c=c), encoding="utf-8")
    print(f"version {a}.{b}.{c} -> {out}")


if __name__ == "__main__":
    main()
