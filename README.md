<div align="center">

<img src="https://raw.githubusercontent.com/RogueAssassin/RogueDashboard/main/app/static/icons/roguedashboard-approved-128.png" width="128" height="128" alt="RogueDashboard logo">

# RogueDashboard

**Local-first service monitoring, uptime, incidents and Discord notifications for Docker and Podman environments.**

[![Release](https://img.shields.io/badge/RELEASE-2.7.0-d97757?style=for-the-badge&labelColor=45464d)](https://github.com/RogueAssassin/RogueDashboard/releases)
[![Build](https://img.shields.io/github/actions/workflow/status/RogueAssassin/RogueDashboard/ci.yml?branch=main&style=for-the-badge&label=BUILD&labelColor=45464d)](https://github.com/RogueAssassin/RogueDashboard/actions/workflows/ci.yml?query=branch%3Amain)
![Engine](https://img.shields.io/badge/ENGINE-DOCKER%20%7C%20PODMAN-00cbe6?style=for-the-badge&labelColor=45464d)
![Platform](https://img.shields.io/badge/PLATFORM-AMD64%20%7C%20ARM64-42d6a4?style=for-the-badge&labelColor=45464d)

</div>

RogueDashboard is the monitoring and visibility layer for a media-server stack. It runs as a lightweight unprivileged container, checks services even when no browser is open, stores uptime and incident history in SQLite, and can send Discord DOWN/RECOVERED notifications.

It deliberately stays separate from [**RogueForge**](https://github.com/RogueAssassin/RogueForge), which owns Docker/Podman management, updates and logs. RogueDashboard does **not** need an engine socket.

## Screenshots

![RogueDashboard, Default theme](docs/screenshots/dashboard-default.png)

| Light | Dark |
| --- | --- |
| ![Light theme](docs/screenshots/dashboard-light.png) | ![Dark theme](docs/screenshots/dashboard-dark.png) |

The layout adapts to the device: three columns on a desktop, two on a tablet, one on a phone, with larger touch targets and a sign-in sheet on touch screens.

| Tablet | Phone |
| --- | --- |
| ![Tablet layout](docs/screenshots/dashboard-tablet.png) | ![Phone layout](docs/screenshots/dashboard-phone.png) |

**Jump to:** [Screenshots](#screenshots) · [Highlights](#highlights) · [Install](#quick-install--podman) · [Search and filters](#search-and-filters) · [Discord](#discord-notifications) · [Themes](#themes) · [Updating](#updating) · [Docs](#documentation)

## Highlights

- always-on monitoring with the browser closed
- DEGRADED, DOWN and RECOVERED incident lifecycle
- persistent uptime, health history and incidents
- 1h, 24h, 7d and 30d availability windows
- Discord notifications with retry, cooldown and delivery history
- maintenance mode and per-service alert silencing
- editable pages, sections, card layout, titles and icons
- a status line that says whether everything is running, with a one-click filter to the problems when it is not
- layouts for desktop, tablet and phone, and sign-in that stays signed in per device (30 days, renewed by use)
- instant search, `status:down` filtering, a problem chip and an issue count in the browser tab title
- Default (Rogue navy), Light, Dark and System themes, shared with RogueForge and RogueMediaValidator
- native media-service and Rogue ecosystem integrations
- one `compose.yaml` for Docker and Podman
- read-only root filesystem, dropped capabilities and no engine socket
- consistent scheduled SQLite backups, graceful shutdown and a self-healing monitor
- amd64 and arm64 container images

## Rogue ecosystem

| Service | What it does |
| --- | --- |
| **RogueDashboard** | Lightweight service visibility, health, uptime, incidents, Discord alerts and dashboard customisation. |
| [**RogueForge**](https://github.com/RogueAssassin/RogueForge) | Docker/Podman stack management, verified updates, live logs, terminals and troubleshooting. |
| [**RogueMediaValidator**](https://github.com/RogueAssassin/RogueMediaValidator) | Torrent/media validation and protection, including policy enforcement and diagnostics. |
| [**RogueRoute-GPX**](https://github.com/RogueAssassin/RogueRoute-GPX) | Routing and GPX services for route generation, processing and mapping workflows. |

The Rogue applications are intentionally separated by responsibility. RogueDashboard can read safe status information from the other services without receiving container-engine privileges or their administrator credentials.

## Default layout

```text
/opt/media-server/
├── roguedashboard/
│   ├── compose.yaml
│   ├── .env
│   ├── data/
│   └── custom/
│       └── icons/
├── rogueforge/
├── roguemediavalidator/
├── rogueroute-gpx/
├── radarr/
├── sonarr/
└── ...
```

Persistent state belongs in `data/`. Optional custom service icons belong in `custom/icons/`.

## Quick install — Podman

Rootless Podman maps the container user (UID 10001) to a different host UID, so `data/` must be
owned through the user namespace rather than with a plain `chown 10001`:

```bash
sudo mkdir -p /opt/media-server/roguedashboard/{data,custom/icons}
sudo chown -R "$USER": /opt/media-server/roguedashboard
cd /opt/media-server/roguedashboard
podman unshare chown -R 10001:10001 data

curl -fsSL https://raw.githubusercontent.com/RogueAssassin/RogueDashboard/main/compose.yaml -o compose.yaml
curl -fsSL https://raw.githubusercontent.com/RogueAssassin/RogueDashboard/main/.env.example -o .env
chmod 600 .env

nano .env

podman network inspect media-net >/dev/null 2>&1 || podman network create media-net
podman compose --env-file .env -f compose.yaml pull
podman compose --env-file .env -f compose.yaml up -d
```

Open `http://HOST:7805`, create the administrator account on first launch, then use **Customise** to configure the dashboard.

On SELinux hosts (Fedora, RHEL, Rocky) and for start-on-boot behaviour see [Installation → Rootless Podman](docs/INSTALLATION.md#rootless-podman).

## Quick install — Docker

```bash
sudo mkdir -p /opt/media-server/roguedashboard/{data,custom/icons}
sudo chown -R 10001:10001 /opt/media-server/roguedashboard/data
cd /opt/media-server/roguedashboard

curl -fsSL https://raw.githubusercontent.com/RogueAssassin/RogueDashboard/main/compose.yaml -o compose.yaml
curl -fsSL https://raw.githubusercontent.com/RogueAssassin/RogueDashboard/main/.env.example -o .env
chmod 600 .env

nano .env

docker network inspect media-net >/dev/null 2>&1 || docker network create media-net
docker compose --env-file .env -f compose.yaml pull
docker compose --env-file .env -f compose.yaml up -d
```

Open `http://HOST:7805` and complete first-run setup.

The supplied `.env.example` explains every supported deployment, monitoring, integration and Discord setting. Keep your populated `.env` private.

## Supported integrations

Native collectors or health support are available for qBittorrent, Prowlarr, Radarr, Sonarr, Seerr, Bazarr, Tautulli, Pi-hole, Nginx Proxy Manager, RogueForge, RogueMediaValidator, RogueRoute-GPX/OSRM/Manager and custom JSON APIs.

Uptime Kuma remains available only for migration compatibility while RogueDashboard's replacement coverage is validated.

## Discord notifications

Create a Discord channel webhook and add it to `.env`:

```env
RGDASH_DISCORD_ENABLED=true
RGDASH_DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
RGDASH_DISCORD_NOTIFY_DOWN=true
RGDASH_DISCORD_NOTIFY_RECOVERY=true
RGDASH_DISCORD_NOTIFY_DEGRADED=false
```

Recreate the container, then use **Customise → Connect → Send Discord test**. Monitoring and notification delivery continue when the browser is closed.

## Customise

Administrators can configure RogueDashboard from the web interface without manually editing JSON or SQLite. This includes dashboard/page/section titles, cards per row, card placement and span, visibility, icons, URLs, health endpoints, integrations, alert controls and card density.

**Customise → Connect** also exposes monitoring status, Discord testing and migration readiness.

## Search and filters

Press **/** or **Ctrl+K** for the command palette, or type in the search box. Terms are combined (all must match):

| Query | Shows |
| --- | --- |
| `plex` | cards whose name, description, section or tags contain the text |
| `tag:media` | cards with that exact tag |
| `fav:` | favourites |
| `status:down` | services currently DOWN (`status:degraded`, `status:online` and `status:unknown` also work) |
| `status:issues` | anything DOWN or DEGRADED |

When something is down or degraded, a red or amber chip appears above the cards; click it to filter to the problem services. The browser tab title also shows the count, for example `(2) RogueDashboard`, so you can spot problems from another tab.

## Themes

The theme button at the top right switches between **Default** (Rogue navy), **Light**, **Dark** and **System** (follows the device's light or dark setting). The choice is saved per browser. RogueDashboard, RogueForge and RogueMediaValidator share the same menu and palette, with one warm clay accent.

## Persistent files

Keep these between upgrades:

```text
.env
data/
custom/
```

`data/` contains the SQLite database with users, dashboard configuration, health samples, incidents and notification history.

## Security model

RogueDashboard:

- runs as an unprivileged user
- uses a read-only root filesystem
- drops Linux capabilities and enables `no-new-privileges`
- does not mount the Docker or Podman socket
- keeps API credentials and Discord webhook URLs server-side

Use [RogueForge](https://github.com/RogueAssassin/RogueForge) for container lifecycle operations, updates, live logs and terminals.

## Documentation

- [Installation](docs/INSTALLATION.md)
- [Configuration](docs/CONFIGURATION.md)
- [Upgrading](docs/UPGRADING.md)
- [Reverse proxy](docs/REVERSE_PROXY.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Security](docs/SECURITY.md)
- [Support matrix](docs/SUPPORT.md)
- [Testing channel](docs/TESTING.md)
- [Changelog](CHANGELOG.md)

## Updating

RogueDashboard uses the same update pattern as RogueForge:

```bash
cd /opt/media-server/roguedashboard

# Stable production
./update.sh latest

# Testing channel
./update.sh testing

# Pinned release
./update.sh 2.7.0
```

The updater detects Docker or Podman, preserves your existing `.env`, `data/` and `custom/`, takes a consistent database backup and backs up deployment files, pulls the requested image **before** changing any configuration, recreates the container and verifies the health endpoint. If the new version does not become healthy it automatically rolls back to the image that was running. Keep local compose customisations in `compose.override.yaml` so updates never overwrite them.

`main` is the stable production branch. `testing` is the proving ground for the next release.
