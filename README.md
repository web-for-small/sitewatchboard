# SiteWatchBoard

Website monitoring you host yourself. One dashboard shows whether your websites are up, how fast they are, and what needs your attention. Your phone tells you when something breaks.

![The dashboard with example websites](docs/dashboard.png)

## What it checks

**Every website, all the time**
- Does it answer, how fast, and is a certain text on the page?

**Every website, once a day**
- SSL certificate and domain name expiry
- Google PageSpeed (needs your own free key)
- Mail records that protect against fake emails (SPF, DMARC)
- Security headers, spam words on the homepage, spam blacklists

**WordPress websites, if you connect them**
- Waiting updates, changed core files, PHP errors, database size
- Visits and login attempts from the server log (cPanel hosting over SSH only)

**Backups and scheduled jobs**
- Your job calls a private address when it finishes. You get an alert if it fails or stays silent.

Alerts go to your phone ([ntfy](https://ntfy.sh)), to an email address or to a webhook.

## Install

You need a small server with [Docker](https://docs.docker.com/engine/install/). It should not be the server your websites run on, otherwise both go down together.

```sh
mkdir sitewatchboard && cd sitewatchboard
curl -fsSLO https://raw.githubusercontent.com/web-for-small/sitewatchboard/main/compose.yaml
docker compose up -d
docker compose logs app
```

The last command shows a **setup code**. Open `http://your-server:8080`, type the code, choose a login and an alert, and add your first website.

### HTTPS

Use HTTPS if the dashboard can be reached from the internet. Point a domain name at your server, open ports 80 and 443, and put this in a file named `.env` next to `compose.yaml`:

```sh
COMPOSE_PROFILES=https
SWB_DOMAIN=monitor.example.com
SWB_BIND=127.0.0.1
SWB_PROXY=1
```

Run `docker compose up -d` again and open `https://monitor.example.com`. The certificate is made and renewed for you.

Do you already have a web server such as Caddy, nginx or Traefik? Leave out the first two lines and forward your domain to `127.0.0.1:8080`. Your web server must set `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host`.

### Update

```sh
docker compose pull && docker compose up -d
```

The database is copied before an update changes its layout.

## Connect WordPress

**Any hosting:** choose *With our plugin* when you add or edit the website. Download the plugin there, install it in WordPress, and copy the secret from *Settings > SiteWatchBoard*. The plugin can only read health information.

**cPanel hosting with SSH:** open *Hosting* and add the account. The page shows a public key for cPanel and a script to upload. This also gives you visits, login attempts and disk use. It needs WP-CLI on the server.

## Backups and jobs

Add one under *Servers and jobs* and call its address at the end of your script:

```sh
curl -fsS "https://monitor.example.com/api/push/YOUR-TOKEN?status=up&msg=OK"
```

Send `status=down` when the job failed. The website shows ready-made commands, including one that puts your own lines on the dashboard. Scripts written for Uptime Kuma push monitors work unchanged, apart from the address.

## Settings for the server

These go into `.env`. All are optional.

| Name | Default | Meaning |
|---|---|---|
| `SWB_PORT` | `8080` | Port on your server |
| `SWB_BIND` | `0.0.0.0` | Address to listen on. `127.0.0.1` when a web server is in front |
| `SWB_PROXY` | `0` | Number of web servers in front. Leave it at 0 when there are none |
| `SWB_ALLOW_PRIVATE` | `0` | `1` allows monitoring addresses in your home or office network |
| `SWB_DOMAIN` | | Domain name for the built-in HTTPS |

## Good to know

- **Lost password:** `docker compose exec app python -m sitewatchboard reset-password`
- **Move to another server:** *Settings* has an export and import of your list. To move the history too, stop the app and copy the `data` volume.
- **If this server itself dies**, it cannot tell you. Put a free check from a service such as [healthchecks.io](https://healthchecks.io) under *Settings > Outside watchdog address*.
- One login, one language (English) and no public status page for now.
- It sends no usage data. It contacts your websites, DNS, domain registries (rdap.org and whois), two spam blacklists, your alert service, and Google if you add a key.

## Help and changes

This is a free project and help is best effort. Please report bugs under *Issues*. For security problems read [SECURITY.md](SECURITY.md).

Run the tests:

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[test]' && .venv/bin/pytest
```

## Licence

MIT, see [LICENSE](LICENSE). The WordPress plugin in `connectors/sitewatchboard-connector` is GPL-2.0-or-later, like WordPress.
