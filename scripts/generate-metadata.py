#!/usr/bin/env python3
"""
Generate APT Release metadata (standard suite + flat layout), verify Packages
integrity against pool/, and render setup.sh + index.html for tvos-apt.
"""

from __future__ import annotations

import argparse
import datetime
import email.utils
import hashlib
import html
import json
import os
import pathlib
import sys
from typing import Dict, List, Tuple


ORIGIN = "blance714 tvOS Rootless"
LABEL = "blance714 tvOS Rootless"
SUITE = "tvos"
CODENAME = "tvos"
VERSION = "1.0"
ARCHITECTURES = "appletvos-arm64 all"
COMPONENTS = "main"
DESCRIPTION = "Rootless APT repository for tvOS (appletvos-arm64, /var/jb)"


def file_hashes(path: pathlib.Path) -> Tuple[int, Dict[str, str]]:
    data = path.read_bytes()
    return len(data), {
        "MD5Sum": hashlib.md5(data).hexdigest(),
        "SHA1": hashlib.sha1(data).hexdigest(),
        "SHA256": hashlib.sha256(data).hexdigest(),
        "SHA512": hashlib.sha512(data).hexdigest(),
    }


def write_component_releases(repo_root: pathlib.Path) -> None:
    for arch in ("appletvos-arm64", "all"):
        rel_path = repo_root / "dists" / SUITE / COMPONENTS / f"binary-{arch}" / "Release"
        rel_path.parent.mkdir(parents=True, exist_ok=True)
        content = (
            f"Archive: {SUITE}\n"
            f"Codename: {CODENAME}\n"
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
        f"Codename: {CODENAME}",
        f"Version: {VERSION}",
        f"Architectures: {ARCHITECTURES}",
        f"Components: {COMPONENTS}",
        f"Description: {DESCRIPTION}",
        f"Date: {date_rfc2822}",
    ]

    for algo in ("MD5Sum", "SHA1", "SHA256", "SHA512"):
        lines.append(f"{algo}:")
        for rel, size, hashes in entries:
            lines.append(f" {hashes[algo]} {size:16d} {rel}")

    return "\n".join(lines) + "\n"


def parse_packages(packages_path: pathlib.Path) -> List[Dict[str, str]]:
    text = packages_path.read_text(encoding="utf-8", errors="replace")
    stanzas: List[Dict[str, str]] = []
    current: Dict[str, str] = {}
    last_key: str | None = None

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


def verify_packages_index(repo_root: pathlib.Path, packages_path: pathlib.Path) -> List[Dict[str, str]]:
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
        deb_path = repo_root / filename
        if not deb_path.is_file():
            raise FileNotFoundError(f"{packages_path}: {name} points to missing file {filename}")
        actual_size = deb_path.stat().st_size
        expected_size = int(pkg.get("Size", "-1"))
        if actual_size != expected_size:
            raise RuntimeError(
                f"{packages_path}: {name} Size mismatch (index={expected_size}, disk={actual_size})"
            )
        expected_sha256 = pkg.get("SHA256", "")
        if expected_sha256:
            actual_sha256 = hashlib.sha256(deb_path.read_bytes()).hexdigest()
            if actual_sha256 != expected_sha256:
                raise RuntimeError(
                    f"{packages_path}: {name} SHA256 mismatch (index={expected_sha256}, disk={actual_sha256})"
                )
    return stanzas


def generate_setup_sh(
    repo_root: pathlib.Path,
    default_repo_url: str,
    gpg_fingerprint: str,
    keyring_sha256: str,
) -> None:
    base_url = default_repo_url.rstrip("/")
    script = f"""#!/var/jb/bin/sh
# Setup script for blance714 tvOS Rootless APT Repository (appletvos-arm64, /var/jb)
# Usage:
#   curl -fsSL {base_url}/setup.sh | sudo sh
#   REPO_URL="https://apt.example.com" curl -fsSL https://apt.example.com/setup.sh | sudo sh

set -eu

REPO_URL="${{1:-${{REPO_URL:-{base_url}}}}}"
REPO_URL="$(printf '%s' "$REPO_URL" | sed 's:/*$::')"
PREFIX="${{JB_PREFIX:-/var/jb}}"
KEYRING_DIR="${{PREFIX}}/usr/share/keyrings"
KEYRING_PATH="${{KEYRING_DIR}}/blance-tvos-archive-keyring.gpg"
SOURCES_DIR="${{PREFIX}}/etc/apt/sources.list.d"
SOURCES_PATH="${{SOURCES_DIR}}/blance-tvos.sources"
EXPECTED_KEYRING_SHA256="{keyring_sha256}"
KEY_FINGERPRINT="{gpg_fingerprint}"

log() {{
  printf '[tvos-apt] %s\\n' "$*"
}}

die() {{
  printf '[tvos-apt] ERROR: %s\\n' "$*" >&2
  exit 1
}}

if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then
    exec sudo REPO_URL="$REPO_URL" JB_PREFIX="$PREFIX" sh "$0" "$@"
  fi
  die "Please run as root (e.g. pipe into 'sudo sh')."
fi

if [ ! -d "$PREFIX" ]; then
  die "Rootless prefix '$PREFIX' does not exist. Set JB_PREFIX if using a custom prefix."
fi

mkdir -p "$KEYRING_DIR" "$SOURCES_DIR"

TMP_KEY="$(mktemp "${{TMPDIR:-/tmp}}/blance-tvos-keyring.XXXXXX")"
trap 'rm -f "$TMP_KEY"' EXIT

KEY_URL="${{REPO_URL}}/blance-tvos-archive-keyring.gpg"
log "Downloading archive keyring from ${{KEY_URL}} ..."

if command -v curl >/dev/null 2>&1; then
  curl -fsSL "$KEY_URL" -o "$TMP_KEY"
elif [ -x "${{PREFIX}}/usr/bin/curl" ]; then
  "${{PREFIX}}/usr/bin/curl" -fsSL "$KEY_URL" -o "$TMP_KEY"
elif command -v wget >/dev/null 2>&1; then
  wget -qO "$TMP_KEY" "$KEY_URL"
else
  die "Neither curl nor wget found in PATH."
fi

[ -s "$TMP_KEY" ] || die "Downloaded keyring is empty."

ACTUAL_SHA256=""
if command -v sha256sum >/dev/null 2>&1; then
  ACTUAL_SHA256="$(sha256sum "$TMP_KEY" | awk '{{print $1}}')"
elif command -v shasum >/dev/null 2>&1; then
  ACTUAL_SHA256="$(shasum -a 256 "$TMP_KEY" | awk '{{print $1}}')"
elif command -v openssl >/dev/null 2>&1; then
  ACTUAL_SHA256="$(openssl dgst -sha256 "$TMP_KEY" | awk '{{print $NF}}')"
fi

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
Suites: {SUITE}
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
  log "Done! Optionally run: apt-get install -y blance-tvos-keyring"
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
    gpg_fingerprint: str,
    date_utc: str,
) -> None:
    base_url = default_repo_url.rstrip("/")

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
    arch_summary = " · ".join(f"{k}: {v}" for k, v in sorted(arch_counts.items()))
    fpr_spaced = " ".join(gpg_fingerprint[i : i + 4] for i in range(0, len(gpg_fingerprint), 4))

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>blance714 tvOS Rootless APT Repository</title>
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
      max-width: 760px;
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
      word-break: break-all;
    }}
    .card {{
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 20px;
      margin-bottom: 20px;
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
      grid-template-columns: 1fr;
      gap: 16px;
    }}
    @media (min-width: 860px) {{
      .setup-grid {{
        grid-template-columns: 1fr 1fr;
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
    }}
    pre {{
      margin: 0;
      background: var(--code-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
      overflow-x: auto;
      font-family: var(--mono);
      font-size: 12.5px;
      color: #dbeafe;
      line-height: 1.5;
    }}
    button.copy-btn {{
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
        <span class="badge">tvOS Rootless</span>
        <span class="badge green">appletvos-arm64 &amp; all</span>
        <span class="badge purple">Prefix: /var/jb</span>
        <span class="badge">GPG Signed (Ed25519)</span>
      </div>
      <h1>blance714 tvOS Rootless APT Repository</h1>
      <p class="subtitle">
        Static, dual-layout APT repository (standard <code>dists/tvos/main</code> suite &amp; flat root <code>./</code>)
        built for rootless tvOS (<code>appletvos-arm64</code>, <code>/var/jb</code>) with Procursus packages.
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
        <div class="stat-sub">Suite: {SUITE} / {COMPONENTS}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Last Updated (UTC)</div>
        <div class="stat-val" style="font-size:15px;padding-top:4px">{html.escape(date_utc)}</div>
        <div class="stat-sub">Dual Suite + Flat Signed</div>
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
            <span>1. One-Line Setup (Rootless tvOS)</span>
            <button class="copy-btn" data-copy="cmd-oneliner">Copy</button>
          </div>
          <pre id="cmd-oneliner">curl -fsSL {html.escape(base_url)}/setup.sh | sudo sh</pre>

          <div class="snippet-label" style="margin-top:14px">
            <span>Flat Repo Fallback (single-line sources.list)</span>
            <button class="copy-btn" data-copy="cmd-flat">Copy</button>
          </div>
          <pre id="cmd-flat">deb [signed-by=/var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg] {html.escape(base_url)}/ ./</pre>
        </div>

        <div>
          <div class="snippet-label">
            <span>2. Manual DEB822 (/var/jb/etc/apt/sources.list.d/blance-tvos.sources)</span>
            <button class="copy-btn" data-copy="cmd-deb822">Copy</button>
          </div>
          <pre id="cmd-deb822">Types: deb
URIs: {html.escape(base_url)}/
Suites: {SUITE}
Components: {COMPONENTS}
Signed-By: /var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg</pre>
        </div>
      </div>

      <div class="key-links">
        <a class="key-pill" href="blance-tvos-archive-keyring.gpg">blance-tvos-archive-keyring.gpg</a>
        <a class="key-pill" href="blance-tvos-archive-keyring.asc">blance-tvos-archive-keyring.asc</a>
        <a class="key-pill" href="setup.sh">setup.sh</a>
        <a class="key-pill" href="dists/{SUITE}/InRelease">dists/{SUITE}/InRelease</a>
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
          <option value="appletvos-arm64">appletvos-arm64</option>
          <option value="all">all</option>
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
      Hosted on GitHub Pages · Repository: <a href="https://github.com/blance714/tvos-apt">blance714/tvos-apt</a>
    </footer>
  </div>

  <script>
    const PACKAGES = {pkg_json};

    // Automatically adapt displayed repo URLs when accessed via a custom domain (e.g. Cloudflare)
    (function adaptRepoUrl() {{
      if (window.location.protocol === "http:" || window.location.protocol === "https:") {{
        const path = window.location.pathname.replace(/\\/index\\.html$/, "").replace(/\\/+$/, "");
        const liveBase = window.location.origin + path;
        document.getElementById("cmd-oneliner").textContent =
          `curl -fsSL ${{liveBase}}/setup.sh | sudo sh`;
        document.getElementById("cmd-flat").textContent =
          `deb [signed-by=/var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg] ${{liveBase}}/ ./`;
        document.getElementById("cmd-deb822").textContent =
`Types: deb
URIs: ${{liveBase}}/
Suites: {SUITE}
Components: {COMPONENTS}
Signed-By: /var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg`;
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
    args = parser.parse_args()

    repo_root: pathlib.Path = args.repo_root.resolve()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    date_rfc2822 = email.utils.format_datetime(now_utc, usegmt=False)
    date_human = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")

    # 1. Verify all three Packages indices against actual pool/ files
    suite_arm64_pkgs = verify_packages_index(
        repo_root, repo_root / "dists" / SUITE / COMPONENTS / "binary-appletvos-arm64" / "Packages"
    )
    suite_all_pkgs = verify_packages_index(
        repo_root, repo_root / "dists" / SUITE / COMPONENTS / "binary-all" / "Packages"
    )
    flat_pkgs = verify_packages_index(repo_root, repo_root / "Packages")

    # 2. Write component Release files
    write_component_releases(repo_root)

    # 3. Write standard suite dists/tvos/Release
    suite_rel_files = [
        f"{COMPONENTS}/binary-appletvos-arm64/Packages",
        f"{COMPONENTS}/binary-appletvos-arm64/Packages.gz",
        f"{COMPONENTS}/binary-appletvos-arm64/Packages.xz",
        f"{COMPONENTS}/binary-appletvos-arm64/Packages.zst",
        f"{COMPONENTS}/binary-appletvos-arm64/Release",
        f"{COMPONENTS}/binary-all/Packages",
        f"{COMPONENTS}/binary-all/Packages.gz",
        f"{COMPONENTS}/binary-all/Packages.xz",
        f"{COMPONENTS}/binary-all/Packages.zst",
        f"{COMPONENTS}/binary-all/Release",
    ]
    suite_release = build_release_file(
        repo_root / "dists" / SUITE, suite_rel_files, date_rfc2822, SUITE
    )
    (repo_root / "dists" / SUITE / "Release").write_text(suite_release, encoding="utf-8")

    # 4. Write flat root ./Release
    flat_rel_files = ["Packages", "Packages.gz", "Packages.xz", "Packages.zst"]
    flat_release = build_release_file(repo_root, flat_rel_files, date_rfc2822, "stable")
    (repo_root / "Release").write_text(flat_release, encoding="utf-8")

    # 5. Generate setup.sh & index.html
    keyring_path = repo_root / "blance-tvos-archive-keyring.gpg"
    if not keyring_path.is_file():
        raise FileNotFoundError(f"Missing public keyring: {keyring_path}")
    keyring_sha256 = hashlib.sha256(keyring_path.read_bytes()).hexdigest()

    generate_setup_sh(repo_root, args.repo_url, args.gpg_fingerprint, keyring_sha256)
    generate_index_html(repo_root, flat_pkgs, args.repo_url, args.gpg_fingerprint, date_human)

    print(
        f"[metadata] Verified & generated metadata: "
        f"flat={len(flat_pkgs)}, suite-arm64+all={len(suite_arm64_pkgs)}, suite-all={len(suite_all_pkgs)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
