# fleetctl

A small web console for running update commands on your servers over Tailscale.

- **Control server:** Rocky Linux 9 or 10. It runs the web UI and connects out to the managed servers over SSH.
- **Managed servers:** any common Linux distro (Debian/Ubuntu, Rocky/RHEL/Alma/Fedora, openSUSE/SLES). They need only an SSH user and a key, with no agent installed. The built-in update commands use `apt`, so they're for Debian/Ubuntu servers.
- By default the UI is reachable only on the control server's Tailscale IP. It can also be put on the internet over HTTPS, with a Let's Encrypt certificate that renews itself (see [Public web access](#public-web-access)). Either way, the control server reaches the managed servers only over Tailscale.
- Sign-in uses named user accounts, a password and a code from an authenticator app (two-factor sign-in, required for everyone).

## 1. Deploy the control server

### Before you start

- A Rocky Linux 9 or 10 server, with root access.
- Tailscale installed and connected on it (`tailscale up`). Check with `tailscale ip -4`, which should print a `100.x.y.z` address.
- Port 80 free on it. The installer stops and tells you if another program, such as Apache, is using it.
- An authenticator app on your phone for the first sign-in.

### Install

```bash
git clone https://github.com/seankann/Linux-Fleet-Control.git
cd Linux-Fleet-Control
sudo bash install-rocky.sh
```

When it finishes, the installer prints three things:
- the address of the UI, `http://<tailscale-ip>`
- the first admin password
- the control server's public SSH key, which goes on each managed server (the Servers page shows it too)

### What the installer sets up

| What | Where |
|---|---|
| The app (Python, in its own virtualenv) | `/var/www/html/fleetctrl` |
| Database, SSH key and other data | `/var/www/html/fleetctrl/data`, readable only by the `fleetctl` user |
| Settings | `/etc/fleetctl.env` |
| The `fleetctl` system service, running as the unprivileged `fleetctl` user | `fleetctl.service` |
| The root helper that sets up public HTTPS, and the watcher that runs it | `/usr/local/libexec/fleetctl-webaccess`, `fleetctl-webaccess.path` |
| Firewall: the UI (port 80) is opened on the Tailscale interface only | firewalld zone `tailscale` |

It also generates the SSH key that fleetctl uses to log in to the managed servers, and sets the SELinux labels the service needs. Running it again is safe: your data, users and settings are kept.

### First sign-in

1. Open `http://<tailscale-ip>` from a device on your tailnet.
2. Sign in as `admin` with the password the installer printed.
3. Scan the QR code with your authenticator app, then enter the 6-digit code it shows. This sets up two-factor sign-in, which every account needs.
4. Change the password: avatar menu (top right) > **Change password**.
5. Optional: set up email under **Settings > SMTP**, alerts under **Settings > Alerts**, and other people's accounts under **Settings > Users**.

### Installer options

| Command | What it does |
|---|---|
| `sudo bash install-rocky.sh` | Install or upgrade. Keeps the current web access mode. |
| `sudo bash install-rocky.sh --domain fleet.example.com` | Also make the UI public at `https://fleet.example.com` (see [Public web access](#public-web-access)). |
| `... --domain fleet.example.com --email you@example.com` | The same, and give Let's Encrypt an email address for expiry and problem notices. Optional. |
| `sudo bash install-rocky.sh --no-domain` | Go back to Tailscale only. |

The domain and email are saved in `/etc/fleetctl.env`, so later runs keep them without the flags.

### Upgrade

```bash
cd Linux-Fleet-Control
git pull
sudo bash install-rocky.sh
```

The service restarts during the upgrade, so wait until no jobs are running. Back up `/var/www/html/fleetctrl/data` and `/etc/fleetctl.env` first if you want a copy to roll back to.

An older install in `/opt/fleetctl` has its data copied to the new location automatically. Once the new install works, you can delete `/opt/fleetctl`.

### Public web access

To also reach the UI from the internet at `https://<your domain>`:

1. Create a DNS A record for the domain that points at your public IP.
2. On your router, forward TCP ports 80 and 443 to the control server.
3. In fleetctl, open **Settings > Let's Encrypt**. Choose **Public**, enter the domain and, if you want, an email address for Let's Encrypt (it's used only for expiry and problem notices), then click **Apply**. **Check DNS** shows what the domain resolves to before you apply. Or use `install-rocky.sh --domain` from the command line.
4. Once it shows **Public**, click **Use https://… in invite and alert links**, so emails link to the public address.

This puts nginx in front of fleetctl, gets the certificate, and turns on automatic renewal (`certbot-renew.timer`), with nginx reloading after each renewal. The Let's Encrypt page shows progress, the certificate's expiry date and a log of the last change. fleetctl restarts while the change is applied, so it isn't allowed while jobs are running.

- If DNS or port forwarding isn't ready yet, the page (or installer) says so and keeps going. The UI still works over Tailscale, and you can click **Apply** again once those are in place.
- From the internet, the UI is HTTPS only: plain HTTP requests are sent to HTTPS. From Tailscale addresses, `http://<tailscale-ip>` keeps working, because Tailscale already encrypts that traffic.
- To go back to Tailscale only, choose **Tailscale only** under **Settings > Let's Encrypt**, or run `sudo bash install-rocky.sh --no-domain`.

How the page makes these changes: fleetctl doesn't run as root, so it can't change nginx, certbot or the firewall itself. It leaves a small request (just the domain and email) in its data folder. A root systemd watcher (`fleetctl-webaccess.path`) checks the values and applies them with `/usr/local/libexec/fleetctl-webaccess`, a root-owned script that fleetctl can't modify.

## 2. Add a managed server

The new server must already be on your tailnet (Tailscale installed and `tailscale up`). The control server only ever connects to it over Tailscale.

### From the Servers page (recommended)

The **Onboarding a new Linux server** panel at the bottom of the **Servers** page walks through it:

1. On the new server, run `tailscale ip -4`, and enter that address in the panel.
2. Click **Copy**, then paste the snippet into the new server's terminal as root. It already contains the control server's public key. It works on Debian/Ubuntu, Rocky/RHEL/Alma/Fedora and openSUSE/SLES, and it:
   - installs `sudo` if it's missing
   - creates a `fleetctl` user that can log in only with the control server's key (password login is locked)
   - gives that user passwordless sudo
   - fixes the SELinux labels on its `.ssh` folder, on Rocky/RHEL

   It's finished when the last line starts with `uid=…(fleetctl)`.
3. Click **Add server with this address**. Give it a name and, if you like, tags such as `pbx` or `client-acme`, then click **Save**. Leave the SSH user as `fleetctl`.
4. Click **Test** on its row. Expect *"connected … passwordless sudo OK"*. The test:
   - trusts the server's SSH host key (trust on first use). Any later key change is refused until you click **Reset host key** in the row's menu, which is what you'd do after rebuilding a server.
   - checks that sudo works, and records the OS version.

The **Status** column then shows **Online** or **Offline**. The control server pings every server once a minute; if a firewall blocks ping, an answering SSH port also counts as online. Hover over the badge for details.

### From the command line instead

Copy `bootstrap-linux.sh` from this repository to the new server and run it as root, with the control server's public key (shown at the bottom of the Servers page, under **This control server's public key**):

```bash
sudo bash bootstrap-linux.sh 'ssh-ed25519 AAAA... fleetctl@command-server'
```

It does the same as the snippet. Then add the server and click **Test** as in steps 3 and 4 above.

### Tags

On the **Run** page, clicking a tag selects every server that has it. Edit a server (row menu > **Edit**) to change its name, tags, notes, address, SSH user or port. Changing the address makes it trust the host key again at the next **Test**.

## 3. Run updates

On the **Run** page:
1. Pick the target servers.
2. Pick a saved command, or type any bash.
3. Click **Run**.

Output streams live for each server. Up to 10 servers run in parallel, and you can change that with `FLEETCTL_PARALLEL`. Every run is saved under **History**.

Built-in commands (edit them on the **Commands** page):

| Command | What it does |
|---|---|
| Check: active calls | FreeSWITCH call and registration counts |
| Check: pending updates / reboot required | Lists upgradable packages and flags any pending reboot |
| apt: update & upgrade | Non-interactive upgrade that keeps existing config files. **Stops if calls are active.** |
| FusionPBX: upgrade | `git pull` + `upgrade.php` in /var/www/fusionpbx. **Stops if calls are active.** |
| FS PBX: update | `git pull`, `app:update` and migrations in /var/www/fspbx (single server, not replicated pairs). **Stops if calls are active.** |
| Versions | FreeSWITCH version and FusionPBX / FS PBX git revision |
| Health | Uptime, disk and memory |
| Reboot (in 1 minute) | `shutdown -r +1` |

Every script runs with `DEBIAN_FRONTEND=noninteractive` and `NEEDRESTART_MODE=l`. The second setting means apt only *lists* services that need a restart, so it won't restart FreeSWITCH in the middle of calls.

## Operations

```bash
systemctl status fleetctl
journalctl -u fleetctl -f
sudo nano /etc/fleetctl.env && sudo systemctl restart fleetctl   # parallelism, session length, ping interval
```

| Setting in `/etc/fleetctl.env` | Default | Meaning |
|---|---|---|
| `FLEETCTL_PARALLEL` | 10 | How many servers a job runs on at once |
| `FLEETCTL_SESSION_HOURS` | 12 | How long a sign-in lasts (extended while you're active) |
| `FLEETCTL_PING_INTERVAL` | 60 | Seconds between online checks |
| `FLEETCTL_BIND`, `FLEETCTL_PORT` | set by the installer | Where fleetctl listens. Don't change these by hand: they follow the web access mode. |
| `FLEETCTL_DOMAIN`, `FLEETCTL_LE_EMAIL` | empty | Public web access. Change them from **Settings > Let's Encrypt** or with the installer. |

- Back up `/var/www/html/fleetctrl/data` (the database and the SSH key) and `/etc/fleetctl.env`.
- The install folder is readable only by the `fleetctl` user, so a web server on the same machine can't serve the key or database. Don't loosen those permissions.

## Users and sign-in

- Sign in at `http://<tailscale-ip>` (or `https://<your domain>`). The first account is created from `FLEETCTL_USER` / `FLEETCTL_PASSWORD` in `/etc/fleetctl.env` the first time the service starts. After that the env password is no longer used, so change your password in the UI (avatar menu > **Change password**).
- **Two-factor sign-in is required.** The first time each person signs in, they scan a QR code with an authenticator app (Microsoft Authenticator, Google Authenticator, 1Password, Authy and so on). After that, every sign-in asks for the 6-digit code from the app. If someone loses their phone, another user clicks **Reset 2FA** under **Settings > Users**, and they set it up again at their next sign-in.
- Add, remove and reset other accounts under **Settings > Users**. Every user has full access.
- **Invite by email** sends someone a link to pick their own username and password, after which they sign in and set up two-factor. The link works once and expires after 72 hours. Unless web access is public, they need to be on the tailnet to open it. If email isn't set up, or sending fails, the page shows the link so you can send it yourself. Pending invites can be resent (which makes the old link stop working) or revoked.
- Sessions last 12 hours and are extended while you're active. Changing a password signs that user out everywhere else.
- After 5 failed sign-ins from one address within 5 minutes, further attempts are refused for a few minutes.
- History records which user ran each job.
- **Locked out?** On the control server, stop the service, delete the users so the env account is recreated, and start it again:
  ```bash
  sudo systemctl stop fleetctl
  sudo /var/www/html/fleetctrl/venv/bin/python -c "import sqlite3; c=sqlite3.connect('/var/www/html/fleetctrl/data/fleetctl.db'); c.executescript('DELETE FROM sessions; DELETE FROM users;')"
  sudo systemctl start fleetctl     # recreates the user from /etc/fleetctl.env
  ```
- **Lost your phone, and there's nobody else to reset your two-factor?** On the control server, clear it for your user (replace `admin` with your username). You'll scan a new QR code at your next sign-in:
  ```bash
  sudo /var/www/html/fleetctrl/venv/bin/python -c "import sqlite3; c=sqlite3.connect('/var/www/html/fleetctrl/data/fleetctl.db'); c.execute(\"UPDATE users SET totp_secret=NULL, totp_enabled=0, totp_last=NULL WHERE username='admin'\"); c.commit()"
  ```

## Email and alerts

Set up email under **Settings > SMTP**. Enter your SMTP server, port, encryption (STARTTLS, SSL/TLS or none), login and From address, then click **Save & send test** to check it works. Invites and alerts both use these settings.

Under **Settings > Alerts**, alerts go to the addresses in **Send alerts to**. You can turn each kind on or off:
- **A server goes offline.** An alert is sent after a set number of missed checks in a row (2 by default, about 2 minutes), so one dropped ping doesn't send an email. You get one email per outage, and servers that go down at the same time share one email.
- **A server comes back online**, after it was reported offline.
- **A job fails** on any server. The email includes the end of the failed servers' output.

Links in invite and alert emails use **Address used in links**, under **Settings > Let's Encrypt**. Set it to the public `https://` address if web access is public, otherwise to this server's Tailscale address, such as `http://100.x.y.z`.

The SMTP password is stored in the database, in the `data` folder that only the `fleetctl` user can read. It's never sent back to the browser.

## Security notes

- Whoever can sign in to this UI has root on every managed server, so keep passwords strong and only add people who should have that.
- Tighten Tailscale ACLs so only your devices can reach port 80 on the control server, and only the control server can reach port 22 on the managed servers.
- With public web access on, the sign-in page is reachable by anyone on the internet. It's protected by the password, the two-factor code, and limits on failed attempts both per address (in fleetctl) and per second (in nginx). nginx refuses HTTPS for any name other than your domain, so scanners hitting the bare IP get nothing.
- For stricter access, swap the `NOPASSWD:ALL` sudoers line for a list of specific commands. Your saved scripts then have to stay within that list.

## License

Apache License 2.0. See [LICENSE](LICENSE).
