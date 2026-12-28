# blance714 Rootless APT Repository

Unified, static, GPG-signed APT repository for **rootless Apple platforms (tvOS & iOS, `/var/jb`)**, deployed on **Cloudflare Pages** at **`https://apt.blance714.site`**.

- **Live Repo URL**: `https://apt.blance714.site/`
- **Supported Architectures**: Dynamically indexed (`appletvos-arm64`, `all`, and automatically `iphoneos-arm64` / `iphoneos-arm64e` / `appletvos-arm64e` as packages are added)
- **Rootless Prefix**: `/var/jb`
- **Layouts Supported**:
  - Primary Standard Suite: `dists/stable/main/binary-<arch>` (`Suites: stable`)
  - tvOS Suite Alias: `dists/tvos/main/binary-<arch>` (`Suites: tvos`)
  - Flat Root Repository: `./Packages{,.gz,.xz,.zst}`, `./Release`, `./InRelease`, `./Release.gpg` (Sileo / Zebra compatible via `https://apt.blance714.site`)
- **GPG Signing Key (Ed25519)**: `00F979ACC7D8836AE8F95AF6FE2C306C0A40D9B8`

## Quick Setup (Rootless `/var/jb`)

```sh
curl -fsSL https://apt.blance714.site/setup.sh | sudo sh
```

Or manually install `blance-archive-keyring.gpg` to `/var/jb/usr/share/keyrings/blance-archive-keyring.gpg` and write `/var/jb/etc/apt/sources.list.d/blance.sources`:

```deb822
Types: deb
URIs: https://apt.blance714.site/
Suites: stable
Components: main
Signed-By: /var/jb/usr/share/keyrings/blance-archive-keyring.gpg
```

On iOS in **Sileo / Zebra**, add the URL directly: `https://apt.blance714.site`

Optionally install the APT-managed keyring package:

```sh
apt-get update && apt-get install -y blance-archive-keyring
```

## Maintainer Workflow

To ingest all newly built `.deb`s across `Procursus/build_dist/*-rootless/*`, regenerate all suite + flat indices, verify hashes & GPG signatures, and rebuild `index.html` + `setup.sh`:

```bash
./scripts/update-repo.sh
```

Or pass one or more explicit source directories:

```bash
./scripts/update-repo.sh /path/to/appletvos-arm64-rootless/5000 /path/to/iphoneos-arm64-rootless/1900
```

Then commit and push to `main` (Cloudflare Pages auto-deploys on push):

```bash
git add -A && git commit -m "Update APT packages" && git push
```

## Cloudflare Pages Deployment Settings

- **Git Repository**: `blance714/darwin-apt`
- **Production branch**: `main`
- **Framework preset**: `None`
- **Build command**: *(leave empty)*
- **Build output directory**: `/` (or `.`)
- **Custom domain**: `apt.blance714.site`
