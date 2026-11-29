# Linux Fleet Control (fleetctl)

A web console for running update and maintenance commands on a fleet of Linux servers, all at once, over Tailscale.

You pick servers, pick a command (or type any bash), and fleetctl runs it on all of them over SSH, streaming each server's output live. It also watches whether each server is up, emails alerts, and keeps a history of every job.

- **Control server:** one Rocky Linux 9 or 10 machine runs fleetctl.
- **Managed servers:** any common Linux distro (Debian/Ubuntu, Rocky/RHEL/Alma/Fedora, openSUSE/SLES). Nothing is installed on them except a `fleetctl` user with an SSH key.
- **Built-in commands** are aimed at Debian/Ubuntu phone systems (FreeSWITCH, FusionPBX, FS PBX), but any bash works.

## How it works

```
                       Tailscale (tailnet)
  Your browser  ───────────────────────────────▶  Control server (Rocky)
  (on the tailnet)    http://<tailscale-ip>        fleetctl web UI
                                                        │
  Your browser  ── internet ──▶ router ──▶ nginx ───────┘   (only if public web
  (anywhere)     https://your.domain    Let's Encrypt       access is turned on)
                                                        │
                                                        │ SSH, over Tailscale only
                                                        ▼
                                            Managed servers (user "fleetctl",
                                            key login, passwordless sudo)
```

- fleetctl runs as an unprivileged `fleetctl` user, as a systemd service.
- It reaches managed servers **only over Tailscale**, using its own SSH key. Each server's host key is trusted the first time you test it, and any later change is refused.
- The UI is **Tailscale only** by default. It can also be made **public over HTTPS**, with nginx in front and a Let's Encrypt certificate that renews itself. Tailscale access keeps working either way.
- Everyone signs in with a username, a password and a **two-factor code** from an authenticator app.
- Data (servers, commands, job history, users, settings) is kept in a SQLite database on the control server.

## 1. Deploy the control server

### Requirements

- A Rocky Linux 9 or 10 server with root access.
- Tailscale installed and connected (`tailscale up`). `tailscale ip -4` should print a `100.x.y.z` address.
- Port 80 free. The installer stops and says so if another program, such as Apache, is using it.
- An authenticator app on your phone (Microsoft Authenticator, Google Authenticator, 1Password, Authy and so on) for the first sign-in.

### Install

```bash
git clone https://github.com/seankann/Linux-Fleet-Control.git
cd Linux-Fleet-Control
sudo bash install-rocky.sh
```

When it finishes, the installer prints:
- the address of the UI: `http://<tailscale-ip>`
- the first admin password
- the control server's public SSH key (the Servers page shows it too, so you don't need to copy it now)

### What gets installed

| What | Where |
|---|---|
| The app (Python, in its own virtualenv) | `/var/www/html/fleetctrl` |
| Database and the SSH key fleetctl logs in with | `/var/www/html/fleetctrl/data` (readable only by the `fleetctl` user) |
| Settings | `/etc/fleetctl.env` |
| The web UI service | `fleetctl.service` |
| Root helper for public HTTPS, and the watcher that runs it | `/usr/local/libexec/fleetctl-webaccess`, `fleetctl-webaccess.path` |
| Firewall: the UI is opened on the Tailscale interface only | firewalld zone `tailscale` |

The installer also sets the SELinux labels the service needs. It's safe to run again: your data, users and settings are kept.

### First sign-in

1. From a device on your tailnet, open `http://<tailscale-ip>`.
2. Sign in as `admin` with the password the installer printed.
3. Scan the QR code with your authenticator app and enter the 6-digit code it shows. This turns on two-factor sign-in, which every account needs.
4. Change the password: avatar menu (top right) > **Change password**.
5. Set up what you need under **Settings**: **SMTP** for email, **Alerts**, **Users** to add or invite other people, and **Let's Encrypt** to make the UI public.

### Installer options

| Command | What it does |
|---|---|
| `sudo bash install-rocky.sh` | Install or upgrade. Keeps the current web access mode. |
| `sudo bash install-rocky.sh --domain fleet.example.com` | Also make the UI public at `https://fleet.example.com`. The same as **Settings > Let's Encrypt**. |
| `... --domain fleet.example.com --email you@example.com` | The same, with an email for Let's Encrypt's expiry and problem notices. Optional. |
| `sudo bash install-rocky.sh --no-domain` | Back to Tailscale only. |

## 2. Add managed servers

Each managed server needs Tailscale installed and connected first.

### From the Servers page

The **Onboarding a new Linux server** panel at the bottom of **Servers** walks you through it:

1. **Address.** On the new server, run `tailscale ip -4` and enter the address in the panel.
2. **Set it up once.** Click **Copy** and paste the snippet into the new server's terminal as root. The control server's key is already filled in. The snippet:
   - installs `sudo` if it's missing (with apt, dnf, yum or zypper)
   - creates a `fleetctl` user that can log in only with the control server's key (password login is locked)
   - gives that user passwordless sudo
   - fixes SELinux labels on its `.ssh` folder, on Rocky/RHEL

   It has worked when the last line starts with `uid=…(fleetctl)`.
3. **Add it.** Click **Add server with this address**, give it a name and, if you like, tags such as `pbx` or `client-acme`, and click **Save**. Leave the SSH user as `fleetctl`.
4. **Test it.** Click **Test** on its row. You should see *"connected … passwordless sudo OK"*. The first test trusts the server's SSH host key and records its OS version.

Within a few seconds, the **Status** column shows **Online**.

### Without the UI

Copy `bootstrap-linux.sh` from this repository to the new server and run it as root with the control server's public key (shown under **This control server's public key** on the Servers page):

```bash
sudo bash bootstrap-linux.sh 'ssh-ed25519 AAAA... fleetctl@command-server'
```

It does the same as the snippet. Then add the server and click **Test** as above.

### Managing servers

Use the menu on each row of the Servers page:
- **Edit:** change the name, tags, notes, address, SSH user or port. A new address means the host key is trusted again at the next **Test**.
- **Reset host key:** after you rebuild a server, its SSH host key changes and fleetctl refuses to connect. Reset it, then click **Test**.
- **Delete:** remove the server from fleetctl. This doesn't touch the server itself. To remove access there too, delete the `fleetctl` user and `/etc/sudoers.d/fleetctl`.

## 3. Day-to-day use

### Run

1. **Pick targets.** Tick servers, filter by name, or click **All**, **None** or a tag to select every server with that tag.
2. **Pick a command.** Choose a saved command, or type bash in the **Script** box. Editing the script only changes this run, not the saved command.
3. Choose whether it runs as root (**Run as root (sudo)**, on by default) and set the timeout.
4. Click **Run on selected**, then confirm.

Each server's output streams live. Up to 10 servers run at once (`FLEETCTL_PARALLEL`). Scripts run with no terminal attached, so anything that asks a question gets no answer: use flags like `-y` or `--no-interaction`.

### Commands

Saved commands live on the **Commands** page, where you can add, edit and delete them. These are the built-in ones, added on first install:

| Command | What it does |
|---|---|
| Check: active calls | FreeSWITCH call and registration counts |
| Check: pending updates / reboot required | Lists upgradable packages and flags a pending reboot (apt) |
| apt: update & upgrade | Non-interactive upgrade that keeps existing config files. **Stops if calls are active.** |
| FusionPBX: upgrade | `git pull` and `upgrade.php` in /var/www/fusionpbx. **Stops if calls are active.** |
| FS PBX: update | `git pull`, `app:update` and migrations in /var/www/fspbx (single servers, not replicated pairs). **Stops if calls are active.** |
| Versions: FreeSWITCH / FusionPBX | FreeSWITCH version and FusionPBX / FS PBX git revision |
| Health: uptime / disk / memory | Uptime, disk and memory |
| Reboot (in 1 minute) | `shutdown -r +1` |

Every script runs with `DEBIAN_FRONTEND=noninteractive` and `NEEDRESTART_MODE=l`, so apt only *lists* services that need a restart and won't restart FreeSWITCH in the middle of calls. The apt-based commands won't work on Rocky/RHEL or SUSE servers. Add your own `dnf` or `zypper` commands for those.

### History

**History** lists every job: who ran it, when, how long it took, and how many servers succeeded. Click a job to see each server's full output. A job that was running when fleetctl restarted is marked **interrupted**.

### Server status

fleetctl pings every server once a minute (`FLEETCTL_PING_INTERVAL`) and shows **Online** or **Offline** in the Servers table, with how long a server has been offline. If a firewall blocks ping, an answering SSH port also counts as online. Hover over a badge for the reply time and when it was last checked.

## 4. Settings

### Users

Under **Settings > Users**. Every user has full access, which means root on every managed server, so only add people who should have that.

- **Invite by email:** the person gets a link to pick their own username and password, then signs in and sets up two-factor. The link works once and expires after 72 hours. If email isn't set up, or sending fails, the page shows the link so you can send it yourself. Pending invites can be resent (the old link stops working) or revoked.
- **Add user:** create an account with a password yourself. They set up two-factor at their first sign-in.
- **Set password**, **Reset 2FA** (for a lost or replaced phone) and **Delete** are on each user's row.

### SMTP

Under **Settings > SMTP**. Enter the mail server, port, encryption (STARTTLS, SSL/TLS or none), login and From address, then click **Save & send test**. Invites and alerts both use these settings. The password is stored in the database and is never sent back to the browser. Leave the field blank to keep the saved one.

### Alerts

Under **Settings > Alerts**, enter who gets alert emails and choose which alerts to send:
- **A server goes offline**, after a set number of missed checks in a row (2 by default, about 2 minutes), so one dropped ping doesn't send an email. You get one email per outage, and servers that go down together share one email.
- **A server comes back online**, after it was reported offline.
- **A job fails** on any server. The email includes the end of each failed server's output and a link to History.

### Let's Encrypt (public web access)

Under **Settings > Let's Encrypt** you choose who can reach the UI.

**Tailscale only** is the default. The UI is at `http://<tailscale-ip>`, for devices on your tailnet only.

**Public, with a Let's Encrypt certificate** also makes it reachable from anywhere at `https://<your domain>`:

1. Create a DNS **A record** for the domain pointing at your public IP. **Check DNS** shows what it resolves to now.
2. On your router, forward TCP ports **80** and **443** to the control server. Let's Encrypt checks the domain over port 80, and renewals use it too.
3. Enter the domain and, if you want, an email address for Let's Encrypt, then click **Apply**.
4. Once it shows **Public**, click **Use https://… in invite and alert links**.

The page shows progress while it works, then the certificate's expiry date and a log of the last change.
- **Renewal:** automatic (`certbot-renew.timer`, about 30 days before expiry), and nginx reloads after each one.
- **Not ready yet:** if DNS or port forwarding isn't ready, it says so and waits. Click **Apply** again once they are.
- **Restarts:** fleetctl restarts when you switch modes, so it won't switch while jobs are running.
- **Plain HTTP:** from the internet, the UI is HTTPS only, and plain HTTP is sent to HTTPS. From Tailscale addresses, `http://<tailscale-ip>` keeps working, because Tailscale already encrypts that traffic.

**Address used in links**, on the same page, is the fleetctl address put in invite and alert emails.

How the page can do this without running as root: fleetctl leaves a small request (just the domain and email) in its data folder. A root systemd watcher (`fleetctl-webaccess.path`) checks both values and applies them with `/usr/local/libexec/fleetctl-webaccess`, a root-owned script fleetctl can't modify.

## 5. Running it

### Services and logs

```bash
systemctl status fleetctl                        # the web UI
journalctl -u fleetctl -f                        # its log
cat /var/lib/fleetctl-webaccess/last-run.log     # last web access (HTTPS) change
systemctl status nginx certbot-renew.timer       # only when web access is public
```

### Settings file

Change these in `/etc/fleetctl.env`, then run `sudo systemctl restart fleetctl`:

| Setting | Default | Meaning |
|---|---|---|
| `FLEETCTL_PARALLEL` | 10 | How many servers a job runs on at once |
| `FLEETCTL_SESSION_HOURS` | 12 | How long a sign-in lasts (extended while you're active) |
| `FLEETCTL_PING_INTERVAL` | 60 | Seconds between online checks |
| `FLEETCTL_BIND`, `FLEETCTL_PORT` | set automatically | Where fleetctl listens. They follow the web access mode, so don't change them by hand. |
| `FLEETCTL_DOMAIN`, `FLEETCTL_LE_EMAIL` | empty | Public web access. Change them from **Settings > Let's Encrypt** or with the installer. |
| `FLEETCTL_USER`, `FLEETCTL_PASSWORD` | set at install | Only used to create the first account, when there are no users |

### Upgrade

```bash
cd Linux-Fleet-Control
git pull
sudo bash install-rocky.sh
```

Wait until no jobs are running, because the service restarts. Your data, users and settings are kept. An older install in `/opt/fleetctl` has its data copied to the new location automatically, and you can delete `/opt/fleetctl` afterwards.

### Backups

Back up `/var/www/html/fleetctrl/data` (the database and fleetctl's SSH key) and `/etc/fleetctl.env`. Without the SSH key, every managed server would need the new key added. Keep the folder's permissions as they are: only the `fleetctl` user can read it, so a web server can never serve the key or database.

### Troubleshooting

- **A server shows Offline:** check that it's on the tailnet (`tailscale status` on the control server).
- **Test fails with "Login refused":** the setup snippet didn't run, or ran with an old key. Run it again on the server.
- **Test fails with "Host key CHANGED":** the server was rebuilt, or something is impersonating it. If it was rebuilt, use **Reset host key**, then **Test**.
- **Locked out of every account:** on the control server, delete all users so the first account is recreated from `/etc/fleetctl.env`:
  ```bash
  sudo systemctl stop fleetctl
  sudo /var/www/html/fleetctrl/venv/bin/python -c "import sqlite3; c=sqlite3.connect('/var/www/html/fleetctrl/data/fleetctl.db'); c.executescript('DELETE FROM sessions; DELETE FROM users;')"
  sudo systemctl start fleetctl
  ```
- **Lost your phone, and nobody else can reset your two-factor:** clear it on the control server (replace `admin` with your username). You'll scan a new QR code at your next sign-in:
  ```bash
  sudo /var/www/html/fleetctrl/venv/bin/python -c "import sqlite3; c=sqlite3.connect('/var/www/html/fleetctrl/data/fleetctl.db'); c.execute(\"UPDATE users SET totp_secret=NULL, totp_enabled=0, totp_last=NULL WHERE username='admin'\"); c.commit()"
  ```
- **Let's Encrypt says it can't reach the server:** check the DNS record points at your public IP and the router forwards ports 80 and 443 to the control server, then click **Apply** again.

## Security

- **Access means root.** Anyone who can sign in has root on every managed server. Keep accounts to people who need them, and remove accounts when people leave.
- **Sign-in protection:**
  - a password and a two-factor code, for everyone
  - after 5 failed attempts from one address in 5 minutes, that address is refused for a few minutes
  - with public access on, nginx also limits how fast sign-in attempts can be made
- **Sessions:** a random token in an HttpOnly, SameSite=Strict cookie. Only its hash is stored. Requests coming from other websites are refused.
- **Public access:** HTTPS only, with HSTS. nginx refuses HTTPS for any name other than your domain, so scanners hitting the bare IP get nothing.
- **Managed servers** are reached only over Tailscale, with key login and a pinned host key. Tighten your Tailscale ACLs so only your devices can reach the control server's UI, and only the control server can reach port 22 on the managed servers.
- **Stricter sudo:** for tighter control, replace the `NOPASSWD:ALL` sudoers line on managed servers with a list of specific commands. Your saved commands then have to stay within that list.

## License

Apache License 2.0. See [LICENSE](LICENSE).
