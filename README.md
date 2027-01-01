# SiteWatchBoard

[![Buy me a coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/webforsmall)

SiteWatchBoard is free, with no paid version and no ads. If it saves you time or trouble, you can [buy me a coffee](https://buymeacoffee.com/webforsmall). It helps me keep it free and make it better. Thank you!

**Beta.** It works and is tested, but it is young. [What changed](CHANGELOG.md)

Website monitoring you host yourself. One dashboard shows whether your websites are up, how fast they are, and what needs your attention. Your phone tells you when something breaks.

![The dashboard with example websites](docs/dashboard.png)

## What it checks

**Every website, all the time**
- Does it answer, how fast, and is a certain text on the page?

**Every website, once a day**
- SSL certificate and domain name expiry
- Google scores of the homepage: speed, accessibility, best practices and SEO basics (needs your own free key)
- Mail records that protect against fake emails (SPF, DMARC)
- Security headers, spam words on the homepage, spam blacklists
- Whether the contact form is still on its page

**Every website, once a week**
- Broken links and pictures, also links to other websites

**Pages that must work, every 15 minutes**
- Up to 10 pages per website that you choose, for example the checkout

**WordPress websites, if you connect them**
- Waiting updates, changed WordPress and plugin files, PHP files between the uploads
- Plugins that were abandoned or removed from wordpress.org
- PHP errors, failed emails, logins, new users, size of the database and the website folder
- Whether the website is hidden from Google by mistake
- Whether emails of the website arrive, with a test email once a week
- Visits, server errors and disk use, if your hosting sends reports

**Backups and scheduled jobs**
- Your job calls a private address when it finishes. You get an alert if it fails or stays silent.

Alerts go to your phone ([ntfy](https://ntfy.sh)), to an email address or to a webhook.

It works well on a phone too. Use *Add to Home Screen* in the browser of your phone, and it opens like an app.

## Install

You need a small server with [Docker](https://docs.docker.com/engine/install/). It should not be the server your websites run on, otherwise both go down together.

1. Get the file that describes the installation:

   ```sh
   mkdir sitewatchboard && cd sitewatchboard
   curl -fsSLO https://raw.githubusercontent.com/web-for-small/sitewatchboard/main/compose.yaml
   ```

2. **Can your server be reached from the internet?** Then set up [HTTPS](#https) now, before the first start. Docker opens the port even if a firewall such as ufw blocks it, and without HTTPS your password can be read on the way. At home or in the office you can skip this step.

3. Start it and read the log:

   ```sh
   docker compose up -d
   docker compose logs app
   ```

The log shows a **setup code**. Open `http://your-server:8080`, or your `https://` address, type the code, choose a login and an alert, and add your first website.

### HTTPS

Point a domain name at your server, open ports 80 and 443, and put this in a file named `.env` next to `compose.yaml`:

```sh
COMPOSE_PROFILES=https
SWB_DOMAIN=monitor.example.com
SWB_BIND=127.0.0.1
SWB_PROXY=1
```

Run `docker compose up -d` and open `https://monitor.example.com`. The certificate is made and renewed for you.

Do you already have a web server such as Caddy, nginx or Traefik? Leave out the first two lines and forward your domain to `127.0.0.1:8080`. Your web server must set `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host`. Caddy does this on its own:

```
monitor.example.com {
	reverse_proxy 127.0.0.1:8080
}
```

If Cloudflare is in front of your web server, pass on the visitor's address, otherwise the login limit counts Cloudflare and not the visitor. In Caddy, put `header_up X-Forwarded-For {header.CF-Connecting-IP}` inside `reverse_proxy`. Only do this if your server accepts web traffic from Cloudflare alone.

### Update

```sh
docker compose pull && docker compose up -d
```

The database is copied before an update changes its layout. [CHANGELOG.md](CHANGELOG.md) says what is new.

### Coming from Uptime Kuma?

This brings over websites, ports, push monitors with their addresses, folders and history. Kuma can keep running. Run this in the `sitewatchboard` folder:

```sh
sqlite3 /path/to/kuma/data/kuma.db ".backup kuma-copy.db"
docker compose exec -T app python -m sitewatchboard import-kuma - < kuma-copy.db
rm kuma-copy.db
```

Notification settings and other kinds of checks are not imported. Add `--no-jobs` before the `-` to leave out push monitors.

## Alerts

The top of the dashboard only shows what is down right now. Everything else is listed below the websites, by severity:

- **Critical** turns a website red: down, hacked, or about to expire.
- **Warning** turns it amber: it needs attention soon.
- **Info** keeps it green and is folded away.

Administrators decide under *Alerts* what counts as a problem. You can change the severity and the limit of every alert, switch it off, use it for one group or website only, or make your own on any measurement.

Everybody chooses under *Notifications* how to be told (phone, email or webhook) and which severities or single alerts go there. Limited users have this too, but only hear about websites they can see.

Click the title of a group or section to fold it. Your browser remembers that. A folded group keeps a coloured dot, so you still see when something is wrong.

Press *Acknowledge* when you have seen a message. It folds away and sends no more reminders. It returns when it gets worse, when it comes back after being solved, or after some time: 30 days for information, 7 days for everything else.

### Planned maintenance

Do you update a server, or does your hosting work every Sunday night? Add the time under *Settings > Planned maintenance*, for everything, a group or one website. There are no alarms in this time, and failures do not count as downtime. If something still does not work afterwards, the alarm comes then.

## Links, pages and forms

**Broken links** need no setup. The check opens at most 100 pages and 1,000 links per website, slowly, one after the other on your own website. It never logs in, puts nothing into a shopping cart and sends no forms. A link counts as broken when it failed on two different days. Some websites, such as LinkedIn, refuse every program: these links are listed as *could not be checked*.

**Missing style and script files** need no setup either. Every 15 minutes the check reads the homepage and the important pages and loads the style and script files they need from your own website. A page without them still answers, but it looks broken or its menu and forms do not work. This happens, for example, when a caching plugin deletes its files but keeps the pages. You get a warning when a file fails twice, 5 minutes apart. Files from other websites are left to the check for broken links.

**Important pages** and the **page with the contact form** are under *More options* when you edit a website.

**The test email** shows whether messages from a contact form can reach you. It needs the WordPress plugin, version 1.2.0 or newer, and a mailbox that SiteWatchBoard can read (IMAP with SSL). Make a new mailbox only for this, at another provider than your hosting, and enter it under *Settings > Test mailbox*. Then switch on *Send a test email once a week* for the website. The email is sent the same way as all emails of WordPress, but the form itself is not filled in.

## Monthly reports

*Reports* shows one page per website and month, to print or save as a PDF: uptime, outages, installed updates, backups, security, speed, links and forms. You can add your own words about what you did. Write your name or company for the last line under *Settings*. Choose a backup job when you edit the website, and the report counts the days with a finished backup.

Limited users can open the reports of their own websites. Nothing is sent to customers by itself.

## What is measured and how long it is kept

Under *Settings > Choose measurements* you can switch off anything you do not need, for example DMARC or spam blacklists. It is then not checked, not shown and causes no alerts. To switch something off for one website only, edit that website.

Every single check is kept for 14 days, averages per hour for 90 days, and averages per day for 400 days. After that, one average per month stays for good. You can change these times under *Settings*, or keep the days for good.

*All data and CSV download* on the page of a website shows the stored numbers as a table: every check with its response time, or averages per hour, day and month.

*Graphs* in the menu draws any measurement from the history: login attempts per day, the size of the website folder or the database, PHP errors, Google scores, uptime and more. Tick the websites or groups you want to see, or take all of them, and choose the time or your own dates. Draw one graph per website, or up to eight websites in one graph. A table with the numbers is below, and there is a CSV file. Administrators can also see how full their hosting accounts are.

## Users

Under *Users* you can give other people a login, for example the owner of a website.

- **Limited** users see only the websites and jobs you pick. You can also let them start a check, acknowledge messages, pause, or change the name, the interval and the text that must be on the page. They never see settings, alert rules, hosting accounts, secrets or other users.
- **Administrators** see and change everything.

You get an invitation link to send to the person. They choose their own password with it. The link works once, for 7 days.

Turn on two-step login under *My login*. You can require it for everybody under *Settings*.

## Connect WordPress

**Any hosting:** choose *With our plugin* when you add or edit the website. Download the plugin there (it is also on the page of every [release](https://github.com/web-for-small/sitewatchboard/releases)), install it in WordPress, and copy the secret from *Settings > SiteWatchBoard*. Nobody can change anything through the plugin. The only thing it does on request is sending the test email, with fixed words and at most 10 times a day. It is not in the plugin directory of WordPress, so it does not update itself: SiteWatchBoard tells you when there is a new version. Upload it the same way.

**Reports from your hosting:** open *Hosting* and add the account. You get a small script and a line for a cron job. The hosting then sends its figures once a day: disk use, visits, server errors and login attempts, and WordPress details too if WP-CLI is there. SiteWatchBoard needs no login to your hosting. The script finds the websites of a cPanel account by itself. On other Linux servers you write them into the script.

Use both together: a website with the plugin also gets its visits and server errors from the report.

If a firewall or a country rule protects your dashboard, let your servers reach the addresses that start with `/api/`.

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

- **Lost password:** `docker compose exec app python -m sitewatchboard reset-password`. Add a user name for somebody other than the first administrator. This also turns off their two-step login.
- **Move to another server:** *Settings* has an export and import of your list. To move the history and users too, stop the app and copy the `data` volume.
- **If this server itself dies**, it cannot tell you. Put a free check from a service such as [healthchecks.io](https://healthchecks.io) under *Settings > Outside watchdog address*.
- One language (English) and no public status page for now.
- It sends no usage data. It contacts your websites and the websites they link to, your test mailbox if you add one, DNS, domain registries (rdap.org and whois), two spam blacklists, your alert service, and Google if you add a key. The WordPress plugin asks wordpress.org about updates, official files and abandoned plugins.

## Help and changes

This is a free project and help is best effort. Please report bugs under *Issues*. For security problems read [SECURITY.md](SECURITY.md).

Run the tests:

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[test]' && .venv/bin/pytest
```

## Licence

MIT, see [LICENSE](LICENSE). The WordPress plugin in `connectors/sitewatchboard-connector` is GPL-2.0-or-later, like WordPress.
