#!/usr/bin/env python3
"""
Publish newly built artifacts from GitHub Actions `build-node` into Cloudflare R2:
  1. Prepares an ephemeral staging repo directory containing public keyrings.
  2. Downloads existing `dists/stable/main/binary-appletvos-arm64/Packages` and
     `mise/node/index.json` from R2 (falling back to HTTPS).
  3. Imports new `mise/node/v*/` tarballs + `SHASUMS256.txt`, merges `node-meta.json`
     into `mise/node/index.json` (newest first).
  4. If any new `.deb` files were built, places them in `pool/main/<first>/<pkg>/`,
     runs `scripts/generate-metadata.py --base-packages ... --sign` using an
     ephemeral GNUPGHOME populated from `GPG_PRIVATE_KEY` (never printed/persisted).
  5. Runs `scripts/sync-r2.py` (Phase 1 immutable binaries + darwin alias first,
     Phase 2 mutable signed indices + mise/node/index.json second).
"""

from __future__ import annotations

import argparse
import atexit
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple


DEFAULT_REPO_URL = "https://apt.blance714.site"
DEFAULT_GPG_FPR = "00F979ACC7D8836AE8F95AF6FE2C306C0A40D9B8"


def normalize_r2_endpoint(raw: str) -> str:
    raw = raw.strip()
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("Invalid R2_ENDPOINT")
    return f"{parsed.scheme}://{parsed.netloc}"


def make_r2_env() -> Tuple[str, Dict[str, str], str, str]:
    ep_raw = os.environ["R2_ENDPOINT"].strip()
    bucket = os.environ["R2_BUCKET"].strip()
    ak = os.environ["R2_ACCESS_KEY_ID"].strip()
    sk = os.environ["R2_SECRET_ACCESS_KEY"].strip()
    aws_bin = shutil.which("aws") or "/Users/iris/.local/bin/aws"
    endpoint = normalize_r2_endpoint(ep_raw)

    env = os.environ.copy()
    env["AWS_ACCESS_KEY_ID"] = ak
    env["AWS_SECRET_ACCESS_KEY"] = sk
    env["AWS_DEFAULT_REGION"] = "auto"
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    env["AWS_REQUEST_CHECKSUM_CALCULATION"] = "when_required"
    env["AWS_RESPONSE_CHECKSUM_VALIDATION"] = "when_required"

    tmp_cfg = tempfile.NamedTemporaryFile("w", prefix="r2-pub-cfg-", suffix=".ini", delete=False)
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


def fetch_from_r2(
    aws_bin: str,
    env: Dict[str, str],
    endpoint: str,
    bucket: str,
    repo_url: str,
    rel_path: str,
    dst: pathlib.Path,
) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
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
        print(f"[publish] Fetched s3://{bucket}/{rel_path}")
        return True
    # Fallback to HTTPS
    url = f"{repo_url.rstrip('/')}/{rel_path.lstrip('/')}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "blance714-darwin-apt-publish/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            dst.write_bytes(resp.read())
        print(f"[publish] Fetched fallback {url}")
        return True
    except Exception as exc:
        print(f"[publish] Not found in R2 or HTTPS ({rel_path}): {exc}", file=sys.stderr)
        return False


def place_deb_into_pool(deb_path: pathlib.Path, pool_main: pathlib.Path) -> pathlib.Path:
    dpkg_deb = shutil.which("dpkg-deb") or "/usr/bin/dpkg-deb"
    pkg = subprocess.check_output(
        [dpkg_deb, "-f", str(deb_path), "Package"],
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip().lower()
    if not pkg:
        raise RuntimeError(f"Could not determine Package field for {deb_path}")
    dst_dir = pool_main / pkg[0] / pkg
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / deb_path.name
    shutil.copy2(deb_path, dst)
    print(f"[publish] Staged .deb -> {dst.relative_to(pool_main.parent.parent)}")
    return dst


def import_ephemeral_gpg_key(gnupg_home: pathlib.Path) -> str:
    key_armored = os.environ.get("GPG_PRIVATE_KEY", "")
    if not key_armored.strip():
        raise RuntimeError("GPG_PRIVATE_KEY environment variable is empty")
    gnupg_home.mkdir(parents=True, exist_ok=True)
    os.chmod(gnupg_home, 0o700)
    env = os.environ.copy()
    env["GNUPGHOME"] = str(gnupg_home)
    subprocess.run(
        ["gpg", "--batch", "--yes", "--import"],
        input=key_armored.encode("utf-8"),
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    out = subprocess.check_output(
        ["gpg", "--list-secret-keys", "--with-colons"],
        env=env,
        text=True,
    )
    for line in out.splitlines():
        fields = line.split(":")
        if fields[0] == "fpr" and len(fields) >= 10 and fields[9]:
            return fields[9]
    return DEFAULT_GPG_FPR


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge build artifacts and publish to Cloudflare R2")
    parser.add_argument("--repo-root", required=True, type=pathlib.Path, help="Checkout containing scripts/ & keyrings")
    parser.add_argument("--artifacts-dir", required=True, type=pathlib.Path, help="Downloaded build-node artifacts dir")
    parser.add_argument("--repo-url", default=DEFAULT_REPO_URL)
    args = parser.parse_args()

    repo_root = args.repo_root.resolve()
    artifacts_dir = args.artifacts_dir.resolve()
    scripts_dir = repo_root / "scripts"

    aws_bin, r2_env, endpoint, bucket = make_r2_env()

    with tempfile.TemporaryDirectory(prefix="r2-publish-stage-") as tmp_str:
        tmp = pathlib.Path(tmp_str)
        stage = tmp / "stage"
        stage.mkdir()

        # Copy public keyrings into stage root (for gpgv verification & upload if needed)
        for keyring in (
            "blance-archive-keyring.gpg",
            "blance-archive-keyring.asc",
            "blance-tvos-archive-keyring.gpg",
            "blance-tvos-archive-keyring.asc",
        ):
            src = repo_root / keyring
            if src.is_file():
                shutil.copy2(src, stage / keyring)

        # 1. Collect built mise/node/v* payloads & node-meta.json files
        meta_files = sorted(artifacts_dir.rglob("node-meta.json"))
        mise_ver_dirs = sorted(
            p for p in artifacts_dir.rglob("v*")
            if p.is_dir() and p.parent.name == "node" and p.parent.parent.name == "mise"
        )
        for vdir in mise_ver_dirs:
            dst_vdir = stage / "mise" / "node" / vdir.name
            shutil.copytree(vdir, dst_vdir, dirs_exist_ok=True)
            print(f"[publish] Staged mise/node/{vdir.name}")

        if meta_files:
            base_index = tmp / "base-mise-node-index.json"
            has_base_index = fetch_from_r2(
                aws_bin, r2_env, endpoint, bucket, args.repo_url, "mise/node/index.json", base_index
            )
            merge_cmd = [
                sys.executable,
                str(scripts_dir / "ci" / "merge_mise_node_index.py"),
                "--out",
                str(stage / "mise" / "node" / "index.json"),
            ]
            if has_base_index:
                merge_cmd += ["--base", str(base_index)]
            merge_cmd += [str(mf) for mf in meta_files]
            subprocess.run(merge_cmd, check=True)

        # 2. Collect built .deb packages (if any) and rebuild APT metadata incrementally
        deb_files = sorted(artifacts_dir.rglob("*.deb"))
        if deb_files:
            pool_main = stage / "pool" / "main"
            pool_main.mkdir(parents=True, exist_ok=True)
            for deb in deb_files:
                place_deb_into_pool(deb, pool_main)

            base_pkgs = tmp / "base-Packages"
            if not fetch_from_r2(
                aws_bin,
                r2_env,
                endpoint,
                bucket,
                args.repo_url,
                "dists/stable/main/binary-appletvos-arm64/Packages",
                base_pkgs,
            ):
                raise RuntimeError("Failed to fetch existing Packages index from R2 for incremental merge")

            gnupg_home = tmp / "gnupg"
            gpg_fpr = import_ephemeral_gpg_key(gnupg_home)
            print(f"[publish] Imported ephemeral GPG signing key ({gpg_fpr[-16:]})")

            meta_env = os.environ.copy()
            meta_env["GNUPGHOME"] = str(gnupg_home)
            subprocess.run(
                [
                    sys.executable,
                    str(scripts_dir / "generate-metadata.py"),
                    "--repo-root",
                    str(stage),
                    "--repo-url",
                    args.repo_url,
                    "--gpg-fingerprint",
                    gpg_fpr,
                    "--suites",
                    "stable,tvos",
                    "--archs",
                    "appletvos-arm64,all",
                    "--base-packages",
                    str(base_pkgs),
                    "--sign",
                ],
                env=meta_env,
                check=True,
            )
            # Clean up ephemeral key material immediately after signing
            shutil.rmtree(gnupg_home, ignore_errors=True)
        else:
            print("[publish] No new .deb packages in artifacts; skipping APT index regeneration (mise-only update).")
            # Remove keyrings from stage so we don't needlessly re-upload untouched keyrings on mise-only runs
            for keyring in stage.glob("blance-*.gpg"):
                keyring.unlink()
            for keyring in stage.glob("blance-*.asc"):
                keyring.unlink()

        # 3. Upload staged payloads + indices atomically to Cloudflare R2
        subprocess.run(
            [
                sys.executable,
                str(scripts_dir / "sync-r2.py"),
                "--repo-root",
                str(stage),
            ],
            env=os.environ.copy(),
            check=True,
        )

    print("[publish] Successfully published updates to Cloudflare R2!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
