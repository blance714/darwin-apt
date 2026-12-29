#!/usr/bin/env python3
"""
Merge newly built Node.js metadata files (node-meta.json) into an existing
mise/node/index.json, deduplicating by version and sorting newest first.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Dict, List, Tuple


def semver_key(ver: str) -> Tuple[int, ...]:
    cleaned = ver.lstrip("v").split("-", 1)[0]
    out = []
    for part in cleaned.split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    return tuple(out)


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge new Node.js entries into mise/node/index.json")
    parser.add_argument("--base", type=pathlib.Path, help="Existing mise/node/index.json (optional)")
    parser.add_argument("--out", required=True, type=pathlib.Path, help="Output mise/node/index.json path")
    parser.add_argument("meta_files", nargs="+", type=pathlib.Path, help="One or more node-meta.json files")
    args = parser.parse_args()

    by_ver: Dict[str, Dict[str, Any]] = {}
    if args.base and args.base.is_file():
        existing = json.loads(args.base.read_text(encoding="utf-8"))
        for item in existing:
            if isinstance(item, dict) and item.get("version"):
                by_ver[str(item["version"])] = item

    added = 0
    for mf in args.meta_files:
        data = json.loads(mf.read_text(encoding="utf-8"))
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            ver = str(entry["version"])
            by_ver[ver] = entry
            added += 1

    ordered: List[Dict[str, Any]] = sorted(
        by_ver.values(),
        key=lambda e: semver_key(str(e.get("version", "0.0.0"))),
        reverse=True,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8")
    print(f"[mise-index] Merged {added} entry(s) -> {len(ordered)} total version(s) in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
