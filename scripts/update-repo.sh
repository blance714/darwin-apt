#!/usr/bin/env bash
# Idempotent, fast APT repository builder & signer for blance714/tvos-apt
# Usage:
#   ./scripts/update-repo.sh [SOURCE_DEB_DIR]
#
# Environment overrides:
#   GPG_KEY_ID   GPG fingerprint/key ID (defaults to blance714 tvOS key)
#   REPO_URL     Default base URL embedded in setup.sh / index.html
#   PRUNE        Set PRUNE=1 to rebuild pool/main cleanly from SOURCE_DEB_DIR + extra-debs

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEFAULT_SOURCE_DIR="/Users/iris/.t3/scratch/2026-12-28-8ec40009/Procursus/build_dist/appletvos-arm64-rootless/5000"
SOURCE_DIR="${1:-$DEFAULT_SOURCE_DIR}"
REPO_URL="${REPO_URL:-https://blance714.github.io/tvos-apt}"
GPG_KEY_ID="${GPG_KEY_ID:-00F979ACC7D8836AE8F95AF6FE2C306C0A40D9B8}"
PRUNE="${PRUNE:-0}"

# Prefer Homebrew tools
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
DPKG_DEB="${DPKG_DEB:-$(command -v dpkg-deb)}"
DPKG_SCANPACKAGES="${DPKG_SCANPACKAGES:-$(command -v dpkg-scanpackages)}"
GPG="${GPG:-$(command -v gpg)}"
GPGV="${GPGV:-$(command -v gpgv)}"
XZ="${XZ:-$(command -v xz)}"
ZSTD="${ZSTD:-$(command -v zstd)}"
GZIP="${GZIP:-$(command -v gzip)}"
PYTHON3="${PYTHON3:-$(command -v python3)}"

for tool in "$DPKG_DEB" "$DPKG_SCANPACKAGES" "$GPG" "$GPGV" "$XZ" "$ZSTD" "$GZIP" "$PYTHON3"; do
  if [ -z "$tool" ] || [ ! -x "$tool" ]; then
    echo "ERROR: Required tool not found or not executable: $tool" >&2
    exit 1
  fi
done

cd "$REPO_ROOT"

# Verify GPG secret key is available in ~/.gnupg (never inside repo!)
if ! "$GPG" --list-secret-keys "$GPG_KEY_ID" >/dev/null 2>&1; then
  echo "ERROR: GPG secret key $GPG_KEY_ID not found in local keyring (~/.gnupg)." >&2
  exit 1
fi

# Refresh public keyring exports if missing
if [ ! -f "$REPO_ROOT/blance-tvos-archive-keyring.gpg" ] || [ ! -f "$REPO_ROOT/blance-tvos-archive-keyring.asc" ]; then
  "$GPG" --batch --yes --export "$GPG_KEY_ID" > "$REPO_ROOT/blance-tvos-archive-keyring.gpg"
  "$GPG" --batch --yes --armor --export "$GPG_KEY_ID" > "$REPO_ROOT/blance-tvos-archive-keyring.asc"
fi

# Ensure keyring .deb is built and up to date
KEYRING_DEB="$REPO_ROOT/extra-debs/blance-tvos-keyring_1.0.0_all.deb"
if [ ! -f "$KEYRING_DEB" ] || [ "$REPO_ROOT/blance-tvos-archive-keyring.gpg" -nt "$KEYRING_DEB" ]; then
  "$SCRIPT_DIR/build-keyring-deb.sh"
fi

# Optionally prune pool/main before syncing
if [ "$PRUNE" = "1" ]; then
  rm -rf "$REPO_ROOT/pool/main"
fi
mkdir -p "$REPO_ROOT/pool/main"

# Sync valid .deb files from SOURCE_DIR and extra-debs/ into pool/main/<first-letter>/<pkg>/
"$PYTHON3" - "$SOURCE_DIR" "$REPO_ROOT/extra-debs" "$REPO_ROOT/pool/main" "$DPKG_DEB" <<'PYEOF'
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys

source_dir = pathlib.Path(sys.argv[1])
extra_dir = pathlib.Path(sys.argv[2])
pool_main = pathlib.Path(sys.argv[3])
dpkg_deb = sys.argv[4]

def sha256_file(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def sync_dir(root: pathlib.Path, label: str):
    copied = 0
    unchanged = 0
    skipped = 0
    if not root.exists():
        print(f"[sync:{label}] Directory not found (skipping): {root}", file=sys.stderr)
        return copied, unchanged, skipped

    for dirpath, dirnames, filenames in os.walk(root):
        # Skip temporary build work directories
        dirnames[:] = sorted(d for d in dirnames if d != "work" and not d.startswith("."))
        for fname in sorted(filenames):
            if not fname.endswith(".deb"):
                continue
            src = pathlib.Path(dirpath) / fname
            if not src.is_file() or src.stat().st_size == 0:
                skipped += 1
                continue
            # Validate .deb integrity & read Package name
            try:
                out = subprocess.check_output(
                    [dpkg_deb, "-f", str(src), "Package", "Architecture", "Version"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            except subprocess.CalledProcessError:
                print(f"[sync:{label}] Skipping invalid/in-progress .deb: {src}", file=sys.stderr)
                skipped += 1
                continue

            pkg = ""
            for line in out.splitlines():
                if line.startswith("Package:"):
                    pkg = line.split(":", 1)[1].strip().lower()
                    break
            if not pkg:
                print(f"[sync:{label}] Skipping .deb without Package field: {src}", file=sys.stderr)
                skipped += 1
                continue

            first = pkg[0]
            dst_dir = pool_main / first / pkg
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = dst_dir / fname

            if dst.exists() and dst.stat().st_size == src.stat().st_size and sha256_file(dst) == sha256_file(src):
                unchanged += 1
            else:
                shutil.copy2(src, dst)
                copied += 1

    print(f"[sync:{label}] copied={copied}, unchanged={unchanged}, skipped={skipped}")
    return copied, unchanged, skipped

sync_dir(source_dir, "source")
sync_dir(extra_dir, "extra-debs")
PYEOF

# Prepare suite directories
SUITE_ARM64_DIR="dists/tvos/main/binary-appletvos-arm64"
SUITE_ALL_DIR="dists/tvos/main/binary-all"
mkdir -p "$SUITE_ARM64_DIR" "$SUITE_ALL_DIR"

# Generate Packages indices (both standard suite and flat root)
# Note: --arch appletvos-arm64 implicitly includes Architecture: all packages,
# while --arch all --no-implicit-arch includes only Architecture: all packages.
echo "[index] Scanning pool/main with dpkg-scanpackages ..."
"$DPKG_SCANPACKAGES" -m --arch appletvos-arm64 pool/main 2>/dev/null > "$SUITE_ARM64_DIR/Packages"
"$DPKG_SCANPACKAGES" -m --arch all --no-implicit-arch pool/main 2>/dev/null > "$SUITE_ALL_DIR/Packages"
"$DPKG_SCANPACKAGES" -m pool/main 2>/dev/null > "Packages"

compress_packages() {
  local target="$1"
  "$GZIP" -9nkf "$target"
  "$XZ" -9kf "$target"
  "$ZSTD" -19 -q -f -k "$target" -o "${target}.zst"
}

echo "[compress] Compressing Packages indices (.gz, .xz, .zst) ..."
compress_packages "$SUITE_ARM64_DIR/Packages"
compress_packages "$SUITE_ALL_DIR/Packages"
compress_packages "Packages"

# Generate Release files, verify Packages integrity, and render setup.sh + index.html
"$PYTHON3" "$SCRIPT_DIR/generate-metadata.py" \
  --repo-root "$REPO_ROOT" \
  --repo-url "$REPO_URL" \
  --gpg-fingerprint "$GPG_KEY_ID"

# Sign both Release files (clearsigned InRelease + detached Release.gpg)
sign_release() {
  local dir="$1"
  local rel="${dir}/Release"
  local inrel="${dir}/InRelease"
  local relgpg="${dir}/Release.gpg"

  rm -f "$inrel" "$relgpg"
  "$GPG" --batch --yes --digest-algo SHA512 --default-key "$GPG_KEY_ID" --clearsign -o "$inrel" "$rel"
  "$GPG" --batch --yes --digest-algo SHA512 --default-key "$GPG_KEY_ID" -abs -o "$relgpg" "$rel"
}

echo "[sign] Signing dists/tvos/Release and flat ./Release with $GPG_KEY_ID ..."
sign_release "dists/tvos"
sign_release "."

# Verify all signatures using both gpgv (with exported public keyring) and gpg --verify
echo "[verify] Verifying GPG signatures ..."
"$GPGV" --keyring "$REPO_ROOT/blance-tvos-archive-keyring.gpg" "dists/tvos/InRelease" >/dev/null 2>&1
"$GPGV" --keyring "$REPO_ROOT/blance-tvos-archive-keyring.gpg" "dists/tvos/Release.gpg" "dists/tvos/Release" >/dev/null 2>&1
"$GPGV" --keyring "$REPO_ROOT/blance-tvos-archive-keyring.gpg" "InRelease" >/dev/null 2>&1
"$GPGV" --keyring "$REPO_ROOT/blance-tvos-archive-keyring.gpg" "Release.gpg" "Release" >/dev/null 2>&1

"$GPG" --verify "dists/tvos/InRelease" >/dev/null 2>&1
"$GPG" --verify "InRelease" >/dev/null 2>&1

DEB_COUNT="$(find pool/main -type f -name '*.deb' | wc -l | tr -d ' ')"
echo "[done] Repository updated and verified! Total .deb files in pool/main: ${DEB_COUNT}"
