# automated_arr

Interactive, TRaSH-Guides-compliant `*arr` stack installer, NAS share discoverer, and auto-configurator for Ubuntu Server (tested on **Ubuntu Server 26.04.1 LTS**) and Ubuntu-based distributions such as **Pop!_OS 24.04 LTS**.

## Features

- **Guided TUI Wizard with Checkboxes ("Ticks")**: Choose upfront between **Standard Mode** (no VPN) or **Gluetun VPN Kill-Switch Mode**, then toggle which services to install or remove:
  - **Gluetun VPN** *(optional upfront mode)* — Firewall kill-switch container (`WireGuard` & `OpenVPN`) supporting **ProtonVPN, NordVPN, Surfshark, Mullvad, PIA, AirVPN**, plus **Custom WireGuard (`.conf` import) / Custom OpenVPN (`.ovpn`)**, with automatic VPN tunnel IP verification and optional NAT-PMP/PIA port forwarding for qBittorrent
  - **Radarr** (`:7878`) — Movies
  - **Sonarr** (`:8989`) — TV Shows
  - **Lidarr** (`:8686`) — Music
  - **Prowlarr** (`:9696`) — Central Indexer Manager (auto-synced to Radarr, Sonarr & Lidarr)
  - **SABnzbd** (`:8080`) — Usenet Downloader
  - **qBittorrent** (`:8081`) — Torrent Downloader (runs cleanly alongside SABnzbd with Auto TMM & TRaSH categories)
  - **Jellyfin** (`:8096`) — Media Server with automatic `/dev/dri` hardware transcoding passthrough
  - **Recyclarr** (daily cron) — Official TRaSH Guides Quality Profiles & Custom Formats sync for Radarr & Sonarr
  - **Bazarr** (`:6767`) — Automatic subtitle downloader (auto-linked to Radarr, Sonarr & unified login)
  - **Seerr** (`:5055`) — Netflix-style media request portal (official Jellyseerr successor) for Jellyfin, Radarr & Sonarr
  - **FlareSolverr** (`:8191`) — Cloudflare challenge proxy (auto-linked as a Prowlarr indexer proxy with tag `flaresolverr`; when Prowlarr is routed through Gluetun, FlareSolverr is too, so Cloudflare clearance cookies match Prowlarr's VPN IP and your home IP is never exposed)
  - **Homepage** (`:3000`) — Auto-wired dashboard with live `*arr`/downloader/Jellyfin widgets, Docker container status, and host/storage stats
- **Single Unified Login Chosen Upfront**:
  - Choose one admin username and password at the very start of the wizard — automatically applied across Radarr, Sonarr, Lidarr, Prowlarr, SABnzbd, qBittorrent, and Jellyfin so there's no per-app password setup needed later.
- **Homepage Dashboard Login (on by default)**:
  - Homepage has no login of its own, so the installer puts a small Caddy proxy (`homepage-auth`) in front of it on `:3000` and Homepage itself is not published. The dashboard shows your API keys and stack status, so it gets its **own** username and password: the wizard refuses the `*arr` admin username or password. The default username is `dashboard`.
  - The password is stored only as a bcrypt hash, in `config/homepage-auth/Caddyfile` (root-only). On re-runs you can keep the saved login or set a new one.
  - With `--config`, set `secrets.homepage_username` and `secrets.homepage_password`. If no password is given and none is saved, one is generated and saved root-only in `secrets/.homepage_password` in the stack directory.
- **Optional Public Domain (reverse proxy, off by default)**:
  - Give a base domain (e.g. `home.example.com`) and each web app is reached at `<app>.<domain>`: `homepage.home.example.com`, `sonarr.home.example.com`, `qbittorrent.home.example.com`, and so on. Choose HTTP or HTTPS for the proxy.
  - The installer points the Homepage tiles and printed URLs at those names, adds SABnzbd's name to its hostname allow-list, and writes a ready-to-use nginx config to `nginx/arr-stack.conf` in the stack directory (one `server` block per app, with WebSocket support). Copy it to `/etc/nginx/conf.d/`, point DNS at the nginx host, and reload nginx. For HTTPS, run the `certbot --nginx` command printed at the top of that file.
  - The Homepage name goes through the dashboard login. The apps stay reachable at `http://<server-ip>:<port>` too. Plain HTTP sends logins unencrypted, so use it only on a trusted network.
  - With `--config`, set `"public_access": {"domain": "home.example.com", "scheme": "http"}`. Leave it out to keep it off.
- **Optional Guided Indexer Setup (Prowlarr)**:
  - Tick popular Usenet indexers (**NZBgeek, NzbPlanet, DrunkenSlug, NZBFinder, DOGnzb, altHUB**, or Custom Newznab) and/or Torrent indexers (**YTS, EZTV, 1337x, Nyaa.si**, or Custom Torznab) right in the wizard — Prowlarr automatically syncs them straight into Radarr, Sonarr, and Lidarr.
- **Local or Auto-Discovered NAS Storage**:
  - Choose a local folder on your mini PC, **or** enter your NAS IP/hostname to auto-discover both **NFS** (`showmount`) and **SMB/CIFS** (`smbclient`) shares.
  - Configures boot-safe `/etc/fstab` (`x-systemd.automount,_netdev,nofail`), root-only `0600` SMB credentials, and a Docker systemd mount drop-in (`RequiresMountsFor=`) so containers never write to the local SSD if the NAS is offline.
  - When using a NAS with SABnzbd, choose whether to keep SABnzbd's `incomplete` unpack folder on the mini PC's local SSD or on the NAS share.
- **Full [TRaSH Guides](https://trash-guides.info/) Auto-Configuration**:
  - Unified `/data` container mount for instant atomic moves and hardlinks (`/data/usenet/{incomplete,complete/{movies,tv,music}}`, `/data/torrents`, `/data/media/{movies,tv,music}`).
  - Local SSD config/SQLite storage (`/opt/arr-stack/config/<app>`).
  - Jellyfin-compatible TRaSH naming schemes, `copyUsingHardlinks=true`, `downloadPropersAndRepacks=doNotPrefer`, SABnzbd TRaSH settings & categories, Prowlarr full sync, Recyclarr v8 TRaSH profiles/CFs, and Jellyfin libraries.
- **Re-runnable & Live Storage Migration**:
  - Re-run `sudo ./install.sh` anytime to add/remove apps or migrate storage (e.g. Local → NAS or NAS → Local). Existing settings are pre-selected from `/opt/arr-stack/state.json`, mounts and `docker-compose.yml` are updated cleanly, and an optional `rsync -aH` step copies or moves existing media while preserving hardlinks.

## Quick Start (on Ubuntu Server)

```bash
git clone https://github.com/automation-avenue/automated_arr.git
cd automated_arr
sudo ./install.sh
```

> **Looking for the exact version shown in the original YouTube video (pre-Gluetun)?**
> Clone the `v1.0.0` release tag instead:
> ```bash
> git clone --branch v1.0.0 https://github.com/automation-avenue/automated_arr.git
> cd automated_arr
> sudo ./install.sh
> ```

### Pop!_OS and other Ubuntu-based distributions

The installer reads `UBUNTU_CODENAME` from `/etc/os-release`, so on Pop!_OS 24.04 it installs Docker CE from Docker's `noble` repository.

#### Docker installed as a snap

On desktops Docker is often the snap package (`which docker` prints `/snap/bin/docker`). The installer keeps it. Replacing it would delete every image, container and volume it holds. Snap Docker runs in a sandbox with its own view of the filesystem, though:

- It can use folders under `/home` (but not inside hidden folders directly in your home, such as `~/.local`), `/media` and `/mnt`.
- It cannot read files in `/etc`, and bind mounts from `/srv` or `/opt` show empty folders, so media written there would never reach your disk.

So with snap Docker, put the stack directory and the media folder under your home folder (a NAS mount point under `/mnt` or `/media` is fine). The installer checks this before it changes anything, and the wizard suggests `~/media` in place of `/srv/media`:

```bash
sudo ./install.sh --stack-dir /home/<you>/arr-stack
```

### Optional CLI Flags

- **Preview without making changes**:
  ```bash
  sudo ./install.sh --dry-run
  ```
- **Unattended / reproducible run from a JSON config**:
  ```bash
  sudo ./install.sh --config my-stack.json
  ```
- **Install somewhere other than `/opt/arr-stack`** (keep it on a local disk, not the NAS):
  ```bash
  sudo ./install.sh --stack-dir /data/arr-stack
  # or
  sudo ARR_STACK_DIR=/data/arr-stack ./install.sh
  ```
  The directory can be absolute or relative; a relative path is taken from the directory you run the installer in (for example `--stack-dir ../arr-stack`) and is recorded as an absolute path. A leading `~` is refused, because under `sudo` it would point to root's home. `--stack-dir` wins over `ARR_STACK_DIR`. After a successful install the directory is recorded in `/etc/arr-stack/stack_dir`, so later runs of `sudo ./install.sh` reuse it without the flag. Changing it later starts a fresh stack in the new directory: stop the old one first (`docker compose down` in the old directory), or move the directory and pass the new path.

## Post-Install: Pick Public Torrent Indexers in Prowlarr

After the stack is running, this command lists every Prowlarr indexer that is a **public torrent** tracker in **en-US** carrying both **Movies and TV** categories. It tests the connection of each one not yet added, then shows a checkbox list:

- `✓` passed the test (pre-checked), `✗` failed with the reason (unchecked; tick it to add it anyway with `forceSave`), `•` already in Prowlarr (pre-checked, not re-tested; untick to remove it after a confirmation).
- `space` toggles one, `a` toggles all, `i` inverts, `enter` applies. Prowlarr then syncs the result to Radarr, Sonarr and Lidarr.

```bash
just prowlarr-indexers                       # uses the recorded stack directory
just prowlarr-indexers /data/arr-stack       # or name it
# or directly:
sudo /opt/arr-stack/.venv/bin/python -m arr_installer.configurators.prowlarr_indexers --stack-dir /opt/arr-stack
```

Options: `--language` (default `en-US`), `--workers` (indexers tested at once, default 8), `--url` (default `http://127.0.0.1:9696`), `--api-key` (default: read from `<stack>/config/prowlarr/config.xml`). Cloudflare-protected indexers are tagged `flaresolverr` when the installer set up FlareSolverr, so their tests go through it.

## Remove a Stack to Reinstall It

`just clean-stack` stops the stack's containers, deletes its directory (configs, secrets, `state.json`, `.venv`) and, if it is the recorded stack, removes `/etc/arr-stack/stack_dir` and the per-install keys there. Media folders are never touched. It asks you to type the directory name to confirm; `--yes` skips that.

```bash
just clean-stack                             # the recorded stack directory
just clean-stack /home/you/arr-stack --yes   # or name it
sudo ./install.sh --stack-dir /home/you/arr-stack
```

It refuses a directory that has neither `state.json` nor `docker-compose.yml`. A managed NAS mount in `/etc/fstab` and the Docker `arr-mounts.conf` drop-in are left in place; it prints a note if the fstab block exists.

## Gluetun VPN Setup & Getting Provider Credentials

When you select **VPN-Protected `*arr` Stack with Gluetun kill-switch** at the start of `sudo ./install.sh`, routed containers share Gluetun's network namespace. If the VPN drops, Gluetun's built-in firewall blocks all traffic automatically.

By default both **qBittorrent and Prowlarr** are routed (FlareSolverr follows Prowlarr). Prowlarr runs every indexer search, RSS poll and `.torrent` download that Radarr, Sonarr and Lidarr ask for, so routing only qBittorrent would still show your home IP to every tracker site. You can still pick "qBittorrent only" in the wizard; a later re-run keeps that choice.

**Standard mode (no VPN)** stays available, for example for a test install or a Usenet-only stack. Turning the VPN off on an existing install, or taking qBittorrent or Prowlarr off the VPN, shows a warning first. For qBittorrent you then choose between:

- **Stop all torrents first** (recommended): the installer asks for qBittorrent's current Web UI password and stops every torrent while qBittorrent is still behind the VPN. They stay stopped until you resume them. If they can't be stopped, nothing is changed.
- **Keep them running**: fine for a test install. Active and seeding torrents resume from your home IP.
- **Cancel**: keep the VPN and change nothing.

With `--config`, torrents are stopped too unless the file sets `"stop_torrents_before_vpn_off": false`. Give the current password as `secrets.qbittorrent_current_password`, or the installer tries `secrets.admin_password`. If the file leaves out `vpn.routed_apps`, both apps are routed.

> **Important:** In Gluetun mode, qBittorrent's WebUI stays on `:8081` (published via Gluetun), host torrent port `6881` is closed, and Radarr/Sonarr/Lidarr are automatically configured to reach qBittorrent at `gluetun:8081`. Credentials are saved root-only (`0600`) in `<stack directory>/secrets/.gluetun.env`; a file left in `/etc/arr-stack/.gluetun.env` by an older installer is moved there on the next run.

### How to get credentials for each provider

- **ProtonVPN (Recommended — WireGuard + NAT-PMP Port Forwarding)**
  1. Sign in at `https://account.protonvpn.com` → **Downloads** → **WireGuard configuration**.
  2. Choose **GNU/Linux**, enable **NAT-PMP (Port Forwarding)** *(requires Proton VPN Plus/Unlimited)*, pick any server, and click **Create**.
  3. Open the `.conf` file and copy **`PrivateKey`** (or import the `.conf` file directly in the wizard).
  4. *Free tier note:* Select **Free tier** in the wizard (`FREE_ONLY=on`), though note Proton Free does not support P2P/torrenting or port forwarding.

- **NordVPN (OpenVPN Service Credentials or WireGuard)**
  1. Sign in at `https://my.nordaccount.com` → **NordVPN** → **Manual setup** → **Set up NordVPN manually**.
  2. **For OpenVPN (easiest):** Copy the **Service credentials** (**Username** and **Password** — do *not* use your regular account email/password).
  3. **For WireGuard (NordLynx):** On the same page, generate an **Access token** — the wizard can automatically exchange it for your WireGuard private key.

- **Surfshark (WireGuard or OpenVPN)**
  1. Sign in at `https://my.surfshark.com` → **VPN** → **Manual setup**.
  2. **WireGuard:** Generate a keypair, download a `.conf` file, and provide **`PrivateKey`** + IPv4 **`Address`** (e.g. `10.14.0.2/16`), or import the `.conf` file directly.
  3. **OpenVPN:** Use the manual setup **Service Username** and **Password**.

- **Mullvad (WireGuard)**
  1. Sign in at `https://mullvad.net/account` → **WireGuard configuration** → generate a key and download the `.conf` file.
  2. Provide **`PrivateKey`** and the IPv4 **`Address`** (e.g. `10.x.x.x/32`), or import the `.conf` file directly in the wizard.

- **Private Internet Access / PIA (OpenVPN + Native Port Forwarding)**
  1. Use your PIA account username (e.g. `p1234567`) and password.
  2. Leave **Port Forwarding** enabled in the wizard and optionally enter a region (e.g. `CA Toronto`, `Netherlands`).

- **AirVPN (WireGuard or OpenVPN + Static Port Forwarding)**
  1. Go to **Client Area → Config Generator** to get a WireGuard `.conf` (or OpenVPN credentials).
  2. Optionally reserve a forwarded port at `https://airvpn.org/ports` and enter it when prompted.

- **Custom WireGuard / Custom OpenVPN**
  - **Custom WireGuard:** Import any provider's `.conf` file directly (or enter `PrivateKey`, `Address`, `PublicKey`, and numeric `Endpoint IP:Port`).
  - **Custom OpenVPN:** Point the wizard to your `.ovpn` file (must use a numeric server IP, not a hostname) plus optional username/password.

### Verifying your VPN tunnel & kill-switch

At the end of installation, the Verification Dashboard automatically queries the public IP from **inside** qBittorrent and confirms `VPN IP ≠ Host IP`. To verify BitTorrent peer/tracker traffic directly, paste the free **Torrent Address Detection** magnet link from `https://ipleak.net` into qBittorrent — the page will display your VPN IP instead of your home ISP IP.

## Architecture & Paths on Server

Paths below use the default stack directory, `/opt/arr-stack`; see `--stack-dir` above to change it.

| Path | Purpose |
| :--- | :--- |
| `/opt/arr-stack/docker-compose.yml` | Generated Compose stack |
| `/opt/arr-stack/.env` | PUID/PGID, TZ, `MEDIA_ROOT`, `CONFIG_DIR` |
| `/opt/arr-stack/justfile` | Compose shortcuts — run `just up`, `just down`, `just restart [service]`, `just update`, `just ps`, `just logs [service]` from the stack directory |
| `/opt/arr-stack/state.json` | Persisted wizard selections for re-runs & migrations |
| `/opt/arr-stack/config/<app>` | App configs & SQLite databases (always on local SSD) |
| `/etc/arr-stack/.smbcredentials` | Root-only (`0600`) SMB credentials when SMB auth is used |
| `/etc/arr-stack/stack_dir` | Stack directory of the last successful install, reused by later runs |
| `/opt/arr-stack/secrets/.gluetun.env` | Root-only (`0600`) Gluetun VPN private keys / credentials when VPN mode is enabled |
| `/etc/systemd/system/docker.service.d/arr-mounts.conf` | Ensures Docker waits for NAS mount before starting containers |

## Development & Tests

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v

# With coverage report
.venv/bin/pytest --cov
```

### Container image versions

Images are never pulled as `latest`. Every image is pinned to an explicit release tag in
[`arr_installer/docker/images.toml`](arr_installer/docker/images.toml), and the compose
template reads its pins from that file.

```bash
just images-check    # compare every pin with upstream; exits 1 if any are stale
just images-update   # rewrite stale tags in images.toml (then re-run tests and commit)
```

linuxserver.io images are checked against the version label of their `latest` build.
All other images are checked against their highest stable `X.Y.Z` tag. Recyclarr stays on
major 8 (`major = 8`), because `recyclarr.yml.j2` targets the v8 config schema. The check
reports any newer major as informational only.
