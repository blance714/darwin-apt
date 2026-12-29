#!/usr/bin/env bash
# Cross-compile Node.js for rootless tvOS arm64 using seeded Procursus,
# producing:
#   1. $OUT_DIR/mise/node/v<ver>/node-v<ver>-tvos-arm64.tar.xz + SHASUMS256.txt
#   2. $OUT_DIR/node-meta.json (for merging into mise/node/index.json)
#   3. Optionally (when BUILD_APT=true): $OUT_DIR/debs/*.deb (nodejs, libnode<ABI>, libnode-dev)

set -euo pipefail
umask 022

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PROCURSUS_DIR="${PROCURSUS_DIR:?PROCURSUS_DIR is required}"
NODE_VERSION="${NODE_VERSION:?NODE_VERSION is required (e.g. 22.24.0)}"
NODE_VERSION="${NODE_VERSION#v}"
BUILD_APT="${BUILD_APT:-false}"
OUT_DIR="${OUT_DIR:?OUT_DIR is required}"

MEMO_TARGET="${MEMO_TARGET:-appletvos-arm64-rootless}"
MEMO_CFVER="${MEMO_CFVER:-5000}"

# Optional upstream metadata passed from check_upstream.py matrix
NODE_DATE="${NODE_DATE:-$(date -u +%Y-%m-%d)}"
NODE_NPM="${NODE_NPM:-}"
NODE_V8="${NODE_V8:-}"
NODE_LTS="${NODE_LTS:-false}"
NODE_SECURITY="${NODE_SECURITY:-false}"

export PATH="/opt/homebrew/opt/file-formula/bin:/opt/homebrew/opt/gettext/bin:/opt/homebrew/opt/ncurses/bin:/opt/homebrew/opt/gpatch/libexec/gnubin:/opt/homebrew/opt/make/libexec/gnubin:/opt/homebrew/opt/m4/bin:/opt/homebrew/opt/bison/bin:/opt/homebrew/opt/flex/bin:/opt/homebrew/opt/gnu-tar/libexec/gnubin:/opt/homebrew/opt/gnu-sed/libexec/gnubin:/opt/homebrew/opt/grep/libexec/gnubin:/opt/homebrew/opt/findutils/libexec/gnubin:/opt/homebrew/opt/coreutils/libexec/gnubin:/opt/homebrew/bin:/usr/local/bin:$PATH"

SDK_VER="$(xcrun --sdk appletvos --show-sdk-version)"
echo "[build-node] Node v${NODE_VERSION} | target=${MEMO_TARGET} cfver=${MEMO_CFVER} tvOS SDK=${SDK_VER} | BUILD_APT=${BUILD_APT}"

cd "$PROCURSUS_DIR"

# 1. Initialize Procursus build directories & SDK stubs
gmake \
  MEMO_CI_MINIMAL=1 \
  MEMO_TARGET="$MEMO_TARGET" \
  MEMO_CFVER="$MEMO_CFVER" \
  APPLETVOS_DEPLOYMENT_TARGET="$SDK_VER" \
  setup

# 2. Seed prebuilt runtime + -dev .debs from R2 into build_base/
python3 "$SCRIPT_DIR/seed_procursus_base.py" \
  --procursus-dir "$PROCURSUS_DIR" \
  --target "$MEMO_TARGET" \
  --cfver "$MEMO_CFVER"

# 3. Download, extract, and patch Node.js source
BUILD_WORK="$PROCURSUS_DIR/build_work/$MEMO_TARGET/$MEMO_CFVER"
BUILD_STAGE="$PROCURSUS_DIR/build_stage/$MEMO_TARGET/$MEMO_CFVER"
BUILD_DIST_DIR="$PROCURSUS_DIR/build_dist/$MEMO_TARGET/$MEMO_CFVER"

rm -rf "$BUILD_WORK/nodejs" "$BUILD_STAGE/nodejs"
gmake \
  MEMO_CI_MINIMAL=1 \
  MEMO_TARGET="$MEMO_TARGET" \
  MEMO_CFVER="$MEMO_CFVER" \
  APPLETVOS_DEPLOYMENT_TARGET="$SDK_VER" \
  NODEJS_VERSION="$NODE_VERSION" \
  nodejs-setup

# 4. Auto-detect NODE_MODULE_VERSION (ABI: 115 for Node 20, 127 for Node 22, 137 for Node 24, ...)
NODEJS_ABI="$(grep -E '^#define[[:space:]]+NODE_MODULE_VERSION[[:space:]]+[0-9]+' "$BUILD_WORK/nodejs/src/node_version.h" | awk '{print $3}')"
if [ -z "$NODEJS_ABI" ]; then
  echo "ERROR: Could not detect NODE_MODULE_VERSION from src/node_version.h" >&2
  exit 1
fi
echo "[build-node] Auto-detected NODEJS_ABI=${NODEJS_ABI} for Node v${NODE_VERSION}"

# 5. Cross-compile & stage Node.js
gmake \
  MEMO_CI_MINIMAL=1 \
  MEMO_TARGET="$MEMO_TARGET" \
  MEMO_CFVER="$MEMO_CFVER" \
  APPLETVOS_DEPLOYMENT_TARGET="$SDK_VER" \
  NODEJS_VERSION="$NODE_VERSION" \
  NODEJS_ABI="$NODEJS_ABI" \
  nodejs

# Verify libnode.<ABI>.dylib exists in stage
STAGE_PREFIX="$BUILD_STAGE/nodejs/var/jb/usr"
if [ ! -f "$STAGE_PREFIX/lib/libnode.${NODEJS_ABI}.dylib" ]; then
  FOUND_LIB="$(ls "$STAGE_PREFIX/lib"/libnode.*.dylib 2>/dev/null | head -n1 || true)"
  if [ -n "$FOUND_LIB" ]; then
    NODEJS_ABI="$(basename "$FOUND_LIB" | sed -E 's/^libnode\.([0-9]+)\.dylib$/\1/')"
    echo "[build-node] Adjusted NODEJS_ABI=${NODEJS_ABI} from staged library"
  else
    echo "ERROR: Staged libnode.<ABI>.dylib not found under $STAGE_PREFIX/lib" >&2
    exit 1
  fi
fi

# 6. Package mise tarball: mise/node/v<ver>/node-v<ver>-tvos-arm64.tar.xz + SHASUMS256.txt
MISE_VER_DIR="$OUT_DIR/mise/node/v${NODE_VERSION}"
mkdir -p "$MISE_VER_DIR"

TAR_STAGE="$(mktemp -d "$OUT_DIR/.tar-stage.XXXXXX")"
trap 'rm -rf "$TAR_STAGE"' EXIT
PKG_ROOT="$TAR_STAGE/node-v${NODE_VERSION}-tvos-arm64"
mkdir -p "$PKG_ROOT/bin" "$PKG_ROOT/lib" "$PKG_ROOT/include" "$PKG_ROOT/share"

cp -a "$STAGE_PREFIX/bin/." "$PKG_ROOT/bin/"
cp -a "$STAGE_PREFIX/include/." "$PKG_ROOT/include/"
cp -a "$STAGE_PREFIX/lib/libnode.${NODEJS_ABI}.dylib" "$PKG_ROOT/lib/"
ln -sf "libnode.${NODEJS_ABI}.dylib" "$PKG_ROOT/lib/libnode.dylib"
cp -a "$STAGE_PREFIX/lib/node_modules" "$PKG_ROOT/lib/"
if [ -d "$STAGE_PREFIX/share/man" ]; then
  cp -a "$STAGE_PREFIX/share/man" "$PKG_ROOT/share/"
fi
if [ -d "$STAGE_PREFIX/share/doc" ]; then
  cp -a "$STAGE_PREFIX/share/doc" "$PKG_ROOT/share/"
fi

# Ensure @loader_path/../lib and /var/jb/usr/lib rpaths are present so standalone mise install finds libnode & /var/jb/usr/lib deps
ensure_rpath() {
  local bin="$1"
  local rpath="$2"
  if ! otool -l "$bin" | grep -q "path ${rpath} "; then
    install_name_tool -add_rpath "$rpath" "$bin"
  fi
}
ensure_rpath "$PKG_ROOT/bin/node" "@loader_path"
ensure_rpath "$PKG_ROOT/bin/node" "@loader_path/../lib"
ensure_rpath "$PKG_ROOT/bin/node" "/var/jb/usr/lib"

# Re-sign Mach-O binaries with ldid using Procursus entitlements
# Merge general.xml + nodejs.xml for bin/node to match Procursus SIGN behavior
python3 - \
  "$PROCURSUS_DIR/build_misc/entitlements/general.xml" \
  "$PROCURSUS_DIR/build_misc/entitlements/nodejs.xml" \
  "$TAR_STAGE/merged-nodejs.xml" <<'PY'
import pathlib, plistlib, sys

general_path, nodejs_path, out_path = [pathlib.Path(p) for p in sys.argv[1:4]]
with general_path.open("rb") as f:
    general = plistlib.load(f)
with nodejs_path.open("rb") as f:
    nodejs = plistlib.load(f)
merged = {**general, **nodejs}
with out_path.open("wb") as f:
    plistlib.dump(merged, f, fmt=plistlib.FMT_XML, sort_keys=False)
PY
LDID_BIN="$(command -v ldid)"
"$LDID_BIN" -S"$PROCURSUS_DIR/build_misc/entitlements/general.xml" "$PKG_ROOT/lib/libnode.${NODEJS_ABI}.dylib"
"$LDID_BIN" -S"$TAR_STAGE/merged-nodejs.xml" "$PKG_ROOT/bin/node"

TAR_NAME="node-v${NODE_VERSION}-tvos-arm64.tar.xz"
DARWIN_ALIAS="node-v${NODE_VERSION}-darwin-arm64.tar.xz"
tar -C "$TAR_STAGE" -cJf "$MISE_VER_DIR/$TAR_NAME" "node-v${NODE_VERSION}-tvos-arm64"

SHA256="$(shasum -a 256 "$MISE_VER_DIR/$TAR_NAME" | awk '{print $1}')"
cat > "$MISE_VER_DIR/SHASUMS256.txt" <<EOF
${SHA256}  ${TAR_NAME}
${SHA256}  ${DARWIN_ALIAS}
EOF
echo "[build-node] Built $MISE_VER_DIR/$TAR_NAME (SHA256=${SHA256})"

# Write metadata JSON for merging into mise/node/index.json
python3 - "$OUT_DIR/node-meta.json" "$NODE_VERSION" "$NODE_DATE" "$NODE_NPM" "$NODE_V8" "$NODEJS_ABI" "$NODE_LTS" "$NODE_SECURITY" <<'PY'
import json, pathlib, sys

out_path, ver, date, npm, v8, abi, lts_raw, sec_raw = sys.argv[1:9]
if lts_raw.lower() == "false" or lts_raw == "":
    lts = False
elif lts_raw.lower() == "true":
    lts = True
else:
    lts = lts_raw

meta = {
    "version": f"v{ver}",
    "date": date,
    "files": ["tvos-arm64", "osx-arm64-tar"],
    "npm": npm,
    "v8": v8,
    "uv": "1.53.0",
    "zlib": "1.2.12",
    "openssl": "4.0.4",
    "modules": str(abi),
    "lts": lts,
    "security": sec_raw.lower() == "true",
}
pathlib.Path(out_path).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
PY

# 7. Optionally build APT .deb packages (nodejs, libnode<ABI>, libnode-dev)
if [ "$BUILD_APT" = "true" ]; then
  echo "[build-node] Packaging APT .debs (nodejs, libnode${NODEJS_ABI}, libnode-dev) ..."
  gmake \
    MEMO_CI_MINIMAL=1 \
    MEMO_TARGET="$MEMO_TARGET" \
    MEMO_CFVER="$MEMO_CFVER" \
    APPLETVOS_DEPLOYMENT_TARGET="$SDK_VER" \
    NODEJS_VERSION="$NODE_VERSION" \
    NODEJS_ABI="$NODEJS_ABI" \
    nodejs-package

  mkdir -p "$OUT_DIR/debs"
  find "$BUILD_DIST_DIR/nodejs" -maxdepth 2 -type f -name "*.deb" -exec cp -v {} "$OUT_DIR/debs/" \;
fi

echo "[build-node] Completed Node v${NODE_VERSION}!"
