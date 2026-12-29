#!/usr/bin/env python3
"""
Check upstream Node.js (and Python) releases against the currently published
blance714/darwin-apt repository on Cloudflare R2 (falling back to HTTPS).

Outputs GitHub Actions variables (has_work, node_matrix, pending_count) to
$GITHUB_OUTPUT and writes a Markdown report to $GITHUB_STEP_SUMMARY.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


NODE_DIST_INDEX_URL = "https://nodejs.org/dist/index.json"
PYTHON_FTP_URL = "https://www.python.org/ftp/python/"
DEFAULT_REPO_URL = "https://apt.blance714.site"
USER_AGENT = "blance714-darwin-apt-sync/1.0 (+https://github.com/blance714/darwin-apt)"


def normalize_r2_endpoint(raw: str) -> str:
    raw = raw.strip()
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("Invalid R2_ENDPOINT")
    return f"{parsed.scheme}://{parsed.netloc}"


def make_r2_client() -> Optional[Tuple[str, Dict[str, str], str, str]]:
    ep_raw = os.environ.get("R2_ENDPOINT", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    ak = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    sk = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    if not (ep_raw and bucket and ak and sk):
        return None

    aws_bin = shutil.which("aws")
    if not aws_bin:
        for cand in ("/Users/iris/.local/bin/aws", "/opt/homebrew/bin/aws", "/usr/local/bin/aws", "/usr/bin/aws"):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                aws_bin = cand
                break
    if not aws_bin:
        return None

    endpoint = normalize_r2_endpoint(ep_raw)
    env = os.environ.copy()
    env["AWS_ACCESS_KEY_ID"] = ak
    env["AWS_SECRET_ACCESS_KEY"] = sk
    env["AWS_DEFAULT_REGION"] = "auto"
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    env["AWS_REQUEST_CHECKSUM_CALCULATION"] = "when_required"
    env["AWS_RESPONSE_CHECKSUM_VALIDATION"] = "when_required"

    tmp_cfg = tempfile.NamedTemporaryFile("w", prefix="r2-check-cfg-", suffix=".ini", delete=False)
    tmp_cfg.write(
        "[default]\n"
        "region = auto\n"
        "s3 =\n"
        "    preferred_transfer_client = classic\n"
        "    addressing_style = path\n"
    )
    tmp_cfg.close()
    atexit.register(lambda p=tmp_cfg.name: os.path.exists(p) and os.unlink(p))
    env["AWS_CONFIG_FILE"] = tmp_cfg.name
    env["AWS_SHARED_CREDENTIALS_FILE"] = os.devnull
    return aws_bin, env, endpoint, bucket


def fetch_http_text(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_repo_file(
    r2_client: Optional[Tuple[str, Dict[str, str], str, str]],
    repo_url: str,
    rel_path: str,
) -> Tuple[Optional[str], str]:
    """Fetch a file from R2 first, falling back to HTTPS repo_url. Returns (content, source_label)."""
    if r2_client is not None:
        aws_bin, env, endpoint, bucket = r2_client
        with tempfile.NamedTemporaryFile(prefix="r2-obj-", delete=False) as tf:
            tmp_path = tf.name
        try:
            proc = subprocess.run(
                [
                    aws_bin,
                    "--endpoint-url",
                    endpoint,
                    "s3",
                    "cp",
                    f"s3://{bucket}/{rel_path}",
                    tmp_path,
                    "--no-progress",
                ],
                env=env,
                text=True,
                capture_output=True,
            )
            if proc.returncode == 0 and os.path.isfile(tmp_path):
                data = pathlib.Path(tmp_path).read_text(encoding="utf-8", errors="replace")
                return data, f"R2 (`s3://{bucket}/{rel_path}`)"
            print(
                f"[warn] R2 fetch failed for {rel_path} (rc={proc.returncode}), falling back to HTTPS",
                file=sys.stderr,
            )
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    url = f"{repo_url.rstrip('/')}/{rel_path.lstrip('/')}"
    try:
        return fetch_http_text(url), f"HTTPS (`{url}`)"
    except Exception as exc:
        print(f"[warn] HTTPS fetch failed for {url}: {exc}", file=sys.stderr)
        return None, "missing"


def parse_semver(ver: str) -> Tuple[int, ...]:
    cleaned = ver.lstrip("v").split("-", 1)[0]
    parts = []
    for seg in cleaned.split("."):
        try:
            parts.append(int(seg))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def parse_apt_versions(packages_text: Optional[str]) -> Dict[str, str]:
    """Return {Package: Version} for packages of interest from APT Packages text."""
    versions: Dict[str, str] = {}
    if not packages_text:
        return versions
    cur_pkg = ""
    cur_ver = ""
    for line in packages_text.splitlines() + [""]:
        if not line.strip():
            if cur_pkg and cur_ver:
                versions[cur_pkg] = cur_ver
            cur_pkg = ""
            cur_ver = ""
            continue
        if line.startswith("Package:"):
            cur_pkg = line.split(":", 1)[1].strip()
        elif line.startswith("Version:"):
            cur_ver = line.split(":", 1)[1].strip()
    return versions


def fetch_upstream_python_latest() -> Dict[str, str]:
    """Fetch latest upstream Python 3.x minor releases from python.org/ftp/python/."""
    try:
        html_text = fetch_http_text(PYTHON_FTP_URL, timeout=20)
    except Exception as exc:
        print(f"[warn] Unable to query python.org FTP: {exc}", file=sys.stderr)
        return {}
    found = re.findall(r'href="(3\.\d+\.\d+)/"', html_text)
    by_minor: Dict[str, str] = {}
    for ver in found:
        parts = parse_semver(ver)
        if len(parts) < 3:
            continue
        minor = f"{parts[0]}.{parts[1]}"
        if minor not in by_minor or parse_semver(ver) > parse_semver(by_minor[minor]):
            by_minor[minor] = ver
    return by_minor


def write_github_output(path: Optional[str], values: Dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for k, v in values.items():
            if "\n" in v:
                delim = "EOF_SYNC_UPSTREAM"
                fh.write(f"{k}<<{delim}\n{v}\n{delim}\n")
            else:
                fh.write(f"{k}={v}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Check upstream Node.js & Python against R2 darwin-apt")
    parser.add_argument("--mode", choices=("auto", "check-only", "force-node"), default="auto")
    parser.add_argument("--node-majors", default="20,22,24", help="Comma-separated Node.js major versions")
    parser.add_argument("--force-node-version", default="", help="e.g. '20.19.0' or 'latest-20,latest-24'")
    parser.add_argument("--apt-default-node-major", default="22", help="Major version packaged into APT nodejs .deb")
    parser.add_argument("--repo-url", default=DEFAULT_REPO_URL)
    parser.add_argument("--skip-python", action="store_true")
    args = parser.parse_args()

    majors = [m.strip().lstrip("v") for m in args.node_majors.split(",") if m.strip()]
    apt_default_major = args.apt_default_node_major.strip().lstrip("v")

    r2_client = make_r2_client()
    mise_index_raw, mise_src = fetch_repo_file(r2_client, args.repo_url, "mise/node/index.json")
    packages_raw, pkgs_src = fetch_repo_file(
        r2_client, args.repo_url, "dists/stable/main/binary-appletvos-arm64/Packages"
    )

    published_mise_entries: List[Dict[str, Any]] = []
    if mise_index_raw:
        try:
            published_mise_entries = json.loads(mise_index_raw)
        except json.JSONDecodeError as exc:
            print(f"[warn] Could not parse mise/node/index.json: {exc}", file=sys.stderr)

    published_mise_versions = {
        str(entry.get("version", "")).lstrip("v")
        for entry in published_mise_entries
        if isinstance(entry, dict) and entry.get("version")
    }
    published_mise_by_major: Dict[str, str] = {}
    for ver in published_mise_versions:
        maj = ver.split(".", 1)[0]
        if maj not in published_mise_by_major or parse_semver(ver) > parse_semver(published_mise_by_major[maj]):
            published_mise_by_major[maj] = ver

    apt_versions = parse_apt_versions(packages_raw)
    apt_node_ver = apt_versions.get("nodejs", "")
    apt_node_upstream = apt_node_ver.split("-", 1)[0] if apt_node_ver else ""
    apt_python_ver = apt_versions.get("python3", "")

    # Query upstream nodejs.org/dist/index.json
    upstream_node_list: List[Dict[str, Any]] = json.loads(fetch_http_text(NODE_DIST_INDEX_URL))
    upstream_by_ver: Dict[str, Dict[str, Any]] = {}
    upstream_latest_by_major: Dict[str, Dict[str, Any]] = {}
    for item in upstream_node_list:
        ver_str = str(item.get("version", "")).lstrip("v")
        if not ver_str:
            continue
        upstream_by_ver[ver_str] = item
        maj = ver_str.split(".", 1)[0]
        if maj not in upstream_latest_by_major or parse_semver(ver_str) > parse_semver(
            str(upstream_latest_by_major[maj]["version"]).lstrip("v")
        ):
            upstream_latest_by_major[maj] = item

    # Determine desired build matrix
    planned: List[Dict[str, Any]] = []
    rows: List[str] = []

    def make_matrix_entry(item: Dict[str, Any], reason: str) -> Dict[str, Any]:
        ver = str(item["version"]).lstrip("v")
        maj = ver.split(".", 1)[0]
        return {
            "version": ver,
            "major": maj,
            "build_apt": (maj == apt_default_major),
            "date": item.get("date", ""),
            "npm": item.get("npm", ""),
            "v8": item.get("v8", ""),
            "modules": str(item.get("modules", "")),
            "lts": item.get("lts", False),
            "security": bool(item.get("security", False)),
            "reason": reason,
        }

    if args.mode == "force-node":
        specs = [s.strip() for s in args.force_node_version.split(",") if s.strip()]
        if not specs:
            print("ERROR: --mode force-node requires --force-node-version (e.g. '20.19.0' or 'latest-20')", file=sys.stderr)
            return 1
        for spec in specs:
            if spec.startswith("latest-"):
                maj = spec.split("-", 1)[1].lstrip("v")
                item = upstream_latest_by_major.get(maj)
                if not item:
                    raise RuntimeError(f"No upstream Node.js release found for major {maj}")
            else:
                ver = spec.lstrip("v")
                item = upstream_by_ver.get(ver)
                if not item:
                    raise RuntimeError(f"Upstream Node.js version v{ver} not found in nodejs.org/dist/index.json")
            entry = make_matrix_entry(item, "forced")
            planned.append(entry)
            maj = entry["major"]
            cur_mise = published_mise_by_major.get(maj, "—")
            cur_apt = apt_node_ver if maj == apt_default_major else "n/a"
            rows.append(
                f"| Node {maj}.x | `v{entry['version']}` | `{cur_mise}` | `{cur_apt}` | "
                f"{'mise + APT' if entry['build_apt'] else 'mise'} | **FORCE BUILD** |"
            )
    else:
        for maj in majors:
            item = upstream_latest_by_major.get(maj)
            if not item:
                rows.append(f"| Node {maj}.x | _(not found)_ | `{published_mise_by_major.get(maj, '—')}` | — | — | skip |")
                continue
            up_ver = str(item["version"]).lstrip("v")
            cur_mise = published_mise_by_major.get(maj, "—")
            is_apt_maj = (maj == apt_default_major)
            cur_apt = apt_node_ver if is_apt_maj else "n/a"
            mise_missing = up_ver not in published_mise_versions
            apt_outdated = is_apt_maj and (apt_node_upstream != up_ver)

            if mise_missing or apt_outdated:
                reasons = []
                if mise_missing:
                    reasons.append("mise missing")
                if apt_outdated:
                    reasons.append("APT outdated")
                reason_str = ", ".join(reasons)
                entry = make_matrix_entry(item, reason_str)
                planned.append(entry)
                status = f"would build ({reason_str})" if args.mode == "check-only" else f"**BUILD** ({reason_str})"
            else:
                status = "up-to-date"

            rows.append(
                f"| Node {maj}.x | `v{up_ver}` | `{cur_mise}` | `{cur_apt}` | "
                f"{'mise + APT' if is_apt_maj else 'mise'} | {status} |"
            )

    # Check Python (informational tracking)
    py_note = ""
    if not args.skip_python:
        py_upstream = fetch_upstream_python_latest()
        if py_upstream:
            top_minors = sorted(py_upstream.keys(), key=parse_semver, reverse=True)[:3]
            py_latest_str = ", ".join(f"`{py_upstream[m]}`" for m in top_minors)
            py_note = f"- **Python (APT `python3`)**: published `{apt_python_ver or '—'}` | upstream latest minors: {py_latest_str}"

    actual_matrix = [] if args.mode == "check-only" else planned
    has_work = len(actual_matrix) > 0

    summary_lines = [
        "### Upstream Sync Check (`blance714/darwin-apt`)",
        "",
        f"- **Mode**: `{args.mode}` | **APT default Node major**: `{apt_default_major}`",
        f"- **mise index source**: {mise_src} ({len(published_mise_versions)} version(s) published)",
        f"- **APT Packages source**: {pkgs_src} ({len(apt_versions)} package(s) indexed)",
    ]
    if py_note:
        summary_lines.append(py_note)
    summary_lines.extend(
        [
            "",
            "| Track | Upstream Latest | R2 `mise` Published | R2 APT Published | Target | Status |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
            *rows,
            "",
            f"- **Pending upstream updates**: `{len(planned)}` | **Scheduled builds this run**: `{len(actual_matrix)}` (`has_work={str(has_work).lower()}`)",
        ]
    )
    summary_md = "\n".join(summary_lines) + "\n"

    print(summary_md)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write(summary_md)

    write_github_output(
        os.environ.get("GITHUB_OUTPUT"),
        {
            "has_work": "true" if has_work else "false",
            "node_matrix": json.dumps(actual_matrix, separators=(",", ":")),
            "pending_count": str(len(planned)),
        },
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
