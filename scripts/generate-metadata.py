#!/usr/bin/env python3
"""
Generate multi-suite + flat APT Release metadata, verify Packages integrity
against pool/, and render setup.sh + index.html for blance714/apt.
"""

from __future__ import annotations

import argparse
import datetime
import email.utils
import gzip
import hashlib
import html
import json
import lzma
import os
import pathlib
import shutil
import subprocess
import sys
from typing import Dict, List, Optional, Tuple


ORIGIN = "blance714 Rootless"
LABEL = "blance714 Rootless"
VERSION = "1.0"
COMPONENTS = "main"
DESCRIPTION = "Rootless APT repository for Apple platforms (tvOS & iOS, /var/jb)"


def file_hashes(path: pathlib.Path) -> Tuple[int, Dict[str, str]]:
    data = path.read_bytes()
    return len(data), {
        "MD5Sum": hashlib.md5(data).hexdigest(),
        "SHA1": hashlib.sha1(data).hexdigest(),
        "SHA256": hashlib.sha256(data).hexdigest(),
        "SHA512": hashlib.sha512(data).hexdigest(),
    }


def write_component_releases(repo_root: pathlib.Path, suite: str, archs: List[str]) -> None:
    for arch in archs:
        rel_path = repo_root / "dists" / suite / COMPONENTS / f"binary-{arch}" / "Release"
        rel_path.parent.mkdir(parents=True, exist_ok=True)
        content = (
            f"Archive: {suite}\n"
            f"Codename: {suite}\n"
            f"Component: {COMPONENTS}\n"
            f"Origin: {ORIGIN}\n"
            f"Label: {LABEL}\n"
            f"Architecture: {arch}\n"
        )
        rel_path.write_text(content, encoding="utf-8")


def build_release_file(
    base_dir: pathlib.Path,
    rel_files: List[str],
    date_rfc2822: str,
    suite_name: str,
    codename: str,
    archs: List[str],
) -> str:
    entries: List[Tuple[str, int, Dict[str, str]]] = []
    for rel in rel_files:
        fp = base_dir / rel
        if not fp.is_file():
            raise FileNotFoundError(f"Expected index file missing: {fp}")
        size, hashes = file_hashes(fp)
        entries.append((rel, size, hashes))

    lines = [
        f"Origin: {ORIGIN}",
        f"Label: {LABEL}",
        f"Suite: {suite_name}",
        f"Codename: {codename}",
        f"Version: {VERSION}",
        f"Architectures: {' '.join(archs)}",
        f"Components: {COMPONENTS}",
        f"Description: {DESCRIPTION}",
        f"Date: {date_rfc2822}",
    ]

    for algo in ("MD5Sum", "SHA1", "SHA256", "SHA512"):
        lines.append(f"{algo}:")
        for rel, size, hashes in entries:
            lines.append(f" {hashes[algo]} {size:16d} {rel}")

    return "\n".join(lines) + "\n"


def parse_packages_text(text: str) -> List[Dict[str, str]]:
    stanzas: List[Dict[str, str]] = []
    current: Dict[str, str] = {}
    last_key: Optional[str] = None

    for raw_line in text.splitlines():
        if not raw_line.strip():
            if current:
                stanzas.append(current)
                current = {}
                last_key = None
            continue
        if raw_line[0] in (" ", "\t"):
            if last_key is not None:
                cont = raw_line[1:] if raw_line.startswith(" ") else raw_line.lstrip()
                current[last_key] = current[last_key] + "\n" + cont
        elif ":" in raw_line:
            key, val = raw_line.split(":", 1)
            key = key.strip()
            current[key] = val.strip()
            last_key = key

    if current:
        stanzas.append(current)
    return stanzas


def parse_packages(packages_path: pathlib.Path) -> List[Dict[str, str]]:
    return parse_packages_text(packages_path.read_text(encoding="utf-8", errors="replace"))


def serialize_stanza(stanza: Dict[str, str]) -> str:
    lines: List[str] = []
    for key, val in stanza.items():
        if not key:
            continue
        parts = val.splitlines()
        if not parts:
            lines.append(f"{key}:")
        else:
            lines.append(f"{key}: {parts[0]}")
            for cont in parts[1:]:
                lines.append(f" {cont}")
    return "\n".join(lines) + "\n"


def serialize_packages(stanzas: List[Dict[str, str]]) -> str:
    if not stanzas:
        return ""
    return "\n".join(serialize_stanza(s) for s in stanzas)


def compress_packages_file(packages_path: pathlib.Path) -> None:
    raw = packages_path.read_bytes()

    with gzip.open(str(packages_path) + ".gz", "wb", compresslevel=9) as f_gz:
        f_gz.write(raw)

    with lzma.open(str(packages_path) + ".xz", "wb", preset=9) as f_xz:
        f_xz.write(raw)

    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        for candidate in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                zstd_bin = candidate
                break
    if not zstd_bin:
        raise FileNotFoundError("zstd binary not found on PATH")
    subprocess.run(
        [zstd_bin, "-19", "-q", "-f", "-k", str(packages_path), "-o", str(packages_path) + ".zst"],
        check=True,
    )


def scan_local_debs(repo_root: pathlib.Path) -> List[Dict[str, str]]:
    """Scan local pool/main/**/*.deb using dpkg-deb -f and compute APT checksum fields."""
    pool_main = repo_root / "pool" / "main"
    if not pool_main.is_dir():
        return []

    dpkg_deb = shutil.which("dpkg-deb")
    if not dpkg_deb:
        for candidate in ("/opt/homebrew/bin/dpkg-deb", "/usr/local/bin/dpkg-deb", "/usr/bin/dpkg-deb"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                dpkg_deb = candidate
                break
    if not dpkg_deb:
        raise FileNotFoundError("dpkg-deb binary not found on PATH")

    stanzas: List[Dict[str, str]] = []
    for deb_path in sorted(pool_main.rglob("*.deb")):
        if not deb_path.is_file() or deb_path.stat().st_size == 0:
            continue
        control_text = subprocess.check_output(
            [dpkg_deb, "-f", str(deb_path)],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        parsed = parse_packages_text(control_text)
        if not parsed:
            raise RuntimeError(f"Failed to parse control file for {deb_path}")
        stanza = parsed[0]
        if not stanza.get("Package") or not stanza.get("Architecture"):
            raise RuntimeError(f"Missing Package/Architecture in {deb_path}")

        rel_filename = deb_path.relative_to(repo_root).as_posix()
        data = deb_path.read_bytes()

        # Preserve Debian dpkg-scanpackages field ordering (insert Filename/Size/hashes before Description)
        ordered: Dict[str, str] = {}
        desc_val: Optional[str] = None
        for k, v in stanza.items():
            if k in ("Filename", "Size", "MD5sum", "SHA1", "SHA256", "SHA512"):
                continue
            if k == "Description":
                desc_val = v
                continue
            ordered[k] = v

        ordered["Filename"] = rel_filename
        ordered["Size"] = str(len(data))
        ordered["MD5sum"] = hashlib.md5(data).hexdigest()
        ordered["SHA1"] = hashlib.sha1(data).hexdigest()
        ordered["SHA256"] = hashlib.sha256(data).hexdigest()
        ordered["SHA512"] = hashlib.sha512(data).hexdigest()
        if desc_val is not None:
            ordered["Description"] = desc_val
        stanzas.append(ordered)

    return stanzas


def merge_and_write_packages(
    repo_root: pathlib.Path,
    base_packages_files: List[pathlib.Path],
    suites: List[str],
    archs: List[str],
    keep_versions: bool = False,
) -> Tuple[List[Dict[str, str]], List[str]]:
    """
    Merge existing stanzas from --base-packages with any local .deb files in pool/main/,
    writing flat Packages* and dists/<suite>/main/binary-<arch>/Packages*.
    """
    merged: Dict[Tuple[str, ...], Dict[str, str]] = {}

    def make_key(stanza: Dict[str, str]) -> Tuple[str, ...]:
        pkg = stanza.get("Package", "").strip()
        ver = stanza.get("Version", "").strip()
        arch = stanza.get("Architecture", "").strip()
        if not pkg or not arch:
            raise RuntimeError(f"Invalid package stanza missing Package/Architecture: {stanza}")
        return (pkg, ver, arch) if keep_versions else (pkg, arch)

    base_count = 0
    for base_path in base_packages_files:
        if not base_path.is_file():
            raise FileNotFoundError(f"Base Packages file not found: {base_path}")
        for stanza in parse_packages(base_path):
            key = make_key(stanza)
            merged[key] = stanza
            base_count += 1

    local_stanzas = scan_local_debs(repo_root)
    for stanza in local_stanzas:
        key = make_key(stanza)
        merged[key] = stanza

    all_stanzas = sorted(
        merged.values(),
        key=lambda p: (
            p.get("Package", "").lower(),
            p.get("Version", ""),
            p.get("Architecture", ""),
        ),
    )
    if not all_stanzas:
        raise RuntimeError("Merged Packages index is empty (no base stanzas and no local .debs)")

    # Auto-discover architectures from merged stanzas + requested --archs (keep 'all' last)
    arch_set = set(archs) | {s.get("Architecture", "").strip() for s in all_stanzas if s.get("Architecture")}
    non_all = sorted(a for a in arch_set if a and a != "all")
    final_archs = non_all + (["all"] if "all" in arch_set else [])

    # Write primary suite indices, then mirror to secondary suites
    primary_suite = suites[0]
    for arch in final_archs:
        if arch == "all":
            arch_stanzas = [s for s in all_stanzas if s.get("Architecture") == "all"]
        else:
            arch_stanzas = [s for s in all_stanzas if s.get("Architecture") in (arch, "all")]

        out_dir = repo_root / "dists" / primary_suite / COMPONENTS / f"binary-{arch}"
        out_dir.mkdir(parents=True, exist_ok=True)
        pkg_file = out_dir / "Packages"
        pkg_file.write_text(serialize_packages(arch_stanzas), encoding="utf-8")
        compress_packages_file(pkg_file)

    for suite in suites[1:]:
        for arch in final_archs:
            src_dir = repo_root / "dists" / primary_suite / COMPONENTS / f"binary-{arch}"
            dst_dir = repo_root / "dists" / suite / COMPONENTS / f"binary-{arch}"
            dst_dir.mkdir(parents=True, exist_ok=True)
            for fname in ("Packages", "Packages.gz", "Packages.xz", "Packages.zst"):
                shutil.copy2(src_dir / fname, dst_dir / fname)

    # Write flat root Packages*
    flat_file = repo_root / "Packages"
    flat_file.write_text(serialize_packages(all_stanzas), encoding="utf-8")
    compress_packages_file(flat_file)

    print(
        f"[merge] Base entries read={base_count}, local .debs merged={len(local_stanzas)}, "
        f"total unique packages={len(all_stanzas)}, archs={final_archs}"
    )
    return all_stanzas, final_archs


def verify_packages_index(
    repo_root: pathlib.Path,
    packages_path: pathlib.Path,
    allow_remote_missing: bool = False,
) -> List[Dict[str, str]]:
    stanzas = parse_packages(packages_path)
    if not stanzas:
        raise RuntimeError(f"Packages index is empty: {packages_path}")

    for idx, pkg in enumerate(stanzas, start=1):
        name = pkg.get("Package", f"<entry #{idx}>")
        filename = pkg.get("Filename", "")
        if not filename:
            raise RuntimeError(f"{packages_path}: {name} missing Filename field")
        if filename.startswith("/") or filename.startswith("./"):
            raise RuntimeError(f"{packages_path}: {name} has non-normalized Filename: {filename}")
        expected_size = int(pkg.get("Size", "-1"))
        if expected_size <= 0:
            raise RuntimeError(f"{packages_path}: {name} has invalid Size: {expected_size}")
        expected_sha256 = pkg.get("SHA256", "")
        if not expected_sha256:
            raise RuntimeError(f"{packages_path}: {name} missing SHA256 field")

        deb_path = repo_root / filename
        if not deb_path.is_file():
            if allow_remote_missing:
                continue
            raise FileNotFoundError(f"{packages_path}: {name} points to missing file {filename}")
        actual_size = deb_path.stat().st_size
        if actual_size != expected_size:
            raise RuntimeError(
                f"{packages_path}: {name} Size mismatch (index={expected_size}, disk={actual_size})"
            )
        actual_sha256 = hashlib.sha256(deb_path.read_bytes()).hexdigest()
        if actual_sha256 != expected_sha256:
            raise RuntimeError(
                f"{packages_path}: {name} SHA256 mismatch (index={expected_sha256}, disk={actual_sha256})"
            )
    return stanzas


def sign_and_verify_releases(repo_root: pathlib.Path, suites: List[str], gpg_key_id: str) -> None:
    gpg = shutil.which("gpg") or "/opt/homebrew/bin/gpg"
    gpgv = shutil.which("gpgv") or "/opt/homebrew/bin/gpgv"
    keyring = repo_root / "blance-archive-keyring.gpg"
    if not keyring.is_file():
        raise FileNotFoundError(f"Missing public keyring for signature verification: {keyring}")

    targets = [repo_root / "dists" / s for s in suites] + [repo_root]
    for target_dir in targets:
        rel = target_dir / "Release"
        inrel = target_dir / "InRelease"
        relgpg = target_dir / "Release.gpg"
        for p in (inrel, relgpg):
            if p.exists():
                p.unlink()
        subprocess.run(
            [
                gpg,
                "--batch",
                "--yes",
                "--digest-algo",
                "SHA512",
                "--default-key",
                gpg_key_id,
                "--clearsign",
                "-o",
                str(inrel),
                str(rel),
            ],
            check=True,
        )
        subprocess.run(
            [
                gpg,
                "--batch",
                "--yes",
                "--digest-algo",
                "SHA512",
                "--default-key",
                gpg_key_id,
                "-abs",
                "-o",
                str(relgpg),
                str(rel),
            ],
            check=True,
        )
        subprocess.run(
            [gpgv, "--keyring", str(keyring), str(inrel)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [gpgv, "--keyring", str(keyring), str(relgpg), str(rel)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [gpg, "--verify", str(inrel)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    print(f"[sign] Signed & verified Release/InRelease/Release.gpg for suites={suites} + flat root")


def generate_setup_sh(
    repo_root: pathlib.Path,
    default_repo_url: str,
    primary_suite: str,
    gpg_fingerprint: str,
    keyring_sha256: str,
) -> None:
    base_url = default_repo_url.rstrip("/")
    script = f"""#!/var/jb/bin/sh
# Setup script for blance714 Rootless APT Repository (Apple platforms: tvOS & iOS, /var/jb)
# Usage:
#   curl -fsSL {base_url}/setup.sh | sudo sh
#   REPO_URL="https://apt.blance714.site" curl -fsSL https://apt.blance714.site/setup.sh | sudo sh

set -eu

REPO_URL="${{1:-${{REPO_URL:-{base_url}}}}}"
while [ "${{REPO_URL%/}}" != "$REPO_URL" ]; do
  REPO_URL="${{REPO_URL%/}}"
done
PREFIX="${{JB_PREFIX:-/var/jb}}"
SUITE="${{APT_SUITE:-{primary_suite}}}"
KEYRING_DIR="${{PREFIX}}/usr/share/keyrings"
KEYRING_PATH="${{KEYRING_DIR}}/blance-archive-keyring.gpg"
SOURCES_DIR="${{PREFIX}}/etc/apt/sources.list.d"
SOURCES_PATH="${{SOURCES_DIR}}/blance.sources"
EXPECTED_KEYRING_SHA256="{keyring_sha256}"
KEY_FINGERPRINT="{gpg_fingerprint}"

log() {{
  printf '[blance-apt] %s\\n' "$*"
}}

die() {{
  printf '[blance-apt] ERROR: %s\\n' "$*" >&2
  exit 1
}}

download_keyring() {{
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
    "${{PREFIX}}/usr/bin/curl"|"/private${{PREFIX}}/usr/bin/curl") ;;
    *)
      if [ -x "${{PREFIX}}/usr/bin/curl" ]; then
        rm -f "$_dst"
        if "${{PREFIX}}/usr/bin/curl" -fsSL "$_url" -o "$_dst" && [ -s "$_dst" ]; then
          return 0
        fi
        log "${{PREFIX}}/usr/bin/curl failed, trying fallback downloader ..."
      fi
      ;;
  esac

  if command -v wget >/dev/null 2>&1; then
    rm -f "$_dst"
    if wget -qO "$_dst" "$_url" && [ -s "$_dst" ]; then
      return 0
    fi
    log "wget failed, trying fallback downloader ..."
  elif [ -x "${{PREFIX}}/usr/bin/wget" ]; then
    rm -f "$_dst"
    if "${{PREFIX}}/usr/bin/wget" -qO "$_dst" "$_url" && [ -s "$_dst" ]; then
      return 0
    fi
    log "${{PREFIX}}/usr/bin/wget failed, trying fallback downloader ..."
  fi

  _apt_helper=""
  if [ -x "${{PREFIX}}/usr/libexec/apt/apt-helper" ]; then
    _apt_helper="${{PREFIX}}/usr/libexec/apt/apt-helper"
  elif command -v apt-helper >/dev/null 2>&1; then
    _apt_helper="$(command -v apt-helper)"
  elif [ -x "/usr/libexec/apt/apt-helper" ]; then
    _apt_helper="/usr/libexec/apt/apt-helper"
  elif [ -x "/usr/lib/apt/apt-helper" ]; then
    _apt_helper="/usr/lib/apt/apt-helper"
  fi

  if [ -n "$_apt_helper" ]; then
    log "Downloading with ${{_apt_helper}} ..."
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
}}

compute_sha256() {{
  _file="$1"
  _out=""
  if command -v sha256sum >/dev/null 2>&1; then
    _out="$(sha256sum "$_file")"
    set -f
    set -- $_out
    printf '%s\\n' "${{1:-}}"
  elif command -v shasum >/dev/null 2>&1; then
    _out="$(shasum -a 256 "$_file")"
    set -f
    set -- $_out
    printf '%s\\n' "${{1:-}}"
  elif command -v openssl >/dev/null 2>&1; then
    _out="$(openssl dgst -sha256 "$_file")"
    printf '%s\\n' "${{_out##* }}"
  fi
}}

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

TMP_DIR="$(mktemp -d "${{TMPDIR:-/tmp}}/blance-apt.XXXXXX")"
chmod 0755 "$TMP_DIR"
TMP_KEY="${{TMP_DIR}}/blance-archive-keyring.gpg"
trap 'rm -rf "$TMP_DIR"' EXIT

KEY_URL="${{REPO_URL}}/blance-archive-keyring.gpg"
log "Downloading archive keyring from ${{KEY_URL}} ..."

download_keyring "$KEY_URL" "$TMP_KEY" || die "Failed to download archive keyring (tried curl, wget, and apt-helper)."

[ -s "$TMP_KEY" ] || die "Downloaded keyring is empty."

ACTUAL_SHA256="$(compute_sha256 "$TMP_KEY")"

if [ -n "$ACTUAL_SHA256" ]; then
  if [ "$ACTUAL_SHA256" != "$EXPECTED_KEYRING_SHA256" ]; then
    die "Keyring SHA256 mismatch! Expected ${{EXPECTED_KEYRING_SHA256}}, got ${{ACTUAL_SHA256}}"
  fi
  log "Verified keyring SHA256 (${{KEY_FINGERPRINT}})."
fi

cp "$TMP_KEY" "$KEYRING_PATH"
chmod 0644 "$KEYRING_PATH"
log "Installed keyring to ${{KEYRING_PATH}}"

cat > "$SOURCES_PATH" <<EOF
Types: deb
URIs: ${{REPO_URL}}/
Suites: ${{SUITE}}
Components: {COMPONENTS}
Signed-By: ${{KEYRING_PATH}}
EOF
chmod 0644 "$SOURCES_PATH"
log "Wrote APT source configuration to ${{SOURCES_PATH}}"

APT_GET=""
if [ -x "${{PREFIX}}/usr/bin/apt-get" ]; then
  APT_GET="${{PREFIX}}/usr/bin/apt-get"
elif command -v apt-get >/dev/null 2>&1; then
  APT_GET="$(command -v apt-get)"
fi

if [ -n "$APT_GET" ]; then
  log "Running ${{APT_GET}} update ..."
  "$APT_GET" update
  log "Done! Optionally run: apt-get install -y blance-archive-keyring"
else
  log "apt-get not found; keyring and sources file installed successfully."
fi
"""
    out = repo_root / "setup.sh"
    out.write_text(script, encoding="utf-8")
    os.chmod(out, 0o755)


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KiB"
    return f"{size_bytes / (1024 * 1024):.2f} MiB"


def generate_index_html(
    repo_root: pathlib.Path,
    packages: List[Dict[str, str]],
    default_repo_url: str,
    suites: List[str],
    archs: List[str],
    gpg_fingerprint: str,
    date_utc: str,
) -> None:
    base_url = default_repo_url.rstrip("/")
    primary_suite = suites[0]

    pkg_records = []
    arch_counts: Dict[str, int] = {}
    sections = set()
    total_bytes = 0

    for pkg in sorted(packages, key=lambda p: (p.get("Package", "").lower(), p.get("Version", ""))):
        name = pkg.get("Package", "")
        version = pkg.get("Version", "")
        arch = pkg.get("Architecture", "unknown")
        section = pkg.get("Section", "Uncategorized")
        size_bytes = int(pkg.get("Size", "0") or 0)
        filename = pkg.get("Filename", "")
        desc_full = pkg.get("Description", "")
        summary = desc_full.splitlines()[0].strip() if desc_full else ""
        homepage = pkg.get("Homepage", "")

        arch_counts[arch] = arch_counts.get(arch, 0) + 1
        sections.add(section)
        total_bytes += size_bytes

        pkg_records.append(
            {
                "name": name,
                "version": version,
                "arch": arch,
                "section": section,
                "size": size_bytes,
                "sizeHuman": format_size(size_bytes),
                "filename": filename,
                "summary": summary,
                "homepage": homepage,
            }
        )

    pkg_json = json.dumps(pkg_records, ensure_ascii=False).replace("</", "<\\/")
    sections_sorted = sorted(sections, key=str.lower)
    section_options = "\n".join(
        f'          <option value="{html.escape(s)}">{html.escape(s)}</option>'
        for s in sections_sorted
    )
    arch_options_list = sorted(
        set(archs) | set(arch_counts.keys()),
        key=lambda a: (a == "all", a),
    )
    arch_options = "\n".join(
        f'          <option value="{html.escape(a)}">{html.escape(a)} ({arch_counts.get(a, 0)})</option>'
        for a in arch_options_list
    )
    arch_summary = " · ".join(f"{k}: {v}" for k, v in sorted(arch_counts.items(), key=lambda kv: (kv[0] == "all", kv[0])))
    arch_badge_text = " · ".join(archs)
    suites_display = " / ".join(suites) + " + flat"
    suite_links = "\n".join(
        f'        <a class="key-pill" href="dists/{html.escape(s)}/InRelease">dists/{html.escape(s)}/InRelease</a>'
        for s in suites
    )
    fpr_spaced = " ".join(gpg_fingerprint[i : i + 4] for i in range(0, len(gpg_fingerprint), 4))

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>blance714 Rootless APT Repository</title>
  <style>
    :root {{
      --bg: #0b0f17;
      --bg-elev: #111827;
      --bg-card: #151e2e;
      --border: #243047;
      --text: #e5ecf6;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-soft: rgba(56, 189, 248, 0.14);
      --green: #34d399;
      --green-soft: rgba(52, 211, 153, 0.14);
      --purple: #a78bfa;
      --purple-soft: rgba(167, 139, 250, 0.14);
      --code-bg: #090d14;
      --radius: 12px;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, Helvetica, Arial, sans-serif;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: var(--sans);
      background: radial-gradient(circle at top right, #13203a 0%, var(--bg) 45%);
      color: var(--text);
      line-height: 1.55;
      min-height: 100vh;
    }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .wrap {{
      max-width: 1120px;
      margin: 0 auto;
      padding: 36px 20px 72px;
    }}
    header {{
      display: flex;
      flex-direction: column;
      gap: 14px;
      margin-bottom: 28px;
    }}
    .badges {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.02em;
      background: var(--accent-soft);
      color: var(--accent);
      border: 1px solid rgba(56, 189, 248, 0.28);
    }}
    .badge.green {{
      background: var(--green-soft);
      color: var(--green);
      border-color: rgba(52, 211, 153, 0.28);
    }}
    .badge.purple {{
      background: var(--purple-soft);
      color: var(--purple);
      border-color: rgba(167, 139, 250, 0.28);
    }}
    h1 {{
      margin: 0;
      font-size: clamp(26px, 4vw, 36px);
      letter-spacing: -0.02em;
      line-height: 1.15;
    }}
    .subtitle {{
      margin: 0;
      color: var(--muted);
      font-size: 15px;
      max-width: 780px;
    }}
    .stats-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 12px;
      margin-bottom: 24px;
    }}
    .stat {{
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 14px 16px;
    }}
    .stat-label {{
      font-size: 12px;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }}
    .stat-val {{
      font-size: 20px;
      font-weight: 700;
      margin-top: 4px;
    }}
    .stat-sub {{
      font-size: 12px;
      color: var(--muted);
      margin-top: 2px;
      font-family: var(--mono);
      overflow-wrap: break-word;
      word-break: normal;
    }}
    .card {{
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 20px;
      margin-bottom: 20px;
      max-width: 100%;
      overflow: hidden;
    }}
    .card h2 {{
      margin: 0 0 12px;
      font-size: 18px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }}
    .setup-grid {{
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 16px;
    }}
    .setup-grid > div {{
      min-width: 0;
    }}
    @media (min-width: 860px) {{
      .setup-grid {{
        grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      }}
    }}
    .snippet-label {{
      font-size: 13px;
      font-weight: 600;
      color: var(--muted);
      margin-bottom: 6px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }}
    .snippet-label > span {{
      min-width: 0;
      overflow-wrap: anywhere;
    }}
    .snippet-note {{
      margin: 6px 0 0;
      font-size: 12px;
      color: var(--muted);
    }}
    pre {{
      margin: 0;
      background: var(--code-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
      max-width: 100%;
      overflow-x: auto;
      font-family: var(--mono);
      font-size: 12.5px;
      color: #dbeafe;
      line-height: 1.5;
    }}
    button.copy-btn {{
      flex-shrink: 0;
      background: var(--bg-elev);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 4px 10px;
      font-size: 12px;
      cursor: pointer;
      transition: border-color 0.15s, color 0.15s;
    }}
    button.copy-btn:hover {{
      border-color: var(--accent);
      color: var(--accent);
    }}
    .key-links {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin-top: 14px;
      font-size: 13px;
    }}
    .key-pill {{
      background: var(--code-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 12px;
      font-family: var(--mono);
      font-size: 12px;
    }}
    .controls {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin-bottom: 14px;
    }}
    .controls input, .controls select {{
      background: var(--code-bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 9px 12px;
      font-size: 14px;
      outline: none;
    }}
    .controls input {{
      flex: 1 1 260px;
    }}
    .controls input:focus, .controls select:focus {{
      border-color: var(--accent);
    }}
    .table-wrap {{
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: 10px;
      background: var(--code-bg);
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 13.5px;
    }}
    th, td {{
      padding: 10px 12px;
      text-align: left;
      border-bottom: 1px solid #1b2538;
      vertical-align: top;
    }}
    th {{
      background: #101726;
      color: var(--muted);
      font-weight: 600;
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      position: sticky;
      top: 0;
    }}
    tr:last-child td {{ border-bottom: none; }}
    tr:hover td {{ background: rgba(56, 189, 248, 0.04); }}
    .pkg-name {{
      font-family: var(--mono);
      font-weight: 600;
      color: #f8fafc;
      white-space: nowrap;
    }}
    .pkg-ver {{
      font-family: var(--mono);
      color: var(--green);
      white-space: nowrap;
    }}
    .pkg-arch {{
      font-family: var(--mono);
      font-size: 12px;
      padding: 2px 7px;
      border-radius: 6px;
      background: var(--bg-elev);
      border: 1px solid var(--border);
      white-space: nowrap;
    }}
    .pkg-arch.all {{
      color: var(--purple);
      border-color: rgba(167, 139, 250, 0.35);
    }}
    .pkg-desc {{
      color: var(--muted);
      max-width: 440px;
    }}
    .pkg-size {{
      font-family: var(--mono);
      color: var(--muted);
      white-space: nowrap;
      text-align: right;
    }}
    .empty {{
      text-align: center;
      padding: 32px;
      color: var(--muted);
    }}
    footer {{
      margin-top: 28px;
      text-align: center;
      color: var(--muted);
      font-size: 12.5px;
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="badges">
        <span class="badge">Apple Rootless (tvOS &amp; iOS)</span>
        <span class="badge green">{html.escape(arch_badge_text)}</span>
        <span class="badge purple">Prefix: /var/jb</span>
        <span class="badge">GPG Signed (Ed25519)</span>
      </div>
      <h1>blance714 Rootless APT Repository</h1>
      <p class="subtitle">
        Unified static APT repository for rootless Apple platforms (tvOS &amp; iOS, <code>/var/jb</code>),
        supporting standard suites (<code>dists/stable</code>, <code>dists/tvos</code>) and flat root <code>./</code>
        for CLI <code>apt</code>, Sileo, and Zebra.
      </p>
    </header>

    <section class="stats-grid">
      <div class="stat">
        <div class="stat-label">Packages Indexed</div>
        <div class="stat-val" id="stat-count">{len(pkg_records)}</div>
        <div class="stat-sub">{html.escape(arch_summary)}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Total Archive Size</div>
        <div class="stat-val">{format_size(total_bytes)}</div>
        <div class="stat-sub">Suites: {html.escape(suites_display)}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Last Updated (UTC)</div>
        <div class="stat-val" style="font-size:15px;padding-top:4px">{html.escape(date_utc)}</div>
        <div class="stat-sub">SHA256 + SHA512 Signed</div>
      </div>
      <div class="stat">
        <div class="stat-label">GPG Signing Key</div>
        <div class="stat-val" style="font-size:14px;padding-top:4px;font-family:var(--mono)">{html.escape(gpg_fingerprint[-16:])}</div>
        <div class="stat-sub">{html.escape(fpr_spaced)}</div>
      </div>
    </section>

    <section class="card">
      <h2>Quick Setup</h2>
      <div class="setup-grid">
        <div>
          <div class="snippet-label">
            <span>1. One-Line CLI Setup (Rootless /var/jb)</span>
            <button class="copy-btn" data-copy="cmd-oneliner">Copy</button>
          </div>
          <pre id="cmd-oneliner">curl -fsSL {html.escape(base_url)}/setup.sh | sudo sh</pre>

          <div class="snippet-label" style="margin-top:14px">
            <span>Sileo / Zebra Repo URL (paste directly)</span>
            <button class="copy-btn" data-copy="cmd-sileo">Copy</button>
          </div>
          <pre id="cmd-sileo">{html.escape(base_url)}/</pre>

          <div class="snippet-label" style="margin-top:14px">
            <span>Flat CLI APT (zero-key quick add)</span>
            <button class="copy-btn" data-copy="cmd-flat">Copy</button>
          </div>
          <pre id="cmd-flat">deb [trusted=yes] {html.escape(base_url)}/ ./</pre>
          <p class="snippet-note">For verified flat APT, install the keyring first and swap <code>[trusted=yes]</code> for <code>[signed-by=/var/jb/usr/share/keyrings/blance-archive-keyring.gpg]</code>.</p>
        </div>

        <div>
          <div class="snippet-label">
            <span>2. Manual DEB822 (/var/jb/etc/apt/sources.list.d/blance.sources)</span>
            <button class="copy-btn" data-copy="cmd-deb822">Copy</button>
          </div>
          <pre id="cmd-deb822">Types: deb
URIs: {html.escape(base_url)}/
Suites: {html.escape(primary_suite)}
Components: {COMPONENTS}
Signed-By: /var/jb/usr/share/keyrings/blance-archive-keyring.gpg</pre>
          <p class="snippet-note">Using <code>setup.sh</code> installs the Ed25519 keyring and writes this file automatically (or swap <code>Signed-By</code> for <code>Trusted: yes</code> if skipping keyring setup).</p>
        </div>
      </div>

      <div class="key-links">
        <a class="key-pill" href="blance-archive-keyring.gpg">blance-archive-keyring.gpg</a>
        <a class="key-pill" href="blance-archive-keyring.asc">blance-archive-keyring.asc</a>
        <a class="key-pill" href="setup.sh">setup.sh</a>
{suite_links}
        <a class="key-pill" href="InRelease">InRelease (flat)</a>
      </div>
    </section>

    <section class="card">
      <h2>
        <span>Hosted Packages</span>
        <span style="font-size:13px;font-weight:500;color:var(--muted)" id="shown-count">Showing {len(pkg_records)} of {len(pkg_records)}</span>
      </h2>

      <div class="controls">
        <input id="search" type="search" placeholder="Search package name, version, section, or description..." autocomplete="off">
        <select id="arch-filter">
          <option value="">All Architectures</option>
{arch_options}
        </select>
        <select id="section-filter">
          <option value="">All Sections</option>
{section_options}
        </select>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Package</th>
              <th>Version</th>
              <th>Arch</th>
              <th>Section</th>
              <th>Description</th>
              <th style="text-align:right">Size</th>
            </tr>
          </thead>
          <tbody id="pkg-tbody"></tbody>
        </table>
      </div>
    </section>

    <footer>
      Served via Cloudflare R2 · Source: <a href="https://github.com/blance714/darwin-apt">blance714/darwin-apt</a>
    </footer>
  </div>

  <script>
    const PACKAGES = {pkg_json};

    // Automatically adapt displayed repo URLs when accessed via preview/mirror domains
    (function adaptRepoUrl() {{
      if (window.location.protocol === "http:" || window.location.protocol === "https:") {{
        const path = window.location.pathname.replace(/\\/index\\.html$/, "").replace(/\\/+$/, "");
        const liveBase = window.location.origin + path;
        document.getElementById("cmd-oneliner").textContent =
          `curl -fsSL ${{liveBase}}/setup.sh | sudo sh`;
        document.getElementById("cmd-sileo").textContent =
          `${{liveBase}}/`;
        document.getElementById("cmd-flat").textContent =
          `deb [trusted=yes] ${{liveBase}}/ ./`;
        document.getElementById("cmd-deb822").textContent =
`Types: deb
URIs: ${{liveBase}}/
Suites: {primary_suite}
Components: {COMPONENTS}
Signed-By: /var/jb/usr/share/keyrings/blance-archive-keyring.gpg`;
      }}
    }})();

    document.querySelectorAll(".copy-btn").forEach((btn) => {{
      btn.addEventListener("click", async () => {{
        const target = document.getElementById(btn.dataset.copy);
        try {{
          await navigator.clipboard.writeText(target.textContent);
          const orig = btn.textContent;
          btn.textContent = "Copied!";
          setTimeout(() => (btn.textContent = orig), 1400);
        }} catch (_) {{}}
      }});
    }});

    const searchInput = document.getElementById("search");
    const archFilter = document.getElementById("arch-filter");
    const sectionFilter = document.getElementById("section-filter");
    const tbody = document.getElementById("pkg-tbody");
    const shownCount = document.getElementById("shown-count");

    function esc(str) {{
      return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }}

    function render() {{
      const q = searchInput.value.trim().toLowerCase();
      const arch = archFilter.value;
      const sec = sectionFilter.value;

      const filtered = PACKAGES.filter((p) => {{
        if (arch && p.arch !== arch) return false;
        if (sec && p.section !== sec) return false;
        if (!q) return true;
        return (
          p.name.toLowerCase().includes(q) ||
          p.version.toLowerCase().includes(q) ||
          p.section.toLowerCase().includes(q) ||
          p.summary.toLowerCase().includes(q)
        );
      }});

      shownCount.textContent = `Showing ${{filtered.length}} of ${{PACKAGES.length}}`;

      if (filtered.length === 0) {{
        tbody.innerHTML = '<tr><td colspan="6" class="empty">No matching packages found.</td></tr>';
        return;
      }}

      tbody.innerHTML = filtered
        .map((p) => `
          <tr>
            <td class="pkg-name"><a href="${{esc(p.filename)}}">${{esc(p.name)}}</a></td>
            <td class="pkg-ver">${{esc(p.version)}}</td>
            <td><span class="pkg-arch ${{p.arch === "all" ? "all" : ""}}">${{esc(p.arch)}}</span></td>
            <td>${{esc(p.section)}}</td>
            <td class="pkg-desc">${{esc(p.summary)}}</td>
            <td class="pkg-size">${{esc(p.sizeHuman)}}</td>
          </tr>
        `)
        .join("");
    }}

    searchInput.addEventListener("input", render);
    archFilter.addEventListener("change", render);
    sectionFilter.addEventListener("change", render);
    render();
  </script>
</body>
</html>
"""
    (repo_root / "index.html").write_text(page, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate APT Release metadata, setup.sh, and index.html")
    parser.add_argument("--repo-root", required=True, type=pathlib.Path)
    parser.add_argument("--repo-url", required=True)
    parser.add_argument("--gpg-fingerprint", required=True)
    parser.add_argument("--suites", default="stable,tvos")
    parser.add_argument("--archs", default="appletvos-arm64,all")
    parser.add_argument(
        "--base-packages",
        action="append",
        type=pathlib.Path,
        default=None,
        help="Existing Packages index file(s) to merge with local pool/main/*.deb (repeatable)",
    )
    parser.add_argument(
        "--keep-versions",
        action="store_true",
        help="When merging with --base-packages, key stanzas by (Package, Version, Architecture) instead of (Package, Architecture)",
    )
    parser.add_argument(
        "--sign",
        action="store_true",
        help="Also GPG-sign all suite Release files and flat ./Release into InRelease + Release.gpg and verify",
    )
    args = parser.parse_args()

    repo_root: pathlib.Path = args.repo_root.resolve()
    suites = [s.strip() for s in args.suites.split(",") if s.strip()]
    archs = [a.strip() for a in args.archs.split(",") if a.strip()]

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    date_rfc2822 = email.utils.format_datetime(now_utc, usegmt=False)
    date_human = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")

    allow_remote_missing = bool(args.base_packages)
    if args.base_packages:
        _, archs = merge_and_write_packages(
            repo_root=repo_root,
            base_packages_files=args.base_packages,
            suites=suites,
            archs=archs,
            keep_versions=args.keep_versions,
        )

    # 1. Verify flat Packages and every suite/arch Packages index against pool/
    flat_pkgs = verify_packages_index(
        repo_root, repo_root / "Packages", allow_remote_missing=allow_remote_missing
    )
    suite_counts: Dict[str, Dict[str, int]] = {}
    for suite in suites:
        suite_counts[suite] = {}
        for arch in archs:
            pkg_index = repo_root / "dists" / suite / COMPONENTS / f"binary-{arch}" / "Packages"
            stanzas = verify_packages_index(
                repo_root, pkg_index, allow_remote_missing=allow_remote_missing
            )
            suite_counts[suite][arch] = len(stanzas)

    # 2. Write component Release + suite Release for each suite
    for suite in suites:
        write_component_releases(repo_root, suite, archs)
        suite_rel_files: List[str] = []
        for arch in archs:
            suite_rel_files.extend(
                [
                    f"{COMPONENTS}/binary-{arch}/Packages",
                    f"{COMPONENTS}/binary-{arch}/Packages.gz",
                    f"{COMPONENTS}/binary-{arch}/Packages.xz",
                    f"{COMPONENTS}/binary-{arch}/Packages.zst",
                    f"{COMPONENTS}/binary-{arch}/Release",
                ]
            )
        suite_release = build_release_file(
            repo_root / "dists" / suite, suite_rel_files, date_rfc2822, suite, suite, archs
        )
        (repo_root / "dists" / suite / "Release").write_text(suite_release, encoding="utf-8")

    # 3. Write flat root ./Release (Sileo / Zebra / flat APT clients)
    flat_rel_files = ["Packages", "Packages.gz", "Packages.xz", "Packages.zst"]
    flat_release = build_release_file(
        repo_root, flat_rel_files, date_rfc2822, "stable", "stable", archs
    )
    (repo_root / "Release").write_text(flat_release, encoding="utf-8")

    # 4. Generate setup.sh & index.html
    keyring_path = repo_root / "blance-archive-keyring.gpg"
    if not keyring_path.is_file():
        raise FileNotFoundError(f"Missing public keyring: {keyring_path}")
    keyring_sha256 = hashlib.sha256(keyring_path.read_bytes()).hexdigest()

    generate_setup_sh(repo_root, args.repo_url, suites[0], args.gpg_fingerprint, keyring_sha256)
    generate_index_html(repo_root, flat_pkgs, args.repo_url, suites, archs, args.gpg_fingerprint, date_human)

    # 5. Optionally GPG-sign and verify
    if args.sign:
        sign_and_verify_releases(repo_root, suites, args.gpg_fingerprint)

    summary = ", ".join(
        f"{s}=(" + "/".join(f"{a}:{suite_counts[s][a]}" for a in archs) + ")"
        for s in suites
    )
    print(f"[metadata] Verified & generated metadata: flat={len(flat_pkgs)}, {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
