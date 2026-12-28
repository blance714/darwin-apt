# blance714 tvOS Rootless APT Repository

Static, GPG-signed APT repository for **rootless tvOS (`appletvos-arm64`, `/var/jb`)**, hosted on GitHub Pages and ready for a custom Cloudflare domain.

- **Live Repo URL**: `https://blance714.github.io/tvos-apt/`
- **Architectures**: `appletvos-arm64`, `all`
- **Rootless Prefix**: `/var/jb`
- **Layouts Supported**:
  - Standard Debian/APT Suite: `dists/tvos/main/binary-appletvos-arm64` + `dists/tvos/main/binary-all`
  - Flat Repository (single URL `./`): `./Packages{,.gz,.xz,.zst}`, `./Release`, `./InRelease`, `./Release.gpg`
- **GPG Signing Key (Ed25519)**: `00F979ACC7D8836AE8F95AF6FE2C306C0A40D9B8`

## Quick Setup on tvOS (Rootless `/var/jb`)

```sh
curl -fsSL https://blance714.github.io/tvos-apt/setup.sh | sudo sh
```

Or manually install the keyring and add `/var/jb/etc/apt/sources.list.d/blance-tvos.sources`:

```deb822
Types: deb
URIs: https://blance714.github.io/tvos-apt/
Suites: tvos
Components: main
Signed-By: /var/jb/usr/share/keyrings/blance-tvos-archive-keyring.gpg
```

Then optionally install the APT-managed keyring package:

```sh
apt-get update && apt-get install -y blance-tvos-keyring
```

## Maintainer Workflow

To ingest newly built `.deb` files, regenerate indices (`Packages{,.gz,.xz,.zst}`, `Release`, `InRelease`, `Release.gpg`), verify hashes & GPG signatures, and rebuild `index.html` + `setup.sh`:

```bash
./scripts/update-repo.sh /Users/iris/.t3/scratch/2026-12-28-8ec40009/Procursus/build_dist/appletvos-arm64-rootless/5000
```

Then commit and push to `main`:

```bash
git add -A && git commit -m "Update APT packages" && git push
```

### Binding a Custom Domain (Cloudflare)

1. Add a `CNAME` file at the repo root containing your custom hostname (e.g., `apt.example.com`) and point Cloudflare DNS CNAME to `blance714.github.io`.
2. Re-run `REPO_URL="https://apt.example.com" ./scripts/update-repo.sh` to update the default URL inside `setup.sh` (the web UI in `index.html` also auto-detects `window.location.origin` automatically).
