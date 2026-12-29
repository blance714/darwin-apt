#!/usr/bin/env python3
"""
Two-phase atomic uploader for blance714/darwin-apt -> Cloudflare R2.

Phase 1 (immutable versioned payloads FIRST):
  - pool/ (*.deb and any versioned archive payloads)
  - mise/*/v*/ (*.tar.xz, *.tar.gz, *.tgz)
  - R2 server-side alias copy: node-v<ver>-tvos-arm64.tar.xz -> node-v<ver>-darwin-arm64.tar.xz
    (so mise works directly on R2 without Cloudflare Pages _redirects)
  Cache-Control: public, max-age=31536000, immutable

Phase 2 (mutable signed indices & entrypoints SECOND, in strict dependency order):
  - Tier 2a: Packages / Packages.{gz,xz,zst}, dists/**/Packages*, component Release,
             mise/*/v*/SHASUMS256.txt, keyrings (*.gpg, *.asc)
  - Tier 2b: dists/*/Release, dists/*/Release.gpg, dists/*/InRelease,
             root Release, Release.gpg, InRelease, mise/*/index.json,
             setup.sh, index.html
  Cache-Control: public, max-age=60, must-revalidate

Required environment variables (never printed or logged):
  R2_ENDPOINT          e.g. https://<accountid>.r2.cloudflarestorage.com (any /bucket suffix stripped)
  R2_BUCKET            e.g. darwin-apt
  R2_ACCESS_KEY_ID
  R2_SECRET_ACCESS_KEY
"""

from __future__ import annotations

import argparse
import atexit
import concurrent.futures
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from typing import Dict, List, Optional, Tuple


IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
MUTABLE_CACHE = "public, max-age=60, must-revalidate"


def normalize_r2_endpoint(raw: str) -> str:
    """Normalize R2_ENDPOINT to scheme://netloc, stripping any trailing /bucket path."""
    raw = raw.strip()
    if not raw:
        raise ValueError("R2_ENDPOINT is empty")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("R2_ENDPOINT is not a valid URL")
    return f"{parsed.scheme}://{parsed.netloc}"


def find_aws_cli() -> str:
    for candidate in (
        os.environ.get("AWS_CLI"),
        shutil.which("aws"),
        "/Users/iris/.local/bin/aws",
        "/opt/homebrew/bin/aws",
        "/usr/local/bin/aws",
        "/usr/bin/aws",
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise FileNotFoundError("aws CLI not found on PATH or /Users/iris/.local/bin/aws")


def build_aws_env() -> Tuple[Dict[str, str], str, str]:
    endpoint_raw = os.environ.get("R2_ENDPOINT", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()

    missing = [
        name
        for name, val in (
            ("R2_ENDPOINT", endpoint_raw),
            ("R2_BUCKET", bucket),
            ("R2_ACCESS_KEY_ID", access_key),
            ("R2_SECRET_ACCESS_KEY", secret_key),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")

    endpoint = normalize_r2_endpoint(endpoint_raw)
    env = os.environ.copy()
    env["AWS_ACCESS_KEY_ID"] = access_key
    env["AWS_SECRET_ACCESS_KEY"] = secret_key
    env["AWS_DEFAULT_REGION"] = "auto"
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    # Prevent awscli >= 2.23 default CRC32 checksum headers from breaking R2 uploads
    env["AWS_REQUEST_CHECKSUM_CALCULATION"] = "when_required"
    env["AWS_RESPONSE_CHECKSUM_VALIDATION"] = "when_required"

    # Use classic botocore transfer client (avoids awscrt TLS errors with custom CA bundles/R2)
    tmp_cfg = tempfile.NamedTemporaryFile("w", prefix="r2-aws-cfg-", suffix=".ini", delete=False)
    tmp_cfg.write(
        "[default]\n"
        "region = auto\n"
        "s3 =\n"
        "    preferred_transfer_client = classic\n"
        "    max_concurrent_requests = 16\n"
        "    addressing_style = path\n"
    )
    tmp_cfg.close()
    atexit.register(lambda p=tmp_cfg.name: os.path.exists(p) and os.unlink(p))
    env["AWS_CONFIG_FILE"] = tmp_cfg.name
    env["AWS_SHARED_CREDENTIALS_FILE"] = os.devnull
    return env, endpoint, bucket


def content_type_for(rel_path: str) -> str:
    name = os.path.basename(rel_path)
    lower = name.lower()

    if lower == "index.html" or lower.endswith(".html"):
        return "text/html; charset=utf-8"
    if lower == "setup.sh" or lower.endswith(".sh"):
        return "text/x-shellscript; charset=utf-8"
    if lower.endswith(".json"):
        return "application/json; charset=utf-8"
    if lower in ("inrelease", "release", "packages", "shasums256.txt") or lower.endswith(".asc"):
        return "text/plain; charset=utf-8"
    if lower == "release.gpg":
        return "application/pgp-signature"
    if lower.endswith(".gpg"):
        return "application/octet-stream"
    if lower.endswith(".deb"):
        return "application/vnd.debian.binary-package"
    if lower.endswith(".xz"):
        return "application/x-xz"
    if lower.endswith(".gz") or lower.endswith(".tgz"):
        return "application/gzip"
    if lower.endswith(".zst"):
        return "application/zstd"
    return "application/octet-stream"


def run_aws(
    aws_bin: str,
    env: Dict[str, str],
    endpoint: str,
    args: List[str],
    dry_run: bool = False,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = [aws_bin, "--endpoint-url", endpoint] + args
    if dry_run:
        # Never log endpoint host if considered sensitive, only relative s3 path/action
        printable = ["aws", *args]
        print(f"[dry-run] {' '.join(printable)}")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    return subprocess.run(
        cmd,
        env=env,
        check=True,
        text=True,
        capture_output=capture,
    )


def upload_single_file(
    aws_bin: str,
    env: Dict[str, str],
    endpoint: str,
    bucket: str,
    repo_root: pathlib.Path,
    rel_path: str,
    cache_control: str,
    dry_run: bool,
) -> str:
    local_path = repo_root / rel_path
    ctype = content_type_for(rel_path)
    s3_uri = f"s3://{bucket}/{rel_path}"
    run_aws(
        aws_bin,
        env,
        endpoint,
        [
            "s3",
            "cp",
            str(local_path),
            s3_uri,
            "--cache-control",
            cache_control,
            "--content-type",
            ctype,
            "--no-progress",
        ],
        dry_run=dry_run,
        capture=True,
    )
    return f"{rel_path} ({ctype})"


def ensure_darwin_node_aliases(
    aws_bin: str,
    env: Dict[str, str],
    endpoint: str,
    bucket: str,
    repo_root: pathlib.Path,
    dry_run: bool,
) -> int:
    """
    For each mise/node/v<ver>/node-v<ver>-tvos-arm64.tar.xz, if no local
    node-v<ver>-darwin-arm64.tar.xz exists, ensure an R2 server-side alias copy
    exists at mise/node/v<ver>/node-v<ver>-darwin-arm64.tar.xz so mise clients
    work directly against R2 without Pages _redirects.
    """
    mise_node = repo_root / "mise" / "node"
    if not mise_node.is_dir():
        return 0

    copied = 0
    pattern = re.compile(r"^node-(v[^-]+)-tvos-arm64\.tar\.xz$")
    for tvos_tar in sorted(mise_node.glob("v*/node-v*-tvos-arm64.tar.xz")):
        m = pattern.match(tvos_tar.name)
        if not m:
            continue
        ver = m.group(1)
        darwin_name = f"node-{ver}-darwin-arm64.tar.xz"
        local_darwin = tvos_tar.with_name(darwin_name)
        if local_darwin.is_file():
            continue

        src_key = tvos_tar.relative_to(repo_root).as_posix()
        dst_key = local_darwin.relative_to(repo_root).as_posix()
        expected_size = tvos_tar.stat().st_size

        # Skip server-side copy if destination already exists with same size
        if not dry_run:
            probe = subprocess.run(
                [
                    aws_bin,
                    "--endpoint-url",
                    endpoint,
                    "s3api",
                    "head-object",
                    "--bucket",
                    bucket,
                    "--key",
                    dst_key,
                    "--query",
                    "ContentLength",
                    "--output",
                    "text",
                ],
                env=env,
                text=True,
                capture_output=True,
            )
            if probe.returncode == 0 and probe.stdout.strip() == str(expected_size):
                print(f"[phase1:alias] Unchanged in R2: {dst_key}")
                continue

        run_aws(
            aws_bin,
            env,
            endpoint,
            [
                "s3api",
                "copy-object",
                "--bucket",
                bucket,
                "--copy-source",
                f"{bucket}/{src_key}",
                "--key",
                dst_key,
                "--metadata-directive",
                "REPLACE",
                "--cache-control",
                IMMUTABLE_CACHE,
                "--content-type",
                "application/x-xz",
            ],
            dry_run=dry_run,
            capture=True,
        )
        print(f"[phase1:alias] Server-side copied {src_key} -> {dst_key}")
        copied += 1
    return copied


def phase1_upload_immutable(
    aws_bin: str,
    env: Dict[str, str],
    endpoint: str,
    bucket: str,
    repo_root: pathlib.Path,
    dry_run: bool,
    skip_darwin_alias: bool,
) -> None:
    print("[phase1] Uploading immutable versioned payloads (Cache-Control: 1y immutable) ...")

    pool_dir = repo_root / "pool"
    if pool_dir.is_dir():
        has_debs = any(pool_dir.rglob("*.deb"))
        if has_debs:
            print("[phase1] Syncing pool/ (*.deb) with --size-only ...")
            run_aws(
                aws_bin,
                env,
                endpoint,
                [
                    "s3",
                    "sync",
                    str(pool_dir),
                    f"s3://{bucket}/pool",
                    "--size-only",
                    "--exclude",
                    "*",
                    "--include",
                    "*.deb",
                    "--cache-control",
                    IMMUTABLE_CACHE,
                    "--content-type",
                    "application/vnd.debian.binary-package",
                    "--no-progress",
                ],
                dry_run=dry_run,
            )

    mise_dir = repo_root / "mise"
    if mise_dir.is_dir():
        for ext, ctype in (
            ("*.tar.xz", "application/x-xz"),
            ("*.tar.gz", "application/gzip"),
            ("*.tgz", "application/gzip"),
        ):
            if any(mise_dir.rglob(ext)):
                print(f"[phase1] Syncing mise/ ({ext}) with --size-only ...")
                run_aws(
                    aws_bin,
                    env,
                    endpoint,
                    [
                        "s3",
                        "sync",
                        str(mise_dir),
                        f"s3://{bucket}/mise",
                        "--size-only",
                        "--exclude",
                        "*",
                        "--include",
                        ext,
                        "--cache-control",
                        IMMUTABLE_CACHE,
                        "--content-type",
                        ctype,
                        "--no-progress",
                    ],
                    dry_run=dry_run,
                )

        if not skip_darwin_alias:
            ensure_darwin_node_aliases(aws_bin, env, endpoint, bucket, repo_root, dry_run)


def collect_phase2_tiers(repo_root: pathlib.Path) -> Tuple[List[str], List[str]]:
    """
    Split Phase 2 mutable files into two ordered tiers:
      Tier A: Packages indices, component Release, SHASUMS256.txt, public keyrings
      Tier B: Top-level signed Release/InRelease/Release.gpg, mise/*/index.json, setup.sh, index.html
    """
    tier_a: List[str] = []
    tier_b: List[str] = []

    # 1. Keyrings (*.gpg, *.asc) at root (excluding Release.gpg)
    for pattern in ("*.gpg", "*.asc"):
        for fp in sorted(repo_root.glob(pattern)):
            if fp.is_file() and fp.name != "Release.gpg":
                tier_a.append(fp.relative_to(repo_root).as_posix())

    # 2. Root flat Packages*
    for name in ("Packages", "Packages.gz", "Packages.xz", "Packages.zst"):
        fp = repo_root / name
        if fp.is_file():
            tier_a.append(name)

    # 3. dists/ files
    dists_dir = repo_root / "dists"
    if dists_dir.is_dir():
        for fp in sorted(dists_dir.rglob("*")):
            if not fp.is_file() or fp.name.startswith("."):
                continue
            rel = fp.relative_to(repo_root).as_posix()
            parts = fp.relative_to(dists_dir).parts
            # dists/<suite>/(Release|Release.gpg|InRelease) go in Tier B (after Packages*!)
            if len(parts) == 2 and fp.name in ("Release", "Release.gpg", "InRelease"):
                tier_b.append(rel)
            else:
                tier_a.append(rel)

    # 4. mise/ mutable files: SHASUMS256.txt in Tier A, index.json in Tier B
    mise_dir = repo_root / "mise"
    if mise_dir.is_dir():
        for fp in sorted(mise_dir.rglob("SHASUMS256.txt")):
            if fp.is_file():
                tier_a.append(fp.relative_to(repo_root).as_posix())
        for fp in sorted(mise_dir.rglob("*.json")):
            if fp.is_file():
                tier_b.append(fp.relative_to(repo_root).as_posix())

    # 5. Root Release / Release.gpg / InRelease, setup.sh, index.html in Tier B
    for name in ("Release", "Release.gpg", "InRelease", "setup.sh", "index.html"):
        fp = repo_root / name
        if fp.is_file():
            tier_b.append(name)

    return tier_a, tier_b


def phase2_upload_mutable(
    aws_bin: str,
    env: Dict[str, str],
    endpoint: str,
    bucket: str,
    repo_root: pathlib.Path,
    dry_run: bool,
    workers: int,
) -> None:
    tier_a, tier_b = collect_phase2_tiers(repo_root)
    print(
        f"[phase2] Uploading mutable indices & entrypoints (Cache-Control: 60s must-revalidate): "
        f"tierA={len(tier_a)}, tierB={len(tier_b)}"
    )

    for label, files in (("tierA", tier_a), ("tierB", tier_b)):
        if not files:
            continue
        if dry_run or workers <= 1:
            for rel in files:
                desc = upload_single_file(
                    aws_bin, env, endpoint, bucket, repo_root, rel, MUTABLE_CACHE, dry_run
                )
                print(f"[phase2:{label}] {desc}")
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {
                    ex.submit(
                        upload_single_file,
                        aws_bin,
                        env,
                        endpoint,
                        bucket,
                        repo_root,
                        rel,
                        MUTABLE_CACHE,
                        dry_run,
                    ): rel
                    for rel in files
                }
                for fut in concurrent.futures.as_completed(futs):
                    desc = fut.result()
                    print(f"[phase2:{label}] {desc}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Two-phase atomic uploader for blance714/darwin-apt to Cloudflare R2"
    )
    parser.add_argument(
        "--repo-root",
        type=pathlib.Path,
        default=pathlib.Path(__file__).resolve().parent.parent,
        help="Path to darwin-apt repository root",
    )
    parser.add_argument("--only-phase1", action="store_true", help="Upload only Phase 1 immutable payloads")
    parser.add_argument("--only-phase2", action="store_true", help="Upload only Phase 2 mutable indices")
    parser.add_argument("--skip-darwin-alias", action="store_true", help="Skip darwin-arm64 server-side alias copy")
    parser.add_argument("--workers", type=int, default=8, help="Parallel workers for Phase 2 small files")
    parser.add_argument("--dry-run", action="store_true", help="Print planned uploads without calling R2")
    args = parser.parse_args()

    repo_root = args.repo_root.resolve()
    if not repo_root.is_dir():
        print(f"ERROR: Repo root does not exist: {repo_root}", file=sys.stderr)
        return 1

    aws_bin = find_aws_cli()
    env, endpoint, bucket = build_aws_env()

    if not args.only_phase2:
        phase1_upload_immutable(
            aws_bin, env, endpoint, bucket, repo_root, args.dry_run, args.skip_darwin_alias
        )
    if not args.only_phase1:
        phase2_upload_mutable(
            aws_bin, env, endpoint, bucket, repo_root, args.dry_run, max(1, args.workers)
        )

    print(f"[done] R2 sync completed for bucket '{bucket}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
