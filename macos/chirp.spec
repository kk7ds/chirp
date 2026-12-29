# Copyright 2026 CHIRP Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import glob
import os
import re
import sys

from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from chirp import CHIRP_VERSION

def _apple_bundle_version(version_str):
    """Return an Apple-compliant 1-to-3-part numeric version string."""
    date_match = re.search(r'(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)', version_str)
    if date_match:
        return '.'.join(str(int(part)) for part in date_match.groups())
    dotted_match = re.search(
        r'(?<![A-Za-z0-9.])v?(\d+(?:\.\d+){1,2})(?![A-Za-z0-9.])',
        version_str,
    )
    if dotted_match:
        return '.'.join(
            str(int(part)) for part in dotted_match.group(1).split('.')
        )
    int_match = re.fullmatch(r'v?(\d+)', version_str.strip())
    if int_match:
        return str(int(int_match.group(1)))
    return '0.0.0'


build_version = os.environ.get('CHIRP_BUILD_VERSION') or CHIRP_VERSION
bundle_version = _apple_bundle_version(build_version)
icon_path = os.path.join(ROOT, 'chirp', 'share', 'chirp.icns')

os.makedirs(workpath, exist_ok=True)
version_hook_path = os.path.join(workpath, 'rthook_chirp_version.py')
with open(version_hook_path, 'w', encoding='utf-8') as hook_file:
    hook_file.write(
        f'import chirp\nchirp.CHIRP_VERSION = {build_version!r}\n'
    )

hiddenimports = (
    collect_submodules('chirp.drivers')
    + collect_submodules('chirp.sources')
    + collect_submodules('chirp.wxui')
    + [
        # wx._richtext imports wx._xml at the C/SIP level (invisible to AST analysis)
        'wx.xml',
        'wx._xml',
        # Optional --inspect flag imports wx.lib.inspection dynamically
        'wx.lib.inspection',
    ]
)

datas = [
    (
        os.path.join(ROOT, 'chirp', 'share', '*.png'),
        os.path.join('chirp', 'share'),
    ),
    (
        os.path.join(ROOT, 'chirp', 'share', 'chirp.icns'),
        os.path.join('chirp', 'share'),
    ),
    (
        os.path.join(ROOT, 'chirp', 'stock_configs', '*.csv'),
        os.path.join('chirp', 'stock_configs'),
    ),
]

# chirp.directory.import_drivers() globs drivers/*.py on non-win32 platforms;
# exclude __init__.py so it is not re-imported and compiled inside the bundle.
for driver_file in sorted(
    glob.glob(os.path.join(ROOT, 'chirp', 'drivers', '*.py'))
):
    if os.path.basename(driver_file) != '__init__.py':
        datas.append((driver_file, os.path.join('chirp', 'drivers')))

for mo_file in sorted(
    glob.glob(os.path.join(ROOT, 'chirp', 'locale', '*', 'LC_MESSAGES', '*.mo'))
):
    datas.append((mo_file, os.path.relpath(os.path.dirname(mo_file), ROOT)))

a = Analysis(
    [os.path.join(ROOT, 'chirpwx.py')],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[version_hook_path],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='CHIRP',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=(
        os.environ.get('CHIRP_TARGET_ARCH')
        or os.environ.get('CHIRP_ARCH')
        or None
    ),
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_path,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='CHIRP',
)

app = BUNDLE(
    coll,
    name='CHIRP.app',
    icon=icon_path,
    bundle_identifier='com.chirpmyradio.CHIRP',
    info_plist={
        'CFBundleName': 'CHIRP',
        'CFBundleDisplayName': 'CHIRP',
        'CFBundleIdentifier': 'com.chirpmyradio.CHIRP',
        'CFBundleShortVersionString': bundle_version,
        'CFBundleVersion': bundle_version,
        'CFBundleGetInfoString': build_version,
        'NSHighResolutionCapable': True,
        'LSMinimumSystemVersion': '11.0',
    },
)
