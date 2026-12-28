#!/var/jb/bin/sh
# Setup script for blance714 Rootless APT Repository (Apple platforms: tvOS & iOS, /var/jb)
# Usage:
#   curl -fsSL https://apt.blance714.site/setup.sh | sudo sh
#   REPO_URL="https://apt.blance714.site" curl -fsSL https://apt.blance714.site/setup.sh | sudo sh

set -eu

REPO_URL="${1:-${REPO_URL:-https://apt.blance714.site}}"
while [ "${REPO_URL%/}" != "$REPO_URL" ]; do
  REPO_URL="${REPO_URL%/}"
done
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

download_keyring() {
  _url="$1"
  _dst="$2"
  _curl_bin=""

  if command -v curl >/dev/null 2>&1; then
    _curl_bin="$(command -v curl)"
    rm -f "$_dst"
    if "$_curl_bin" -fsSL "$_url" -o "$_dst" && [ -s "$_dst" ]; then
      return 0
    fi
    log "curl failed, trying fallback downloader ..."
  fi

  case "$_curl_bin" in
    "${PREFIX}/usr/bin/curl"|"/private${PREFIX}/usr/bin/curl") ;;
    *)
      if [ -x "${PREFIX}/usr/bin/curl" ]; then
        rm -f "$_dst"
        if "${PREFIX}/usr/bin/curl" -fsSL "$_url" -o "$_dst" && [ -s "$_dst" ]; then
          return 0
        fi
        log "${PREFIX}/usr/bin/curl failed, trying fallback downloader ..."
      fi
      ;;
  esac

  if command -v wget >/dev/null 2>&1; then
    rm -f "$_dst"
    if wget -qO "$_dst" "$_url" && [ -s "$_dst" ]; then
      return 0
    fi
    log "wget failed, trying fallback downloader ..."
  elif [ -x "${PREFIX}/usr/bin/wget" ]; then
    rm -f "$_dst"
    if "${PREFIX}/usr/bin/wget" -qO "$_dst" "$_url" && [ -s "$_dst" ]; then
      return 0
    fi
    log "${PREFIX}/usr/bin/wget failed, trying fallback downloader ..."
  fi

  _apt_helper=""
  if [ -x "${PREFIX}/usr/libexec/apt/apt-helper" ]; then
    _apt_helper="${PREFIX}/usr/libexec/apt/apt-helper"
  elif command -v apt-helper >/dev/null 2>&1; then
    _apt_helper="$(command -v apt-helper)"
  elif [ -x "/usr/libexec/apt/apt-helper" ]; then
    _apt_helper="/usr/libexec/apt/apt-helper"
  elif [ -x "/usr/lib/apt/apt-helper" ]; then
    _apt_helper="/usr/lib/apt/apt-helper"
  fi

  if [ -n "$_apt_helper" ]; then
    log "Downloading with ${_apt_helper} ..."
    rm -f "$_dst"
    if "$_apt_helper" -o APT::Sandbox::User=root download-file "$_url" "$_dst" && [ -s "$_dst" ]; then
      return 0
    fi
    rm -f "$_dst"
    if "$_apt_helper" download-file "$_url" "$_dst" && [ -s "$_dst" ]; then
      return 0
    fi
  fi

  return 1
}

compute_sha256() {
  _file="$1"
  _out=""
  if command -v sha256sum >/dev/null 2>&1; then
    _out="$(sha256sum "$_file")"
    set -f
    set -- $_out
    printf '%s\n' "${1:-}"
  elif command -v shasum >/dev/null 2>&1; then
    _out="$(shasum -a 256 "$_file")"
    set -f
    set -- $_out
    printf '%s\n' "${1:-}"
  elif command -v openssl >/dev/null 2>&1; then
    _out="$(openssl dgst -sha256 "$_file")"
    printf '%s\n' "${_out##* }"
  fi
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

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/blance-apt.XXXXXX")"
chmod 0755 "$TMP_DIR"
TMP_KEY="${TMP_DIR}/blance-archive-keyring.gpg"
trap 'rm -rf "$TMP_DIR"' EXIT

KEY_URL="${REPO_URL}/blance-archive-keyring.gpg"
log "Downloading archive keyring from ${KEY_URL} ..."

download_keyring "$KEY_URL" "$TMP_KEY" || die "Failed to download archive keyring (tried curl, wget, and apt-helper)."

[ -s "$TMP_KEY" ] || die "Downloaded keyring is empty."

ACTUAL_SHA256="$(compute_sha256 "$TMP_KEY")"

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
