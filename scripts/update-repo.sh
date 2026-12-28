#!/usr/bin/env bash
# Idempotent, multi-Apple-platform APT repository builder & signer for blance714/apt
# Usage:
#   ./scripts/update-repo.sh [SOURCE_DEB_DIR ...]
#
# When invoked without arguments, automatically scans all Procursus rootless
# build_dist directories:
#   /Users/iris/.t3/scratch/2026-12-28-8ec40009/Procursus/build_dist/*-rootless/*
#
# Environment overrides:
#   GPG_KEY_ID   GPG fingerprint/key ID (defaults to blance714 Ed25519 key)
#   REPO_URL     Default base URL embedded in setup.sh / index.html (default: https://apt.blance714.site)
#   PRUNE        Set PRUNE=1 to rebuild pool/main cleanly from source dirs + extra-debs

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEFAULT_BUILD_DIST_BASE="/Users/iris/.t3/scratch/2026-12-28-8ec40009/Procursus/build_dist"
REPO_URL="${REPO_URL:-https://apt.blance714.site}"
GPG_KEY_ID="${GPG_KEY_ID:-00F979ACC7D8836AE8F95AF6FE2C306C0A40D9B8}"
PRUNE="${PRUNE:-0}"
SUITES=("stable" "tvos")

# Collect source directories
SOURCE_DIRS=()
if [ "$#" -gt 0 ]; then
  SOURCE_DIRS=("$@")
else
  shopt -s nullglob
  for d in "$DEFAULT_BUILD_DIST_BASE"/*-rootless/*; do
    if [ -d "$d" ]; then
      SOURCE_DIRS+=("$d")
    fi
  done
  shopt -u nullglob
fi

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

# Refresh public keyring exports (neutral + legacy tvos names) if missing
for base in "blance-archive-keyring" "blance-tvos-archive-keyring"; do
  if [ ! -f "$REPO_ROOT/${base}.gpg" ]; then
    "$GPG" --batch --yes --export "$GPG_KEY_ID" > "$REPO_ROOT/${base}.gpg"
  fi
  if [ ! -f "$REPO_ROOT/${base}.asc" ]; then
    "$GPG" --batch --yes --armor --export "$GPG_KEY_ID" > "$REPO_ROOT/${base}.asc"
  fi
done

# Ensure keyring .deb packages are built and up to date
KEYRING_DEB_MAIN="$REPO_ROOT/extra-debs/blance-archive-keyring_1.0.0_all.deb"
KEYRING_DEB_LEGACY="$REPO_ROOT/extra-debs/blance-tvos-keyring_1.0.0_all.deb"
if [ ! -f "$KEYRING_DEB_MAIN" ] || [ ! -f "$KEYRING_DEB_LEGACY" ] \
   || [ "$REPO_ROOT/blance-archive-keyring.gpg" -nt "$KEYRING_DEB_MAIN" ] \
   || [ "$SCRIPT_DIR/build-keyring-deb.sh" -nt "$KEYRING_DEB_MAIN" ]; then
  "$SCRIPT_DIR/build-keyring-deb.sh"
fi

# Optionally prune pool/main before syncing
if [ "$PRUNE" = "1" ]; then
  rm -rf "$REPO_ROOT/pool/main"
fi
mkdir -p "$REPO_ROOT/pool/main"

# Sync valid .deb files from all SOURCE_DIRS and extra-debs/ into pool/main/<first-letter>/<pkg>/
"$PYTHON3" - "$REPO_ROOT/pool/main" "$DPKG_DEB" "$REPO_ROOT/extra-debs" "${SOURCE_DIRS[@]}" <<'PYEOF'
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys

pool_main = pathlib.Path(sys.argv[1])
dpkg_deb = sys.argv[2]
extra_dir = pathlib.Path(sys.argv[3])
source_dirs = [pathlib.Path(p) for p in sys.argv[4:]]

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
        return

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "work" and not d.startswith("."))
        for fname in sorted(filenames):
            if not fname.endswith(".deb"):
                continue
            src = pathlib.Path(dirpath) / fname
            if not src.is_file() or src.stat().st_size == 0:
                skipped += 1
                continue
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

if not source_dirs:
    print("[sync:source] No source directories specified or discovered; keeping existing pool/main.")
else:
    for sd in source_dirs:
        label = "/".join(sd.parts[-2:]) if len(sd.parts) >= 2 else str(sd)
        sync_dir(sd, label)

sync_dir(extra_dir, "extra-debs")
PYEOF

# Dynamically detect architectures present in pool/main (always include appletvos-arm64 and all)
DETECTED_ARCHS_STR="$("$PYTHON3" - "$REPO_ROOT/pool/main" "$DPKG_DEB" <<'PYEOF'
import os, pathlib, subprocess, sys

pool_main = pathlib.Path(sys.argv[1])
dpkg_deb = sys.argv[2]
archs = {"appletvos-arm64", "all"}

for dirpath, _, filenames in os.walk(pool_main):
    for fname in filenames:
        if not fname.endswith(".deb"):
            continue
        p = os.path.join(dirpath, fname)
        try:
            a = subprocess.check_output([dpkg_deb, "-f", p, "Architecture"], stderr=subprocess.DEVNULL, text=True).strip()
            if a:
                archs.add(a)
        except subprocess.CalledProcessError:
            pass

non_all = sorted(a for a in archs if a != "all")
ordered = non_all + ["all"]
print(" ".join(ordered))
PYEOF
)"

read -r -a DETECTED_ARCHS <<< "$DETECTED_ARCHS_STR"
echo "[arch] Detected architectures: ${DETECTED_ARCHS[*]}"

compress_packages() {
  local target="$1"
  "$GZIP" -9nkf "$target"
  "$XZ" -9kf "$target"
  "$ZSTD" -19 -q -f -k "$target" -o "${target}.zst"
}

# Generate Packages indices once per architecture into primary suite (stable),
# then mirror compressed/uncompressed Packages into secondary suites (tvos)
PRIMARY_SUITE="${SUITES[0]}"
echo "[index] Scanning pool/main with dpkg-scanpackages ..."
for arch in "${DETECTED_ARCHS[@]}"; do
  out_dir="dists/${PRIMARY_SUITE}/main/binary-${arch}"
  mkdir -p "$out_dir"
  if [ "$arch" = "all" ]; then
    "$DPKG_SCANPACKAGES" -m --arch all --no-implicit-arch pool/main 2>/dev/null > "${out_dir}/Packages"
  else
    "$DPKG_SCANPACKAGES" -m --arch "$arch" pool/main 2>/dev/null > "${out_dir}/Packages"
  fi
  compress_packages "${out_dir}/Packages"
done

for suite in "${SUITES[@]:1}"; do
  for arch in "${DETECTED_ARCHS[@]}"; do
    src_dir="dists/${PRIMARY_SUITE}/main/binary-${arch}"
    dst_dir="dists/${suite}/main/binary-${arch}"
    mkdir -p "$dst_dir"
    cp "${src_dir}/Packages" "${src_dir}/Packages.gz" "${src_dir}/Packages.xz" "${src_dir}/Packages.zst" "${dst_dir}/"
  done
done

# Generate flat root Packages index (Sileo / Zebra / flat APT clients)
"$DPKG_SCANPACKAGES" -m pool/main 2>/dev/null > "Packages"
compress_packages "Packages"

# Generate Release files, verify Packages integrity, and render setup.sh + index.html
SUITES_CSV="$(IFS=,; echo "${SUITES[*]}")"
ARCHS_CSV="$(IFS=,; echo "${DETECTED_ARCHS[*]}")"

"$PYTHON3" "$SCRIPT_DIR/generate-metadata.py" \
  --repo-root "$REPO_ROOT" \
  --repo-url "$REPO_URL" \
  --gpg-fingerprint "$GPG_KEY_ID" \
  --suites "$SUITES_CSV" \
  --archs "$ARCHS_CSV"

# Sign all suite Release files and flat root ./Release (clearsigned InRelease + detached Release.gpg)
sign_release() {
  local dir="$1"
  local rel="${dir}/Release"
  local inrel="${dir}/InRelease"
  local relgpg="${dir}/Release.gpg"

  rm -f "$inrel" "$relgpg"
  "$GPG" --batch --yes --digest-algo SHA512 --default-key "$GPG_KEY_ID" --clearsign -o "$inrel" "$rel"
  "$GPG" --batch --yes --digest-algo SHA512 --default-key "$GPG_KEY_ID" -abs -o "$relgpg" "$rel"
}

echo "[sign] Signing suites (${SUITES[*]}) and flat ./Release with $GPG_KEY_ID ..."
for suite in "${SUITES[@]}"; do
  sign_release "dists/${suite}"
done
sign_release "."

# Verify all signatures using both gpgv (with exported public keyring) and gpg --verify
echo "[verify] Verifying GPG signatures ..."
for suite in "${SUITES[@]}"; do
  "$GPGV" --keyring "$REPO_ROOT/blance-archive-keyring.gpg" "dists/${suite}/InRelease" >/dev/null 2>&1
  "$GPGV" --keyring "$REPO_ROOT/blance-archive-keyring.gpg" "dists/${suite}/Release.gpg" "dists/${suite}/Release" >/dev/null 2>&1
  "$GPG" --verify "dists/${suite}/InRelease" >/dev/null 2>&1
done
"$GPGV" --keyring "$REPO_ROOT/blance-archive-keyring.gpg" "InRelease" >/dev/null 2>&1
"$GPGV" --keyring "$REPO_ROOT/blance-archive-keyring.gpg" "Release.gpg" "Release" >/dev/null 2>&1
"$GPG" --verify "InRelease" >/dev/null 2>&1

DEB_COUNT="$(find pool/main -type f -name '*.deb' | wc -l | tr -d ' ')"
echo "[done] Repository updated and verified! Total .deb files in pool/main: ${DEB_COUNT} | Suites: ${SUITES[*]} | Archs: ${DETECTED_ARCHS[*]}"
