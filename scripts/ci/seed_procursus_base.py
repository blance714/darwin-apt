#!/usr/bin/env python3
"""
Fast Procursus build_base seeder for GitHub Actions macOS runners.

Instead of compiling 10+ foundational libraries from source on every CI run,
this script:
  1. Fetches dists/stable/main/binary-appletvos-arm64/Packages from Cloudflare R2
     (falling back to https://apt.blance714.site).
  2. Downloads ONLY the prebuilt shared runtime + -dev .deb packages needed by
     Node.js (verifying SHA256 against the Packages index).
  3. Extracts them into Procursus/build_base/<MEMO_TARGET>/<MEMO_CFVER>/.
  4. Rewrites pkg-config (.pc) prefix= lines to point inside BUILD_BASE so
     cross-compilation finds headers and .dylibs cleanly.
  5. Touches build_work/<MEMO_TARGET>/<MEMO_CFVER>/<subproject>/.build_complete
     so `gmake` skips rebuilding those already-seeded dependencies!
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple


DEFAULT_REPO_URL = "https://apt.blance714.site"
DEFAULT_NODE_PACKAGES = [
    "libiosexec1",
    "libiosexec-dev",
    "libssl4",
    "libssl-dev",
    "libuv1",
    "libuv1-dev",
    "libicu79",
    "libicu-dev",
    "libsqlite3-1",
    "libsqlite3-dev",
    "libzstd1",
    "libzstd-dev",
    "libbrotli1",
    "libbrotli-dev",
    "libnghttp2-14",
    "libnghttp2-dev",
    "libc-ares2",
    "libc-ares-dev",
    "ca-certificates",
]
DEFAULT_STAMP_SUBPROJECTS = [
    "libiosexec",
    "openssl",
    "libuv1",
    "icu4c",
    "sqlite3",
    "zstd",
    "brotli",
    "nghttp2",
    "libc-ares",
    "cacerts",
]


def normalize_r2_endpoint(raw: str) -> str:
    raw = raw.strip()
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urllib.parse.urlsplit(raw)
    return f"{parsed.scheme}://{parsed.netloc}"


def make_r2_client() -> Optional[Tuple[str, Dict[str, str], str, str]]:
    ep_raw = os.environ.get("R2_ENDPOINT", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    ak = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    sk = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    aws_bin = shutil.which("aws")
    if not (ep_raw and bucket and ak and sk and aws_bin):
        return None
    endpoint = normalize_r2_endpoint(ep_raw)
    env = os.environ.copy()
    env["AWS_ACCESS_KEY_ID"] = ak
    env["AWS_SECRET_ACCESS_KEY"] = sk
    env["AWS_DEFAULT_REGION"] = "auto"
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    env["AWS_REQUEST_CHECKSUM_CALCULATION"] = "when_required"
    env["AWS_RESPONSE_CHECKSUM_VALIDATION"] = "when_required"
    tmp_cfg = tempfile.NamedTemporaryFile("w", prefix="r2-seed-cfg-", suffix=".ini", delete=False)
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


def download_file(
    r2_client: Optional[Tuple[str, Dict[str, str], str, str]],
    repo_url: str,
    rel_path: str,
    dst: pathlib.Path,
) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if r2_client is not None:
        aws_bin, env, endpoint, bucket = r2_client
        proc = subprocess.run(
            [
                aws_bin,
                "--endpoint-url",
                endpoint,
                "s3",
                "cp",
                f"s3://{bucket}/{rel_path}",
                str(dst),
                "--no-progress",
            ],
            env=env,
            text=True,
            capture_output=True,
        )
        if proc.returncode == 0 and dst.is_file():
            return
        print(f"[warn] R2 download failed for {rel_path}, falling back to HTTPS", file=sys.stderr)

    url = f"{repo_url.rstrip('/')}/{rel_path.lstrip('/')}"
    req = urllib.request.Request(url, headers={"User-Agent": "blance714-darwin-apt-seeder/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        dst.write_bytes(resp.read())


def parse_packages(text: str) -> Dict[str, Dict[str, str]]:
    by_pkg: Dict[str, Dict[str, str]] = {}
    cur: Dict[str, str] = {}
    for line in text.splitlines() + [""]:
        if not line.strip():
            if cur.get("Package"):
                by_pkg[cur["Package"]] = cur
            cur = {}
            continue
        if line[0] not in (" ", "\t") and ":" in line:
            k, v = line.split(":", 1)
            cur[k.strip()] = v.strip()
    return by_pkg


def rewrite_pkgconfig_prefixes(build_base: pathlib.Path, memo_prefix: str = "/var/jb") -> int:
    pc_dir = build_base / memo_prefix.lstrip("/") / "usr" / "lib" / "pkgconfig"
    if not pc_dir.is_dir():
        return 0
    new_prefix = str(build_base / memo_prefix.lstrip("/") / "usr")
    rewritten = 0
    for pc in sorted(pc_dir.glob("*.pc")):
        orig = pc.read_text(encoding="utf-8", errors="replace")
        updated = re.sub(
            r"^(prefix|exec_prefix)\s*=\s*/var/jb/usr\s*$",
            rf"\1={new_prefix}",
            orig,
            flags=re.MULTILINE,
        )
        if updated != orig:
            pc.write_text(updated, encoding="utf-8")
            rewritten += 1
    return rewritten


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed Procursus build_base from prebuilt R2 .deb packages")
    parser.add_argument("--procursus-dir", required=True, type=pathlib.Path)
    parser.add_argument("--target", default="appletvos-arm64-rootless")
    parser.add_argument("--cfver", default="5000")
    parser.add_argument("--repo-url", default=DEFAULT_REPO_URL)
    parser.add_argument(
        "--packages",
        default=",".join(DEFAULT_NODE_PACKAGES),
        help="Comma-separated list of APT package names to extract into build_base",
    )
    parser.add_argument(
        "--stamps",
        default=",".join(DEFAULT_STAMP_SUBPROJECTS),
        help="Comma-separated Procursus build_work subprojects to mark .build_complete",
    )
    args = parser.parse_args()

    procursus = args.procursus_dir.resolve()
    build_base = procursus / "build_base" / args.target / args.cfver
    build_work = procursus / "build_work" / args.target / args.cfver
    build_base.mkdir(parents=True, exist_ok=True)
    build_work.mkdir(parents=True, exist_ok=True)

    dpkg_deb = shutil.which("dpkg-deb")
    if not dpkg_deb:
        for cand in ("/opt/homebrew/bin/dpkg-deb", "/usr/local/bin/dpkg-deb", "/usr/bin/dpkg-deb"):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                dpkg_deb = cand
                break
    if not dpkg_deb:
        raise FileNotFoundError("dpkg-deb not found on PATH")

    r2_client = make_r2_client()
    wanted_pkgs = [p.strip() for p in args.packages.split(",") if p.strip()]
    stamps = [s.strip() for s in args.stamps.split(",") if s.strip()]

    with tempfile.TemporaryDirectory(prefix="procursus-seed-") as tmp:
        tmp_dir = pathlib.Path(tmp)
        pkg_index_path = tmp_dir / "Packages"
        print("[seed] Fetching Packages index ...")
        download_file(
            r2_client,
            args.repo_url,
            "dists/stable/main/binary-appletvos-arm64/Packages",
            pkg_index_path,
        )
        index = parse_packages(pkg_index_path.read_text(encoding="utf-8", errors="replace"))

        missing = [p for p in wanted_pkgs if p not in index]
        if missing:
            raise RuntimeError(f"Requested seed package(s) not found in Packages index: {', '.join(missing)}")

        for pkg in wanted_pkgs:
            stanza = index[pkg]
            rel_file = stanza["Filename"]
            expected_sha = stanza.get("SHA256", "")
            local_deb = tmp_dir / os.path.basename(rel_file)
            download_file(r2_client, args.repo_url, rel_file, local_deb)
            if expected_sha:
                actual_sha = hashlib.sha256(local_deb.read_bytes()).hexdigest()
                if actual_sha != expected_sha:
                    raise RuntimeError(
                        f"SHA256 mismatch for {pkg} ({rel_file}): expected {expected_sha}, got {actual_sha}"
                    )
            subprocess.run([dpkg_deb, "-x", str(local_deb), str(build_base)], check=True)
            print(f"[seed] Extracted {pkg} ({stanza.get('Version', '?')}) -> build_base")

    rewritten = rewrite_pkgconfig_prefixes(build_base)
    print(f"[seed] Rewrote prefix= in {rewritten} pkg-config (.pc) file(s)")

    # Fallback: older libicu-dev .debs omitted usr/include/unicode; copy identical
    # headers from Homebrew icu4c if missing so Node.js/V8 find <unicode/ucnv.h>.
    unicode_dst = build_base / "var" / "jb" / "usr" / "include" / "unicode"
    if not (unicode_dst / "ucnv.h").is_file():
        icu_candidates: List[pathlib.Path] = []
        brew_bin = shutil.which("brew")
        if brew_bin:
            proc = subprocess.run(
                [brew_bin, "--prefix", "icu4c"],
                text=True,
                capture_output=True,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                icu_candidates.append(pathlib.Path(proc.stdout.strip()))
        icu_candidates.extend(sorted(pathlib.Path("/opt/homebrew/opt").glob("icu4c*"), reverse=True))
        copied_icu = False
        for cand in icu_candidates:
            src_unicode = cand / "include" / "unicode"
            if (src_unicode / "ucnv.h").is_file():
                unicode_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_unicode, unicode_dst, dirs_exist_ok=True)
                print(f"[seed] Populated missing ICU headers from {src_unicode} -> {unicode_dst}")
                copied_icu = True
                break
        if not copied_icu:
            raise RuntimeError("ICU headers (unicode/ucnv.h) missing from libicu-dev and Homebrew icu4c")

    # Fallback: older libbrotli-dev .deb omitted brotli/shared_dictionary.h (included by encode.h).
    brotli_sd = build_base / "var" / "jb" / "usr" / "include" / "brotli" / "shared_dictionary.h"
    if not brotli_sd.is_file():
        brotli_ver = index.get("libbrotli-dev", {}).get("Version", "1.2.1").split("-", 1)[0]
        url = f"https://raw.githubusercontent.com/google/brotli/v{brotli_ver}/c/include/brotli/shared_dictionary.h"
        brotli_sd.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "blance714-darwin-apt-seeder/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            brotli_sd.write_bytes(resp.read())
        print(f"[seed] Populated missing brotli/shared_dictionary.h (v{brotli_ver}) -> {brotli_sd}")

    for sub in stamps:
        stamp_dir = build_work / sub
        stamp_dir.mkdir(parents=True, exist_ok=True)
        (stamp_dir / ".build_complete").touch()
    print(f"[seed] Touched .build_complete for {len(stamps)} subprojects: {', '.join(stamps)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
