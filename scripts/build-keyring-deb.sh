#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DPKG_DEB="${DPKG_DEB:-/opt/homebrew/bin/dpkg-deb}"
KEYRING_SRC="$REPO_ROOT/blance-archive-keyring.gpg"
OUT_DIR="$REPO_ROOT/extra-debs"

if [ ! -f "$KEYRING_SRC" ]; then
  echo "ERROR: Public keyring not found at $KEYRING_SRC" >&2
  exit 1
fi

if [ ! -x "$DPKG_DEB" ]; then
  DPKG_DEB="$(command -v dpkg-deb)"
fi

mkdir -p "$OUT_DIR"

build_keyring_pkg() {
  local pkg_name="$1"
  local pkg_version="$2"
  local keyring_filename="$3"
  local short_desc="$4"
  local long_desc="$5"
  local out_deb="$OUT_DIR/${pkg_name}_${pkg_version}_all.deb"

  local tmp_dir
  tmp_dir="$(mktemp -d)"

  local stage="$tmp_dir/${pkg_name}_${pkg_version}_all"
  mkdir -p "$stage/DEBIAN" "$stage/var/jb/usr/share/keyrings"

  cp "$KEYRING_SRC" "$stage/var/jb/usr/share/keyrings/${keyring_filename}"
  chmod 0755 "$stage" "$stage/DEBIAN" "$stage/var" "$stage/var/jb" "$stage/var/jb/usr" "$stage/var/jb/usr/share" "$stage/var/jb/usr/share/keyrings"
  chmod 0644 "$stage/var/jb/usr/share/keyrings/${keyring_filename}"

  (
    cd "$stage"
    python3 - "var/jb/usr/share/keyrings/${keyring_filename}" <<'PYEOF' > DEBIAN/md5sums
import hashlib, sys
p = sys.argv[1]
h = hashlib.md5(open(p, "rb").read()).hexdigest()
print(f"{h}  {p}")
PYEOF
  )
  chmod 0644 "$stage/DEBIAN/md5sums"

  cat > "$stage/DEBIAN/control" <<EOF
Package: ${pkg_name}
Version: ${pkg_version}
Architecture: all
Maintainer: blance714 <16617466+blance714@users.noreply.github.com>
Section: Keyrings
Priority: important
Installed-Size: 4
Homepage: https://apt.blance714.site/
Description: ${short_desc}
 ${long_desc}
EOF
  chmod 0644 "$stage/DEBIAN/control"

  "$DPKG_DEB" --root-owner-group -Zzstd -b "$stage" "$out_deb" >/dev/null
  rm -rf "$tmp_dir"
  echo "Built $out_deb"
}

build_keyring_pkg \
  "blance-archive-keyring" \
  "1.0.0" \
  "blance-archive-keyring.gpg" \
  "GnuPG archive key of the blance714 Rootless APT repository" \
  "The blance714 Rootless APT repository for Apple platforms (tvOS & iOS, /var/jb)
 digitally signs its Release files. This package installs the archive keyring to
 /var/jb/usr/share/keyrings/blance-archive-keyring.gpg for APT verification."

build_keyring_pkg \
  "blance-tvos-keyring" \
  "1.0.0" \
  "blance-tvos-archive-keyring.gpg" \
  "GnuPG archive key of the blance714 tvOS Rootless APT repository (legacy name)" \
  "Backwards-compatible keyring package installing the blance714 archive key to
 /var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg for rootless tvOS."
