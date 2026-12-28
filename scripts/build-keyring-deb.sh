#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DPKG_DEB="${DPKG_DEB:-/opt/homebrew/bin/dpkg-deb}"
KEYRING_SRC="$REPO_ROOT/blance-tvos-archive-keyring.gpg"
PKG_NAME="blance-tvos-keyring"
PKG_VERSION="1.0.0"
OUT_DIR="$REPO_ROOT/extra-debs"
OUT_DEB="$OUT_DIR/${PKG_NAME}_${PKG_VERSION}_all.deb"

if [ ! -f "$KEYRING_SRC" ]; then
  echo "ERROR: Public keyring not found at $KEYRING_SRC" >&2
  exit 1
fi

if [ ! -x "$DPKG_DEB" ]; then
  DPKG_DEB="$(command -v dpkg-deb)"
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

STAGE="$TMP_DIR/${PKG_NAME}_${PKG_VERSION}_all"
mkdir -p "$STAGE/DEBIAN" "$STAGE/var/jb/usr/share/keyrings"

cp "$KEYRING_SRC" "$STAGE/var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg"
chmod 0755 "$STAGE" "$STAGE/DEBIAN" "$STAGE/var" "$STAGE/var/jb" "$STAGE/var/jb/usr" "$STAGE/var/jb/usr/share" "$STAGE/var/jb/usr/share/keyrings"
chmod 0644 "$STAGE/var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg"

# Generate DEBIAN/md5sums
(
  cd "$STAGE"
  if command -v md5sum >/dev/null 2>&1; then
    md5sum var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg > DEBIAN/md5sums
  else
    python3 -c '
import hashlib
p = "var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg"
h = hashlib.md5(open(p, "rb").read()).hexdigest()
print(f"{h}  {p}")
' > DEBIAN/md5sums
  fi
)
chmod 0644 "$STAGE/DEBIAN/md5sums"

cat > "$STAGE/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Version: ${PKG_VERSION}
Architecture: all
Maintainer: blance714 <16617466+blance714@users.noreply.github.com>
Section: Keyrings
Priority: important
Installed-Size: 4
Homepage: https://blance714.github.io/tvos-apt/
Description: GnuPG archive key of the blance714 tvOS Rootless APT repository
 The blance714 tvOS Rootless APT repository digitally signs its Release files.
 This package contains the archive keyring installed to
 /var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg for verifying
 packages with APT on rootless tvOS (/var/jb).
EOF
chmod 0644 "$STAGE/DEBIAN/control"

mkdir -p "$OUT_DIR"
"$DPKG_DEB" --root-owner-group -Zzstd -b "$STAGE" "$OUT_DEB" >/dev/null
echo "Built $OUT_DEB"
