# Moving DevOps Agent to a home PC (Windows + WSL)

Owner decision, 2026-12-04: run devopsagent.io from a Windows PC at home instead of the
EC2 server (`i-09af962714b13f9bc`, t3.medium), to cut costs while there is no revenue.
The scripts are in `deploy/home/`.

How it works once moved:

- The app runs in **WSL** (Ubuntu 22.04 inside Windows): Postgres, gunicorn and the same
  systemd unit as the server. Ubuntu 22.04 keeps Python 3.10, which is what
  `requirements.txt` and CI's "Installs on Server Python" check are pinned to.
- A **Cloudflare Tunnel** (`cloudflared`, free) carries devopsagent.io to the PC. It
  connects outward, so there is nothing to open on your router and your home IP stays
  hidden. The domain, Stripe webhooks, email links, the iPhone app and the Claude
  connector are unchanged.
- The app's own AWS identity was the EC2 instance role. On the PC it is an **IAM user**
  in the same account (`188046727805`). Customer roles trust that whole account, so
  **customers change nothing**.
- **Deploys** become pull-based: every 5 minutes the PC checks `main`, and deploys a new
  commit only after its "All Checks Passed" job is green, with automatic rollback if the
  health check fails. No GitHub runner on the PC: the repo is public, and a runner would
  let strangers' pull requests run code on it.

Allow about two hours, plus 15 minutes of downtime at the cutover (step 7). Until step 7
the live site keeps running on EC2 and nothing changes for users.

**Never paste the `.env`, the database dump, AWS keys or the tunnel token into a chat.**
They go straight from one machine to the other.

---

## 1. Prepare Windows

1. Turn on disk encryption: **BitLocker** (Windows Pro) or **Device encryption** (Settings →
   Privacy & security, on Windows Home where offered). The PC will hold every user's saved
   cloud credentials and the key that decrypts them.
2. Install WSL with Ubuntu 22.04. In PowerShell **as Administrator**:

   ```powershell
   wsl --install -d Ubuntu-22.04
   ```

   Restart if asked, open **Ubuntu 22.04** from the Start menu, and create your Linux
   user and password.
3. Make Windows Update restart outside your busy hours (Settings → Windows Update →
   Advanced options → Active hours). Each restart takes the site down for a few minutes.

All remaining commands run **inside Ubuntu** unless marked PowerShell.

## 2. Get the scripts

```bash
git clone https://github.com/shittuay/DevOps-Agent.git ~/devops-agent-setup
cd ~/devops-agent-setup/deploy/home
```

## 3. Copy the server's settings file

You need the EC2 key (`devops-keypair.pem`) and SSH allowed from your current home IP (the
`github-actions-sg` security group allows port 22 from the operator's IP only; update the
rule in the EC2 console if your IP has changed). Copy the key into Ubuntu first, for
example from Downloads:

```bash
cp /mnt/c/Users/<your-windows-name>/Downloads/devops-keypair.pem ~/ && chmod 600 ~/devops-keypair.pem
SERVER=ubuntu@13.222.47.92
scp -i ~/devops-keypair.pem $SERVER:/var/www/devops-agent/.env ~/server.env
ssh -i ~/devops-keypair.pem $SERVER 'test -f /var/www/devops-agent/config/.env && echo "config/.env exists"'
# Only if it said it exists:
scp -i ~/devops-keypair.pem $SERVER:/var/www/devops-agent/config/.env ~/server-config.env
chmod 600 ~/server*.env
```

`CREDENTIAL_ENCRYPTION_KEY` and `SECRET_KEY` in this file must not change, ever. Every
saved cloud connection is encrypted with them.

## 4. Install

```bash
sudo bash setup.sh ~/server.env            # add ~/server-config.env if you copied one
```

The first run turns on systemd and stops. Do what it says (`wsl --shutdown` in PowerShell,
reopen Ubuntu) and run the same command again. It installs Postgres and the app, creates
the database user from the `DATABASE_URL` in `.env` (same name and password), and installs
the services. It does not start the app.

## 5. AWS access for the PC

In the AWS console (account `188046727805`):

1. Find the backup bucket name: `grep '^BACKUP_S3_BUCKET' ~/server.env`.
2. IAM → Users → **Create user** `devops-agent-home`, no console access.
3. On the user: **Add permissions → Create inline policy → JSON**. Paste
   `deploy/home/iam-policy.json` and replace `REPLACE_WITH_BACKUP_S3_BUCKET` with the bucket
   name. It allows only: assuming customer roles, reading the app's two secrets, and
   writing database backups.
4. **Security credentials → Create access key → "Application running outside AWS"**.
5. Save it for the app user (type the values yourself, nowhere else):

   ```bash
   sudo install -d -o devopsagent -g devopsagent -m 700 /home/devopsagent/.aws
   sudo -u devopsagent nano /home/devopsagent/.aws/credentials
   ```

   ```ini
   [default]
   aws_access_key_id = ...
   aws_secret_access_key = ...
   ```

   ```bash
   sudo chmod 600 /home/devopsagent/.aws/credentials
   grep -c '^AWS_ACCESS_KEY_ID' /var/www/devops-agent/.env   # must print 0
   ```

Rotate this key every 90 days or so (create the new one, swap it in, restart, delete the
old one).

## 6. Trial run (live site still on EC2)

In a new terminal, set these again first:

```bash
cd ~/devops-agent-setup/deploy/home
SERVER=ubuntu@13.222.47.92
DB=$(grep '^DATABASE_URL=' ~/server.env | sed 's#.*/##; s#[?"].*##')
```

The PC runs in **trial mode** until step 7: background jobs are off
(`DISABLE_SCHEDULER=1`), so it sends no emails and makes no backups while the server is
still doing those.

1. Take a copy of the live database. On the server it doesn't need to stop:

   ```bash
   ssh -i ~/devops-keypair.pem $SERVER "sudo -u postgres pg_dump -Fc $DB > /tmp/trial.dump"
   scp -i ~/devops-keypair.pem $SERVER:/tmp/trial.dump ~/
   ssh -i ~/devops-keypair.pem $SERVER 'rm -f /tmp/trial.dump'
   sudo bash restore.sh ~/trial.dump
   ```

   It must not print an **"Unreadable"** line. If it does, `.env` doesn't match the
   server's encryption key: stop and fix that before going further.
2. Start it and check it answers:

   ```bash
   sudo systemctl start devops-agent
   curl -s -H 'X-Forwarded-Proto: https' http://127.0.0.1:8000/health
   ```

3. **Cloudflare Tunnel.** In the Cloudflare dashboard: Zero Trust → Networks → Tunnels →
   **Create a tunnel** → Cloudflared, name it `devops-agent-home`. Pick **Debian, 64-bit**
   and run the commands it shows inside Ubuntu (they install `cloudflared` and run
   `cloudflared service install <token>`; the token stays between you and Cloudflare).
   Cloudflare reorganizes this dashboard from time to time, so the menu names may differ.
4. In the tunnel, add a **public hostname** for testing: `home-test.devopsagent.io` →
   type HTTP → URL `localhost:8000`. Open `https://home-test.devopsagent.io/health` on your
   phone with Wi-Fi off. Some links redirect to devopsagent.io (still the EC2 server);
   that's expected during the trial.
5. Check visitors' real addresses reach the app (login rate limits and lockouts depend
   on it):

   ```bash
   sudo tail -5 /var/log/devops-agent-access.log
   ```

   The first field is the forwarded address the app uses for rate limits and lockouts.
   The second is the address the app ended up with: `127.0.0.1` for a local `curl`, and
   the same address as the first field for a request through the tunnel (the app's
   ProxyFix rewrites it before the line is written). The **last** address in that first field must be
   your phone's public IP. If it's `-`, `127.0.0.1` or a Cloudflare address, stop here: the
   app's proxy settings need a change before going live.
6. Delete the trial dump: `rm ~/trial.dump`.

## 7. Cutover (about 15 minutes of downtime)

Set `SERVER` and `DB` as at the start of step 6 if this is a new terminal.

1. **Stop the EC2 app** and keep it from starting again on reboot. Two copies running
   would send every scheduled email twice.

   ```bash
   ssh -i ~/devops-keypair.pem $SERVER 'sudo systemctl disable --now devops-agent'
   ssh -i ~/devops-keypair.pem $SERVER "sudo -u postgres pg_dump -Fc $DB > /tmp/final.dump"
   scp -i ~/devops-keypair.pem $SERVER:/tmp/final.dump ~/
   ssh -i ~/devops-keypair.pem $SERVER 'rm -f /tmp/final.dump'
   ```

2. **Restore and leave trial mode:**

   ```bash
   sudo bash restore.sh ~/final.dump          # again: no "Unreadable" line
   sudo rm /etc/systemd/system/devops-agent.service.d/trial.conf
   sudo systemctl daemon-reload && sudo systemctl restart devops-agent
   ```

   Use `restart`, not `start`: the trial copy is already running, and `start` leaves it
   running with the scheduler still off.

3. **Point the domain at the tunnel.** Cloudflare → DNS: note every record that points at
   `13.222.47.92` (at least `devopsagent.io`, and `mcp` for the Claude connector; `www` if it
   exists), then delete them. In the tunnel's **Published application routes** (formerly
   "Public hostname"), add one route per name → HTTP → URL `localhost:8000` (the whole
   `localhost:8000`; a URL of just `8000` saves as `http://8000` and returns 502). Delete
   the `home-test` route and its DNS record.

   Cloudflare normally creates a proxied CNAME for each route. If a name still doesn't
   resolve, add it yourself: type `CNAME`, target `<tunnel id>.cfargotunnel.com`, proxied.
   The tunnel id is on the tunnel's page, or in Ubuntu:
   `journalctl -u cloudflared | grep -oE 'tunnelID=[0-9a-f-]{36}' | sort -u`.
4. **Switch deploys to the PC:**

   ```bash
   sudo systemctl enable --now devops-agent-update.timer
   ```

   and on GitHub: repo → Settings → Secrets and variables → Actions → **Variables** →
   New variable `DEPLOY_TARGET` = `home`. That turned off the EC2 deploy job (the job was
   deleted on 2026-12-11, so this step is no longer needed).
5. **Keep WSL running after restarts.** Copy `keep-wsl-running.ps1` somewhere in Windows,
   then in PowerShell as Administrator:

   ```powershell
   powershell -ExecutionPolicy Bypass -File keep-wsl-running.ps1
   ```

   Run it from a Windows folder (for example `C:\Users\<you>`): PowerShell refuses to run
   it straight from `\\wsl.localhost\...` because the file isn't signed.

   It asks for your Windows password so the task can start before anyone signs in, and it
   turns off sleep while plugged in. Type the account's **password, not your PIN**; for a
   Microsoft account that is the Microsoft account password. A PIN fails with "The user
   name or password is incorrect" and no task is created.

   If you have no password to give (a passwordless Microsoft account), register the task
   to start at sign-in instead. The site is then down after a restart until you sign in:

   ```powershell
   powershell -ExecutionPolicy Bypass -File keep-wsl-running.ps1 -AtLogOn
   ```
6. Store `~/final.dump` somewhere encrypted as your fallback copy, or delete it. It holds
   every user's data.

## 8. Check

- devopsagent.io loads, you can log in, and a chat message works.
- A saved AWS connection works (for example "list my EC2 instances"). That proves the IAM
  user can assume customer roles.
- The next day: a backup file in `/backups` (or `BACKUP_DIR`) and in the S3 bucket.
- **Restart Windows and don't sign in.** From your phone on mobile data, devopsagent.io
  should load again within a few minutes. If it doesn't, the keep-alive task isn't
  starting WSL without a sign-in; tell me what you see.
- After the next merge to `main`: `sudo tail /var/log/devops-agent-update.log` shows
  `deployed <commit>`.
- Stripe → Developers → Webhooks: the next deliveries succeed.

## Rolling back

While nobody has used the home copy, the server still has the latest data:

1. On the PC: `sudo systemctl stop devops-agent devops-agent-update.timer`.
2. Cloudflare: remove the tunnel's public hostnames and recreate the DNS records you noted
   (proxied, pointing at the server).
3. `ssh ... 'sudo systemctl enable --now devops-agent'`.
4. Delete the GitHub variable `DEPLOY_TARGET`.

Once users have used the home copy, dump the PC's database and restore it on the server
first (same commands as step 7, other direction), or that data is lost.

## After two weeks without problems

- **Stop** (don't terminate) the EC2 instance first. Compute charges stop; the 8 GB disk
  still costs a little (estimate: under $1 a month). Its public IP is released on stop
  unless it's an Elastic IP, and an unattached Elastic IP is billed.
- To delete it for good: keep a final dump, then terminate. Its disk is set to delete on
  termination, and the old database and `.env` are on it.
- **Keep the AWS account.** Customers' roles trust `188046727805`; closing or moving it
  breaks every role-based connection. Also keep Secrets Manager `devops-agent/production`,
  the backup bucket and the `devops-agent-home` IAM user.
- Things that only applied to EC2: `server-python.yml`, `deploy.yml`, `check-errors.yml`,
  `mcp-diagnose.yml`, `run-migration.yml` and `ci.yml`'s `deploy` job. Done 2026-12-11: the
  instance was terminated and all of these were deleted. Still optional: delete the
  `EC2_INSTANCE_ID` / `EC2_SSH_KEY` secrets and `AWS_DEPLOY_ROLE_ARN` / `AWS_REGION` / `DEPLOY_TARGET`
  variables in GitHub, and the `github-actions-deploy` role in AWS.

## Day to day

```bash
sudo systemctl status devops-agent            # running?
sudo systemctl status devops-agent-worker     # runs approved actions
sudo journalctl -u devops-agent -n 100        # app log
sudo tail -f /var/log/devops-agent-error.log
sudo tail /var/log/devops-agent-update.log    # deploys
sudo systemctl restart devops-agent
sudo /usr/local/sbin/devops-agent-update      # deploy now instead of waiting
```

A release that fails its health check is rolled back and not retried; the next merge
replaces it. The site is down whenever the PC is off, asleep, restarting or offline.

## Approval worker (added 2026-12-14)

Approved actions (the Confirm button on an approval card) run in their own service,
`devops-agent-worker` (`services/approval_worker.py`), not inside the web server. A deploy
restarts the web server, and an action running inside it at that moment used to die with
its card stuck on "Running". The worker is restarted first and finishes what it is running
before it stops.

`setup.sh` installs it on a new PC. On a PC that was set up before this, install it once,
in WSL, after the release containing it has deployed (`git -C /var/www/devops-agent log -1`
shows the merge):

```bash
sudo install -m 644 /var/www/devops-agent/deploy/home/devops-agent-worker.service /etc/systemd/system/
sudo install -m 755 /var/www/devops-agent/deploy/home/update.sh /usr/local/sbin/devops-agent-update
sudo systemctl daemon-reload
sudo systemctl enable --now devops-agent-worker
sudo systemctl status devops-agent-worker --no-pager   # "active (running)"
ls -l /var/www/devops-agent/instance/approval-worker.heartbeat   # updated every 2 seconds
```

Until then, or whenever the worker is stopped, nothing breaks: the web server sees there
is no worker heartbeat and runs approved actions itself, as before. A run handed to the
worker that it hasn't started within 15 seconds while the worker is down is taken back
by the web server. Logs: `sudo journalctl -u devops-agent-worker -n 100`.
