#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

SMOKE_TEST=0
SKIP_LOCALES=0

usage() {
    cat <<'EOF'
Usage: macos/build_macos.sh [OPTIONS]

Build, ad-hoc sign, and archive CHIRP.app for macOS.

Options:
  --smoke-test     Verify the built CHIRP.app binary, architecture, and bundled data
  --skip-locales   Skip compiling translation .mo files
  -h, --help       Show this help message and exit

Environment variables:
  CHIRP_BUILD_VERSION  Version string for runtime chirp.CHIRP_VERSION,
                       Info.plist, and output archive (defaults to
                       chirp.CHIRP_VERSION)
  CHIRP_ARCH           Target architecture override (arm64 or x86_64;
                       defaults to host uname -m)
  PYTHON               Python interpreter to use (defaults to python3)
  CODESIGN_IDENTITY    Code signing identity for codesign (defaults to '-'
                       for ad-hoc signing)
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --smoke-test)
            SMOKE_TEST=1
            shift
            ;;
        --skip-locales)
            SKIP_LOCALES=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

cd "${REPO_ROOT}"

PYTHON="${PYTHON:-python3}"
CODESIGN_IDENTITY="${CODESIGN_IDENTITY:--}"

normalize_arch() {
    case "$1" in
        arm64|aarch64)
            echo "arm64"
            ;;
        x86_64|amd64)
            echo "x86_64"
            ;;
        *)
            return 1
            ;;
    esac
}

# Detect architecture
RAW_ARCH="${CHIRP_ARCH:-$(uname -m)}"
if ! ARCH="$(normalize_arch "${RAW_ARCH}")"; then
    echo "Unsupported macOS architecture: ${RAW_ARCH}" >&2
    exit 1
fi

HOST_RAW_ARCH="$(uname -m)"
if ! HOST_ARCH="$(normalize_arch "${HOST_RAW_ARCH}")"; then
    HOST_ARCH="${HOST_RAW_ARCH}"
fi

if [ "${ARCH}" != "${HOST_ARCH}" ]; then
    echo "Warning: cross-arch build (${HOST_ARCH} host -> ${ARCH} target) requires universal2 Python and wheels." >&2
    if [ "${SMOKE_TEST}" -eq 1 ] && [ "${ARCH}" = "arm64" ] && [ "${HOST_ARCH}" = "x86_64" ]; then
        echo "Error: --smoke-test cannot run arm64 binaries on an x86_64 Intel host." >&2
        exit 1
    fi
fi

# Locate msgfmt for compiling translations
if [ "${SKIP_LOCALES}" -eq 0 ]; then
    if ! command -v msgfmt >/dev/null 2>&1; then
        for gettext_bin in /opt/homebrew/opt/gettext/bin /usr/local/opt/gettext/bin; do
            if [ -x "${gettext_bin}/msgfmt" ]; then
                export PATH="${gettext_bin}:${PATH}"
                break
            fi
        done
    fi
    if ! command -v msgfmt >/dev/null 2>&1; then
        echo "Error: msgfmt not found. Install gettext (e.g. 'brew install gettext')." >&2
        exit 1
    fi

    echo "Compiling translation catalogs..."
    shopt -s nullglob
    stale_mo_files=(chirp/locale/*/LC_MESSAGES/CHIRP.mo)
    if [ "${#stale_mo_files[@]}" -gt 0 ]; then
        rm -f "${stale_mo_files[@]}"
    fi
    po_files=(chirp/locale/*.po)
    shopt -u nullglob
    if [ "${#po_files[@]}" -eq 0 ]; then
        echo "Error: no .po translation files found in chirp/locale/" >&2
        exit 1
    fi
    for po_file in "${po_files[@]}"; do
        lang="$(basename "${po_file}" .po)"
        mo_dir="chirp/locale/${lang}/LC_MESSAGES"
        mkdir -p "${mo_dir}"
        msgfmt --output-file="${mo_dir}/CHIRP.mo" "${po_file}"
    done
fi

export CHIRP_TARGET_ARCH="${ARCH}"

# Resolve build version
if [ -n "${CHIRP_BUILD_VERSION:-}" ]; then
    VERSION="${CHIRP_BUILD_VERSION}"
else
    VERSION="$("${PYTHON}" -c 'from chirp import CHIRP_VERSION; print(CHIRP_VERSION)')"
    export CHIRP_BUILD_VERSION="${VERSION}"
fi

if [[ ! "${VERSION}" =~ ^[A-Za-z0-9._-]+$ ]] || [[ "${VERSION}" == *..* ]]; then
    echo "Error: invalid CHIRP_BUILD_VERSION '${VERSION}'. Must match ^[A-Za-z0-9._-]+$ and not contain '..'." >&2
    exit 1
fi

# Locate PyInstaller
if "${PYTHON}" -m PyInstaller --version >/dev/null 2>&1; then
    PYINSTALLER_CMD=("${PYTHON}" -m PyInstaller)
elif command -v pyinstaller >/dev/null 2>&1; then
    PYINSTALLER_CMD=(pyinstaller)
else
    echo "Error: pyinstaller not found. Install it with '${PYTHON} -m pip install pyinstaller'." >&2
    exit 1
fi

echo "Building CHIRP.app (version=${VERSION}, arch=${ARCH})..."
"${PYINSTALLER_CMD[@]}" --noconfirm --clean macos/chirp.spec

APP_PATH="dist/CHIRP.app"
if [ ! -d "${APP_PATH}" ]; then
    echo "Error: expected bundle not found at ${APP_PATH}" >&2
    exit 1
fi

echo "Signing ${APP_PATH} (identity=${CODESIGN_IDENTITY})..."
for sign_dir in "${APP_PATH}/Contents/Frameworks" "${APP_PATH}/Contents/MacOS"; do
    [ -d "${sign_dir}" ] || continue
    while IFS= read -r -d '' bin_file; do
        if file -b "${bin_file}" | grep -q 'Mach-O'; then
            codesign --force --sign "${CODESIGN_IDENTITY}" "${bin_file}"
        fi
    done < <(find "${sign_dir}" -type f \( -name '*.dylib' -o -name '*.so' -o -perm -111 \) -print0)
done
codesign --force --sign "${CODESIGN_IDENTITY}" "${APP_PATH}"
codesign --verify --deep --strict "${APP_PATH}"

if [ "${SMOKE_TEST}" -eq 1 ]; then
    echo "Running smoke tests on ${APP_PATH}..."
    BIN_PATH="${APP_PATH}/Contents/MacOS/CHIRP"
    if [ ! -x "${BIN_PATH}" ]; then
        echo "Smoke test failed: ${BIN_PATH} is missing or not executable" >&2
        exit 1
    fi

    echo "Architecture check:"
    lipo -info "${BIN_PATH}"
    ACTUAL_ARCHS="$(lipo -archs "${BIN_PATH}")"
    if [ "${ACTUAL_ARCHS}" != "${ARCH}" ]; then
        echo "Smoke test failed: expected architecture '${ARCH}', got '${ACTUAL_ARCHS}' for ${BIN_PATH}" >&2
        exit 1
    fi

    if [ -d "${APP_PATH}/Contents/Frameworks" ]; then
        while IFS= read -r -d '' lib_file; do
            if file -b "${lib_file}" | grep -q 'Mach-O'; then
                LIB_ARCHS="$(lipo -archs "${lib_file}")"
                case " ${LIB_ARCHS} " in
                    *" ${ARCH} "*) ;;
                    *)
                        echo "Smoke test failed: ${lib_file} (${LIB_ARCHS}) does not include ${ARCH}" >&2
                        exit 1
                        ;;
                esac
            fi
        done < <(find "${APP_PATH}/Contents/Frameworks" -type f \( -name '*.so' -o -name '*.dylib' \) -print0)
    fi

    # Verify bundled resources, locales, and driver modules
    for rel_check in \
        "chirp/share/chirp.icns" \
        "chirp/stock_configs/US FRS and GMRS Channels.csv" \
        "chirp/drivers/generic_csv.py"
    do
        if [ -z "$(find "${APP_PATH}/Contents" -path "*/${rel_check}" -print -quit)" ]; then
            echo "Smoke test failed: missing bundled file ${rel_check}" >&2
            exit 1
        fi
    done

    if [ "${SKIP_LOCALES}" -eq 0 ]; then
        if [ -z "$(find "${APP_PATH}/Contents" -path "*/chirp/locale/*/LC_MESSAGES/CHIRP.mo" -print -quit)" ]; then
            echo "Smoke test failed: no compiled .mo translation files found in bundle" >&2
            exit 1
        fi
    fi

    # Verify CLI boot: --help exits 0; --version prints version and exits 1 (VersionAction)
    # CHIRP_TESTENV=1 prevents chirp.logger from redirecting stdout/stderr to ~/.chirp/debug.log
    CHIRP_TESTENV=1 "${BIN_PATH}" --help >/dev/null

    set +e
    VERSION_OUT="$(CHIRP_TESTENV=1 "${BIN_PATH}" --version 2>&1)"
    VERSION_RC=$?
    set -e
    echo "Version output (exit ${VERSION_RC}): ${VERSION_OUT}"
    if [ "${VERSION_RC}" -ne 0 ] && [ "${VERSION_RC}" -ne 1 ]; then
        echo "Smoke test failed: --version exited with unexpected status ${VERSION_RC}" >&2
        exit 1
    fi
    if ! echo "${VERSION_OUT}" | grep -Fq "CHIRP ${VERSION}"; then
        echo "Smoke test failed: --version output did not contain 'CHIRP ${VERSION}'" >&2
        exit 1
    fi

    # Verify full GUI startup (wx.App, wx.richtext, driver imports, MainLoop)
    SMOKE_HOME="$(mktemp -d)"
    SMOKE_LOG="${SMOKE_HOME}/smoke.log"
    SMOKE_PID=""

    cleanup_smoke() {
        if [ -n "${SMOKE_PID:-}" ] && kill -0 "${SMOKE_PID}" 2>/dev/null; then
            kill -TERM "${SMOKE_PID}" 2>/dev/null || true
            for _ in 1 2 3 4 5; do
                if ! kill -0 "${SMOKE_PID}" 2>/dev/null; then
                    break
                fi
                sleep 1
            done
            if kill -0 "${SMOKE_PID}" 2>/dev/null; then
                kill -KILL "${SMOKE_PID}" 2>/dev/null || true
            fi
            wait "${SMOKE_PID}" 2>/dev/null || true
        fi
        if [ -n "${SMOKE_HOME:-}" ] && [ -d "${SMOKE_HOME}" ]; then
            rm -rf "${SMOKE_HOME}"
        fi
    }
    trap cleanup_smoke EXIT INT TERM

    HOME="${SMOKE_HOME}" CHIRP_TESTENV=1 "${BIN_PATH}" >"${SMOKE_LOG}" 2>&1 &
    SMOKE_PID=$!

    for _ in $(seq 1 12); do
        if ! kill -0 "${SMOKE_PID}" 2>/dev/null; then
            set +e
            wait "${SMOKE_PID}"
            SMOKE_RC=$?
            set -e
            SMOKE_PID=""
            echo "Smoke test failed: CHIRP exited prematurely during GUI startup (exit ${SMOKE_RC})" >&2
            cat "${SMOKE_LOG}" >&2
            exit 1
        fi
        sleep 1
    done

    if grep -Fq "Traceback (most recent call last)" "${SMOKE_LOG}"; then
        echo "Smoke test failed: Python traceback detected during GUI startup" >&2
        cat "${SMOKE_LOG}" >&2
        exit 1
    fi

    cleanup_smoke
    SMOKE_PID=""
    SMOKE_HOME=""
    trap - EXIT INT TERM

    echo "Re-verifying code signature after smoke test..."
    codesign --verify --deep --strict "${APP_PATH}"

    echo "Smoke tests passed."
fi

ZIP_NAME="chirp-${VERSION}-macos-${ARCH}.app.zip"
ZIP_PATH="dist/${ZIP_NAME}"
SHA_PATH="${ZIP_PATH}.sha256"

rm -f "${ZIP_PATH}" "${SHA_PATH}"
echo "Packaging ${ZIP_PATH}..."
ditto -c -k --sequesterRsrc --keepParent "${APP_PATH}" "${ZIP_PATH}"
(
    cd dist
    shasum -a 256 "${ZIP_NAME}" > "${ZIP_NAME}.sha256"
)
echo "Created ${ZIP_PATH} and ${SHA_PATH}"
