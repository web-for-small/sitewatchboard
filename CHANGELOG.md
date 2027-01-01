# Changelog

SiteWatchBoard is in beta. It works and is tested, but it is young: keep a backup of your data and read this page before you update.

Every change gets a new version number. The first number changes when an update needs something from you, the second for new functions, the third for corrections.

## 1.16.0 - 2027-01-01

### Added
- *Missing style and script files*: every 15 minutes the homepage and the important pages are read, and the style and script files they need from the same website are loaded. When one fails twice, 5 minutes apart, there is a warning (*Style or script files are missing* under *Alerts*), and a message when all of them load again. Until now only the weekly check for broken links noticed this, as information. It can be switched off under *Settings > Choose measurements* or for one website.

The WordPress plugin and the hosting script stay as they are.

## 1.15.0 - 2026-12-31

### Added
- *Graphs*: choose *Own dates* to draw the time between two days. Leave one of them empty for no limit on that side. Uptime and response time have one value per hour up to 14 days, as long as the hours are stored.

The WordPress plugin and the hosting script stay as they are.

## 1.14.0 - 2026-12-31

### Added
- *Graphs* can draw up to eight websites in one graph, each in its own colour, or one graph per website as before.
- Tick any websites or groups you want to see, not only one or all.
- More points: uptime and response time have one value per hour for the last 24 hours and the last 7 days. Long times stay per day much longer before they become weeks. Every value has a dot when there is room for it, and there are more dates below the graphs.

The WordPress plugin and the hosting script stay as they are.

## 1.13.0 - 2026-12-31

### Added
- *Graphs* in the menu: choose a measurement, for example login attempts, the size of the website folder or PHP errors, then the websites and the time. There is one graph per website, with the same scale for all if you want to compare them, a table with the numbers, and a CSV file. Long times are drawn as averages per week or month.
- The disk space and the number of files of a hosting account are now stored every day, so there is a graph for them too. It starts with the day of this update.

### Fixed
- The scale beside the uptime graph showed wrong numbers: the line in the middle was labelled 50%, but it stands for 97.5%.

The database changes with this update. A copy of it is made first. The WordPress plugin and the hosting script stay as they are.

## 1.12.0 - 2026-12-30

### Added
- Three more scores from Google next to the speed, for mobile and desktop: accessibility, best practices and SEO. They come with the same daily test, so Google is not asked more often. They are on the page of the website, in *Data* and in the CSV file, and you can make your own alerts for them.
- Two new alerts: the SEO score or the accessibility score lost 10 points or more since yesterday. A lower SEO score can mean that somebody hid the homepage from search engines by mistake.
- The monthly report shows all four scores for phone and computer, and how the homepage loads on a phone. The SEO score checks technical basics, it says nothing about the place in Google.

The WordPress plugin and the hosting script stay as they are.

## 1.11.5 - 2026-12-29

### Fixed
- Many websites that hang at the same time, for example on one broken hosting server, no longer hold up the checks of the others. What does not work already has a queue of its own, and a check that only waits for an answer no longer blocks the next one. The alerts about such an outage come earlier too.

The WordPress plugin and the hosting script stay as they are.

## 1.11.4 - 2026-12-29

### Fixed
- The dashboard loads much faster, above all with many websites. The details of a website are loaded when you open its row, no longer all of them every minute. Without JavaScript the row has a link to the full page.
- The small line under *Response* has one point per hour.
- Several quick clicks on *Acknowledge* always show the right list. Before, one of the messages could stay in the list for up to a minute, although it was acknowledged.

The WordPress plugin and the hosting script stay as they are.

## 1.11.3 - 2026-12-29

### Fixed
- The blacklist check asks the servers of a blacklist itself when the DNS server of your network gets no true answer. Spamhaus refuses big public DNS servers such as 8.8.8.8, and one kind of refusal looked like "not listed". A blacklist that still does not answer is now named on the page of the website.
- When one part of the regular work fails, for example the daily check, the other parts go on. If it lasts longer than two minutes, *This monitor* shows it and the outside watchdog gets an alarm.
- Many waiting messages of a notification channel that does not work no longer delay the messages of other channels.
- An import file with a damaged value gives a clear message instead of an error page. Nothing was imported in that case before either.
- The login form can no longer be sent from another website.
- Small grey text is easier to read, and links inside a sentence are underlined.

The WordPress plugin and the hosting script stay as they are.

## 1.11.2 - 2026-12-29

### Fixed
- *Acknowledge*, *Undo* and *Acknowledge all* no longer load the whole page again. Only the content changes, the page stays where it is and what is open stays open. Without JavaScript they work as before.

The WordPress plugin and the hosting script stay as they are.

## 1.11.1 - 2026-12-28

### Changed
- The monthly report names failed checks that were too short to count as an outage (*Short interruptions*). They always lowered the percentage, so a report could show 99.96% and no outage without a reason.
- The monthly report says it clearer when links were checked: "80 checked, none broken" instead of "none among 80".

The WordPress plugin and the hosting script stay as they are.

## 1.11.0 - 2026-12-28

### Added
- *This monitor* on the dashboard opens a page of its own: CPU and memory in the last 24 hours, disk and database in the last 30 days, how many checks ran, if the outside watchdog and the notifications work, and times when nothing was watched. The charts start empty and fill from now on.

The database gets one new table. A copy of the old one is made first, as always. The WordPress plugin and the hosting script stay as they are.

## 1.10.4 - 2026-12-27

### Changed
- The PageSpeed score for desktop is shown next to the one for mobile: in the tile at the top, as its own chart, and no longer cut off in the column *Speed*. The columns *Security* and *Mail* have more room as well.

The WordPress plugin and the hosting script stay as they are.

## 1.10.3 - 2026-12-27

### Changed
- The list of monthly reports shows the websites in the groups of the dashboard, in the same order. Each group can be folded.
- *Report* and *Maintenance* are buttons now, next to *Check now* and *Edit*, on the dashboard when you open a website and on its own page.

The WordPress plugin and the hosting script stay as they are.

## 1.10.2 - 2026-12-27

### Changed
- The boxes with the details of a website are easier to read. A long value, for example a list of plugins, stands below its label with the full width of the box, and no longer in a narrow column.

The WordPress plugin and the hosting script stay as they are.

## 1.10.1 - 2026-12-27

### Changed
- While a website or a server port is down, it is checked every 30 seconds until it works again, and not only at its normal interval. The end of an outage and its length are now right to about half a minute, and the message that it works again comes sooner.

The WordPress plugin and the hosting script stay as they are.

## 1.10.0 - 2026-12-27

### New
- **Broken links.** Once a week SiteWatchBoard walks through each website, at most 100 pages and 1,000 links, and opens every link and picture on them, also those to other websites. A link counts as broken when it failed on two different days. The page of the website shows what is wrong and on which page the link is. You can start the check there yourself.
- **Important pages.** Name up to 10 pages of a website, for example the checkout, and a text that must be on them. They are opened every 15 minutes and have their own alarm.
- **Contact form.** Name the page with the contact form, and an alert comes when the form is missing there. Websites with the plugin can also send a test email once a week to a mailbox you choose under *Settings > Test mailbox*. You hear about it when the email does not arrive or lands in the spam folder.
- **Monthly report.** One page per website to print or save as a PDF: uptime, outages, installed updates, backups, security, speed, links and forms, and your own words about what you did. Limited users can open the reports of their websites. A message on the first day of the month is possible, choose *Monthly reports are ready* under *Notifications*.
- **Planned maintenance.** For everything, a group or one website; once, every day or every week. In this time there are no alarms, and failures do not count as downtime. If something still does not work afterwards, the alarm comes then.

### Changed
- The dashboard renews its numbers without loading the whole page again. It now also does so while a website is unfolded, and at once when you come back from another tab or app. When the monitor cannot be reached, the page says that its numbers are old.
- While something is down, the box *Alerts* no longer says that nothing needs attention. Outages are at the top of the page, everything else is under *Alerts*.

The test email needs version 1.2.0 of the WordPress plugin. Everything else works with the older one. The hosting script stays as it is.

## 1.9.4 - 2026-12-27

### Changed
- The alert *Old PHP version* now starts below PHP 8.3. PHP 8.2 gets no security updates after 31 December 2026. If you changed this alert yourself, your own limit stays.

## 1.9.3 - 2026-12-25

### Changed
- The alert *PHP errors* counts only what PHP and the database wrote. Plugins also write their own notes into the PHP error log, for example WooCommerce about its payment blocks, and such a note is no error. Nothing changes for fatal errors.

### New
- These notes are kept as their own value: on the page of the website, in the history and the CSV file, and you can make your own alert for them.

The WordPress plugin and the hosting script stay as they are.

## 1.9.2 - 2026-12-24

### Changed
- The alert *Many sign-up attempts* counts only attempts that were not blocked. Bots try all day on many websites, and an attempt that the server refused needs no attention.

### New
- Blocked sign-up attempts are kept as their own value: on the page of the website, in the history and the CSV file, and you can make your own alert for them.

## 1.9.1 - 2026-12-24

### New
- Every release has its files to download: the app (`sitewatchboard-app-*.zip`), the WordPress plugin (`sitewatchboard-connector.zip`, upload it in WordPress as it is), `compose.yaml` for a new installation, and checksums.

## 1.9.0 - 2026-12-24

WordPress plugin 1.1.0 belongs to this version. Please upload it again on your websites: the old one still works, but does not know the new values.

### New
- **The hosting sends reports.** A small script on the hosting sends disk use, visits, server errors, login attempts and WordPress details once a day. SiteWatchBoard needs no login to the hosting any more, and the script finds all websites of a cPanel account by itself. Accounts that are read over SSH keep working and can switch with one button. New ones cannot be added.
- The WordPress plugin finds changed plugin files, PHP files between the uploads, plugins that were abandoned or removed from wordpress.org, emails that could not be sent, logins, PHP errors that visitors can see, a website that is hidden from search engines, and the size of the website folder. There are new alerts for them. As always you can change them, or switch the measurements off.
- Websites with the plugin also get their visits and server errors when their hosting sends reports.
- The page of a website says when there is a new version of the plugin.

### Fixed
- A waiting WordPress security release was reported as a big release, so the alert *WordPress security update not installed* never came with the plugin. Over SSH it could name the wrong version.
- The plugin locked an address after 10 wrong tries instead of 20, and also after 20 right ones in a minute.
- The plugin no longer reports 0 when it could not find something out, for example when PHP writes no error log it can read. It also reads the error log of the admin pages.
- The hosting script reports the PHP version of the website, not the one of the command line.

## 1.8.2 - 2026-12-24

Corrections after a full security check. Please update if other people have a login on your dashboard, or if you read websites with the WordPress plugin or over SSH.

### Security
- A mail server that never stops talking is cut off after 60 seconds, at any point of the conversation, and cannot fill the memory. Before, a limited user could block the pages and other people's alerts with it.
- *Send test* runs once per person at a time and gives up after 20 seconds. Everybody's alerts are sent separately, so a slow address only holds up its owner.
- Every value a website sends from inside WordPress is checked. Before, a hacked website could send nonsense that broke the dashboard. Now such values are left out, and *No data from inside WordPress* names them.
- Logging out ends the session on the server, so a copied cookie stops working too. Other devices stay logged in.
- The build uses exact, fixed versions of all GitHub tools.

### Fixed
- Odd characters in a form and numbers that are too big are refused politely instead of showing an error page.

## 1.8.1 - 2026-12-24

### Changed
- The README says what the coffee button is for.

## 1.8.0 - 2026-12-24

### New
- The card *This monitor* shows how busy the server is: CPU (average of the last 5 minutes) and memory, and how much of both SiteWatchBoard uses itself.

## 1.7.0 - 2026-12-24

### New
- **Made for phones and tablets.** The menu folds into one button. A website is one short row that only shows what needs attention; tap it for everything else.
- Add the dashboard to the home screen of your phone and it opens like an app, with its own icon.

### Changed
- Buttons, switches and links are bigger on phones, and iPhones no longer zoom in when you tap a field.
- Charts have their own phone version with readable text. In wide tables the first column stays in place while you scroll sideways.

## 1.6.0 - 2026-12-24

### New
- **Choose what is measured**, for all websites or for one. What is switched off is not checked, not shown and causes no alerts.
- **Data page** for every website, server port and job: each single check with its response time, averages per hour, day and month, and all values of the daily health check. With a date filter, a chart and a CSV download.
- **Choose how long results are kept.** Single checks become averages per hour and per day. Old days become one average per month, which stays for good.

### Changed
- The two switches for PageSpeed and mail records are now part of the list of measurements. Your choices are kept.
- After the update, averages are made from the checks that are still stored.

## 1.5.0 - 2026-12-24

### New
- **Alerts** page for administrators: all alerts in one list, each with a severity (critical, warning or info), a limit and an on/off switch. An alert can apply to everything, one group or one website.
- Make your own alerts on more than 30 measurements, from response time to database size.
- New built-in alerts: repeated outages, slow answers, few security headers, missing SPF or DMARC, old PHP, slow first byte, very big homepage, low mobile speed, too many autoloaded options, and a hosting account that is almost full.
- **Notifications** page for everybody, also for limited users: your own ways to be alerted. Each one gets the severities you choose, and single alerts can be set to always or never. You only hear about websites you can see.

### Changed
- Critical turns a website red, a warning turns it amber, and information keeps it green. Information is folded away below the alerts.
- Messages now start with CRITICAL, WARNING, INFO or SOLVED instead of HEALTH. Webhooks also get a `severity`, and `event` is `solved` when a health problem is gone.
- Existing alert channels now belong to the first administrator. Other administrators add their own under Notifications.

### Security
- Addresses entered by limited users never reach the private network, even with `SWB_ALLOW_PRIVATE=1`.
- Emails go to exactly the address that was checked.

## 1.4.0 - 2026-12-24

### New
- Every group and section of the dashboard can be folded. Click its title. Your browser remembers it. A folded group still shows a coloured dot and how many of its websites have alarms or notices, and a website that is down always appears on the top.

## 1.3.0 - 2026-12-24

### New
- Alarms and notices can be acknowledged. They fold away, no longer colour the dashboard, and send no more reminders. A website that is down stays red until it works again.
- An acknowledged message returns when it gets worse, when it comes back after being solved, or when its time is over: 7 days for outages and alarms, 30 days for notices.
- New permission for limited users: acknowledge.

### Changed
- The top of the dashboard only shows what is down right now. Alarms and notices have their own place below the websites.
- An SSL certificate or domain name with less than 7 days left counts as a new alarm.

## 1.2.1 - 2026-12-24

### Fixed
- `import-kuma` now also brings over the days for which Uptime Kuma 2 only keeps totals. Before, only about the last day arrived.

### Changed
- README: set up HTTPS before the first start when the server can be reached from the internet, because Docker opens the port past the firewall.

## 1.2.0 - 2026-12-24

### New
- Several users. Administrators see and change everything. Limited users see only the websites and jobs you choose, so a website owner can follow their own site.
- Permissions for limited users: check now, pause and resume, edit name, interval and required text. Without them they can only look.
- Invitation links: people choose their own password. The link works once, for 7 days. The same kind of link replaces a lost password.
- Two-step login with an authenticator app and recovery codes. Administrators can require it for everybody.
- *Users* and *My login* pages. An administrator can log a person out on all devices.

### Changed
- The password form moved from *Settings* to *My login*.
- A session ends 30 days after the login, also when the dashboard stays open.
- `reset-password` accepts a user name and also turns off two-step login of that user.

### Security
- A successful login no longer clears the count of wrong logins from the same address.

## 1.1.0 - 2026-12-24

### New
- `import-kuma` brings over websites, ports, push monitors, folders and history from Uptime Kuma.

### Changed
- README: how to put the app behind your own Caddy and behind Cloudflare.
- The more urgent of SSL and domain expiry is shown first.

## 1.0.0 - 2026-12-24

First version: uptime, response time, daily health check, WordPress plugin, cPanel over SSH, backup and job reports, alerts by ntfy, email and webhook.
