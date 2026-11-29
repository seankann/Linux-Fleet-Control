# fleetctl

A small web console for running update commands on your servers over Tailscale.

- **Control server:** Rocky Linux. It runs the web UI and connects out over SSH.
- **Managed servers:** any common Linux distro (Debian/Ubuntu, Rocky/RHEL/Alma/Fedora, openSUSE/SLES). They need only an SSH user and a key, with no agent installed. The built-in update commands use `apt`, so they're for Debian/Ubuntu servers.
- The UI listens only on the control server's Tailscale IP. Tailscale handles encryption and who can reach it. A sign-in page with named user accounts protects the UI itself.

## 1. Install on the Rocky control server

The control server must already be on your tailnet (`tailscale up`).

```bash
# copy this folder to the Rocky box (scp/git), then:
cd fleetctl
sudo bash install-rocky.sh
```

The script prints the URL (`http://<tailscale-ip>`), an admin password, and the public key that goes on each managed server.

## 2. Onboard each managed server

The server must already be on your tailnet. The easiest way is the **Servers** tab: it shows a snippet with the control server's key filled in, which you paste into the new server's terminal as root. Or copy `bootstrap-linux.sh` to it and run:

```bash
sudo bash bootstrap-linux.sh 'ssh-ed25519 AAAA...fleetctl@yourbox'
```

Either way works on Debian/Ubuntu, Rocky/RHEL/Alma/Fedora and openSUSE/SLES. It creates a `fleetctl` user that logs in with the key only and has passwordless sudo.

Next, open the **Servers** tab in the UI. Add the server using its Tailscale IP or MagicDNS name, with user `fleetctl`, then click **Test**. The test:
- trusts the server's SSH host key (trust-on-first-use). Any later key change is refused until you click **Reset key**.
- checks that sudo works and records the OS version.

Give servers **tags** such as `pbx` or `client-acme`. On the Run tab, clicking a tag selects every server that has it.

## 3. Run updates

On the **Run** tab:
1. Pick the target servers.
2. Pick a saved command, or type any bash.
3. Click **Run**.

Output streams live for each server. Up to 10 servers run in parallel, and you can change that with `FLEETCTL_PARALLEL`. Every run is saved under **History**.

Built-in commands (edit them on the **Commands** tab):

| Command | What it does |
|---|---|
| Check: active calls | FreeSWITCH call and registration counts |
| Check: pending updates / reboot required | Lists upgradable packages and flags any pending reboot |
| apt: update & upgrade | Non-interactive upgrade that keeps existing config files. **Stops if calls are active.** |
| FusionPBX: upgrade | `git pull` + `upgrade.php` in /var/www/fusionpbx. **Stops if calls are active.** |
| Versions | FreeSWITCH version and FusionPBX / FS PBX git revision |
| Health | Uptime, disk and memory |
| Reboot (in 1 minute) | `shutdown -r +1` |

Every script runs with `DEBIAN_FRONTEND=noninteractive` and `NEEDRESTART_MODE=l`. The second setting means apt only *lists* services that need a restart, so it won't restart FreeSWITCH in the middle of calls.

## Operations

```bash
systemctl status fleetctl
journalctl -u fleetctl -f
sudo nano /etc/fleetctl.env && sudo systemctl restart fleetctl   # change port / parallelism / session length
```

- fleetctl is installed in `/var/www/html/fleetctrl`. Data (SQLite database and SSH key) is in `/var/www/html/fleetctrl/data`. Back up this folder.
- The folder is readable only by the `fleetctl` user, so a web server running on the same machine can't serve the key or database. Don't loosen those permissions.
- To upgrade fleetctl, copy the new files over and run `install-rocky.sh` again. Your settings and data are kept. An older install in `/opt/fleetctl` has its data copied to the new location automatically. Once the new install works, you can delete `/opt/fleetctl`.

## Users and sign-in

- Sign in at `http://<tailscale-ip>`. The first account is created from `FLEETCTL_USER` / `FLEETCTL_PASSWORD` in `/etc/fleetctl.env` the first time the service starts. After that the env password is no longer used, so change your password in the UI (avatar menu > **Change password**).
- Add, remove and reset other accounts on the **Users** page. Every user has full access.
- **Invite by email** sends someone a link to pick their own username and password. The link works once and expires after 72 hours. They need to be on the tailnet to open it. If email isn't set up, or sending fails, the page shows the link so you can send it yourself. Pending invites can be resent (which makes the old link stop working) or revoked.
- Sessions last 12 hours and are extended while you're active. Set `FLEETCTL_SESSION_HOURS` to change that. Changing a password signs that user out everywhere else.
- After 5 failed sign-ins from one address within 5 minutes, further attempts are refused for a few minutes.
- History records which user ran each job.
- **Locked out?** On the command server, stop the service, delete the users so the env account is recreated, and start it again:
  ```bash
  sudo systemctl stop fleetctl
  sudo /var/www/html/fleetctrl/venv/bin/python -c "import sqlite3; c=sqlite3.connect('/var/www/html/fleetctrl/data/fleetctl.db'); c.executescript('DELETE FROM sessions; DELETE FROM users;')"
  sudo systemctl start fleetctl     # recreates the user from /etc/fleetctl.env
  ```

## Email and alerts

Set up email on the **Settings** page. Enter your SMTP server, port, encryption (STARTTLS, SSL/TLS or none), login and From address, then click **Save & send test** to check it works. Invites and alerts both use these settings.

Alerts go to the addresses under **Send alerts to**. You can turn each kind on or off:
- **A server goes offline.** fleetctl pings every server once a minute (`FLEETCTL_PING_INTERVAL`). An alert is sent after a set number of missed checks in a row (2 by default), so one dropped ping doesn't send an email. You get one email per outage, and servers that go down at the same time share one email.
- **A server comes back online**, after it was reported offline.
- **A job fails** on any server. The email includes the end of the failed servers' output.

Set **fleetctl address** to this server's Tailscale address, such as `http://100.x.y.z`. It's used for links in invites and alerts.

The SMTP password is stored in the database, in the `data` folder that only the `fleetctl` user can read. It's never sent back to the browser.

## Security notes

- Whoever can log into this UI has root on every managed server, so keep the password strong.
- Tighten Tailscale ACLs so only your devices can reach port 80 on the control box, and only the control box can reach port 22 on the managed servers.
- For stricter access, swap the `NOPASSWD:ALL` sudoers line for a list of specific commands. Your saved scripts then have to stay within that list.
