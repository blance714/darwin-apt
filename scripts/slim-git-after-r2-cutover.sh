#!/usr/bin/env bash
# Post-cutover Git repository slimming helper for blance714/darwin-apt.
#
# DO NOT RUN THIS SCRIPT until you have flipped `apt.blance714.site` from
# Cloudflare Pages to the Cloudflare R2 bucket `darwin-apt` and verified
# live downloads from R2!
#
# What this script does once you pass `--yes`:
#   1. Copies local pool/, dists/, mise/, and root APT index files to a safe backup:
#        /Users/iris/.t3/scratch/2026-12-28-8ec40009/tvos-apt-r2-backup/
#   2. Appends R2-hosted payload paths to .gitignore (idempotent).
#   3. Runs `git rm -r --cached` on pool/, dists/, mise/, Packages*, Release*, InRelease, _redirects
#      so Git only tracks lightweight scripts/, .github/, keyrings, README.md, and extra-debs/.
#   4. Leaves your staged changes ready for you to inspect and commit/push.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKUP_DIR="${BACKUP_DIR:-/Users/iris/.t3/scratch/2026-12-28-8ec40009/tvos-apt-r2-backup}"

if [ "${1:-}" != "--yes" ]; then
  cat <<EOF
[slim-git] Dry guard: refusing to remove binary payloads from Git without --yes.

Before running this script:
  1. In Cloudflare Dashboard, disconnect apt.blance714.site from Cloudflare Pages
     and attach apt.blance714.site as a Custom Domain on R2 bucket 'darwin-apt'.
  2. Verify live R2 serving:
       curl -fsSI https://apt.blance714.site/index.html
       curl -fsSI https://apt.blance714.site/dists/stable/InRelease
       curl -fsSI https://apt.blance714.site/mise/node/index.json

Then run:
  ./scripts/slim-git-after-r2-cutover.sh --yes
EOF
  exit 0
fi

cd "$REPO_ROOT"

TARGETS=(
  pool
  dists
  mise
  Packages
  Packages.gz
  Packages.xz
  Packages.zst
  Release
  Release.gpg
  InRelease
  _redirects
)

echo "[slim-git] Backing up local R2 payloads to ${BACKUP_DIR} ..."
mkdir -p "$BACKUP_DIR"
for item in "${TARGETS[@]}"; do
  if [ -e "$REPO_ROOT/$item" ]; then
    cp -a "$REPO_ROOT/$item" "$BACKUP_DIR/"
  fi
done

MARKER="# Cloudflare R2 hosted binary payloads & generated indices (not tracked in Git)"
if ! grep -Fq "$MARKER" "$REPO_ROOT/.gitignore"; then
  cat >> "$REPO_ROOT/.gitignore" <<'EOF'

# Cloudflare R2 hosted binary payloads & generated indices (not tracked in Git)
/pool/
/dists/
/mise/
/Packages
/Packages.gz
/Packages.xz
/Packages.zst
/Release
/Release.gpg
/InRelease
/_redirects
EOF
  echo "[slim-git] Updated .gitignore with R2 payload exclusions."
else
  echo "[slim-git] .gitignore already contains R2 payload exclusions."
fi

echo "[slim-git] Removing tracked binary payloads from Git index (keeping local backup) ..."
for item in "${TARGETS[@]}"; do
  if git ls-files --error-unmatch "$item" >/dev/null 2>&1; then
    git rm -r --cached "$item"
  fi
done

git add .gitignore

echo ""
echo "[slim-git] Done! Review staged changes with:"
echo "  git status -sb"
echo ""
echo "Then commit and push:"
echo "  git commit -m 'Slim Git tree after Cloudflare R2 cutover (payloads hosted on R2)'"
echo "  git push origin main"
