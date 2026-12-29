# macOS Packaging

This directory contains the PyInstaller specification and build script for creating native `CHIRP.app` bundles on macOS (`arm64` and `x86_64`).

## Prerequisites

- macOS 11.0 or newer with Xcode Command Line Tools (`codesign`, `ditto`, `lipo`, `shasum`)
- Python >= 3.10
- `gettext` (provides `msgfmt` for compiling `.mo` translations):
  ```sh
  brew install gettext
  ```
- CHIRP runtime dependencies, `wxPython`, and `pyinstaller>=6.10,<7`:
  ```sh
  python3 -m pip install -e ".[wx]" "pyinstaller>=6.10,<7"
  ```
  (On Python < 3.14 on macOS, install `-e .` with `"wxPython>=4.2.1,<4.3"` and `"pyinstaller>=6.10,<7"`, as `pyproject.toml` pins `wxPython==4.2.0` which lacks macOS 3.12 wheels and `4.3.x` pulls in `numpy`.)

## Building Locally

Run from the repository root:

```sh
./macos/build_macos.sh --smoke-test
```

Options and environment variables:

- `--smoke-test`: Verifies `dist/CHIRP.app/Contents/MacOS/CHIRP` launches, matches the host architecture, and includes bundled resources, locales, and driver modules.
- `--skip-locales`: Skips compiling translation `.mo` files with `msgfmt`.
- `PYTHON`: Python interpreter to use for the build (defaults to `python3`).
- `CODESIGN_IDENTITY`: Code signing identity passed to `codesign` (defaults to `-` for ad-hoc signing).
- `CHIRP_BUILD_VERSION`: Sets `chirp.CHIRP_VERSION` at runtime, `CFBundleGetInfoString` (plus a normalized numeric `CFBundleShortVersionString` / `CFBundleVersion` in `Info.plist`), and the output archive name (defaults to `chirp.CHIRP_VERSION`).
- `CHIRP_ARCH`: Target architecture override (`arm64` or `x86_64`; defaults to host `uname -m`). Cross-arch `CHIRP_ARCH` overrides require `universal2` Python and `universal2` wheels, and running `--smoke-test` on a cross-arch build requires host compatibility (e.g., Rosetta 2 for `x86_64` on Apple Silicon).

Outputs are written to `dist/`:

- `dist/CHIRP.app` (ad-hoc signed application bundle)
- `dist/chirp-<version>-macos-<arch>.app.zip`
- `dist/chirp-<version>-macos-<arch>.app.zip.sha256`

## Gatekeeper / Quarantine

Ad-hoc signed CI artifacts downloaded via a web browser on macOS 15+ are marked with a quarantine attribute and blocked by Gatekeeper on first launch. To allow the app to run, either:

- Open **System Settings → Privacy & Security** and click **Open Anyway** after attempting to launch `CHIRP.app`, or
- Clear the quarantine attribute from the bundle in Terminal:
  ```sh
  xattr -cr CHIRP.app
  ```

## Architectures (`arm64` and `x86_64`)

`macos/build_macos.sh` detects the host architecture via `uname -m` (`arm64` on Apple Silicon, `x86_64` on Intel) and builds a native bundle for that architecture. In GitHub Actions (`.github/workflows/macos-build.yaml`), both architectures are built natively using `macos-15` (`arm64`) and `macos-15-intel` (`x86_64`). Note that `macos-15-intel` is GitHub's final Intel macOS runner image (scheduled for retirement in November 2027).
