# Security

Please report security problems privately: open the *Security* tab of this repository and choose *Report a vulnerability*. Do not open a public issue. Help is best effort, and security reports come first.

Only the newest version gets fixes.

## How it protects you

- The first login needs a code from the server log, so a stranger cannot claim a new installation.
- Passwords are stored as scrypt hashes. Ten wrong logins block an address for 15 minutes.
- Two-step login (TOTP) is available for everybody and can be required. A code works once. Ten wrong codes block that person's second step for 15 minutes, from any address.
- Limited users are refused every page that is not on a short list, and every website that was not shared with them.
- Rights are read from the database on every request, so a change or a deleted user counts at once.
- Invitation links are stored as a hash, work once and expire after 7 days.
- Logging out ends the session on the server. A copy of the cookie is worthless after that.
- Every value a website, a hosting account or a job sends is checked before it is stored or shown, so a hacked website cannot break the dashboard.
- Alerts have a time limit and are sent separately for each person, so nobody can hold up the others.
- Every form carries a token against requests from other websites. Pages run no scripts except one local file.
- Addresses in private networks are refused, also after a redirect, unless you allow them.
- The container runs without root rights, on a read-only file system.

## What to keep in mind

- Use HTTPS when the dashboard can be reached from the internet.
- The `data` volume holds plugin secrets, the keys of the two-step login, alert passwords and the SSH key in readable form. Protect it and its backups.
- A plugin secret only allows reading health information of one website.
- The SSH key opens a normal shell on the hosting account, unless you limit it there. The plugin needs no such access.
