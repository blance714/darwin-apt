#!/var/jb/bin/sh
# Setup script for blance714 Rootless APT Repository (Apple platforms: tvOS & iOS, /var/jb)
# Usage:
#   curl -fsSL https://apt.blance714.site/setup.sh | sudo sh
#   REPO_URL="https://apt.blance714.site" curl -fsSL https://apt.blance714.site/setup.sh | sudo sh

set -eu

REPO_URL="${1:-${REPO_URL:-https://apt.blance714.site}}"
REPO_URL="$(printf '%s' "$REPO_URL" | sed 's:/*$::')"
PREFIX="${JB_PREFIX:-/var/jb}"
SUITE="${APT_SUITE:-stable}"
KEYRING_DIR="${PREFIX}/usr/share/keyrings"
KEYRING_PATH="${KEYRING_DIR}/blance-archive-keyring.gpg"
SOURCES_DIR="${PREFIX}/etc/apt/sources.list.d"
SOURCES_PATH="${SOURCES_DIR}/blance.sources"
EXPECTED_KEYRING_SHA256="7e9d7beddc465f8269a4311a10381b3bab8bae8f128512193836fdace70e675e"
KEY_FINGERPRINT="00F979ACC7D8836AE8F95AF6FE2C306C0A40D9B8"

log() {
  printf '[blance-apt] %s\n' "$*"
}

die() {
  printf '[blance-apt] ERROR: %s\n' "$*" >&2
  exit 1
}

if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then
    exec sudo REPO_URL="$REPO_URL" JB_PREFIX="$PREFIX" APT_SUITE="$SUITE" sh "$0" "$@"
  fi
  die "Please run as root (e.g. pipe into 'sudo sh')."
fi

if [ ! -d "$PREFIX" ]; then
  die "Rootless prefix '$PREFIX' does not exist. Set JB_PREFIX if using a custom prefix."
fi

mkdir -p "$KEYRING_DIR" "$SOURCES_DIR"

TMP_KEY="$(mktemp "${TMPDIR:-/tmp}/blance-archive-keyring.XXXXXX")"
trap 'rm -f "$TMP_KEY"' EXIT

KEY_URL="${REPO_URL}/blance-archive-keyring.gpg"
log "Downloading archive keyring from ${KEY_URL} ..."

if command -v curl >/dev/null 2>&1; then
  curl -fsSL "$KEY_URL" -o "$TMP_KEY"
elif [ -x "${PREFIX}/usr/bin/curl" ]; then
  "${PREFIX}/usr/bin/curl" -fsSL "$KEY_URL" -o "$TMP_KEY"
elif command -v wget >/dev/null 2>&1; then
  wget -qO "$TMP_KEY" "$KEY_URL"
else
  die "Neither curl nor wget found in PATH."
fi

[ -s "$TMP_KEY" ] || die "Downloaded keyring is empty."

ACTUAL_SHA256=""
if command -v sha256sum >/dev/null 2>&1; then
  ACTUAL_SHA256="$(sha256sum "$TMP_KEY" | awk '{print $1}')"
elif command -v shasum >/dev/null 2>&1; then
  ACTUAL_SHA256="$(shasum -a 256 "$TMP_KEY" | awk '{print $1}')"
elif command -v openssl >/dev/null 2>&1; then
  ACTUAL_SHA256="$(openssl dgst -sha256 "$TMP_KEY" | awk '{print $NF}')"
fi

if [ -n "$ACTUAL_SHA256" ]; then
  if [ "$ACTUAL_SHA256" != "$EXPECTED_KEYRING_SHA256" ]; then
    die "Keyring SHA256 mismatch! Expected ${EXPECTED_KEYRING_SHA256}, got ${ACTUAL_SHA256}"
  fi
  log "Verified keyring SHA256 (${KEY_FINGERPRINT})."
fi

cp "$TMP_KEY" "$KEYRING_PATH"
chmod 0644 "$KEYRING_PATH"
log "Installed keyring to ${KEYRING_PATH}"

cat > "$SOURCES_PATH" <<EOF
Types: deb
URIs: ${REPO_URL}/
Suites: ${SUITE}
Components: main
Signed-By: ${KEYRING_PATH}
EOF
chmod 0644 "$SOURCES_PATH"
log "Wrote APT source configuration to ${SOURCES_PATH}"

APT_GET=""
if [ -x "${PREFIX}/usr/bin/apt-get" ]; then
  APT_GET="${PREFIX}/usr/bin/apt-get"
elif command -v apt-get >/dev/null 2>&1; then
  APT_GET="$(command -v apt-get)"
fi

if [ -n "$APT_GET" ]; then
  log "Running ${APT_GET} update ..."
  "$APT_GET" update
  log "Done! Optionally run: apt-get install -y blance-archive-keyring"
else
  log "apt-get not found; keyring and sources file installed successfully."
fi
