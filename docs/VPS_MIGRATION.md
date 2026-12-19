# JuneKCTrading — VPS Migration Guide

Move the KC runners off the Windows laptop onto a small Linux VPS so they keep
trading/streaming when the laptop is off.

**What moves:** `kc-primary` (account1 treatment), `kc-control` (account2
control), optional `kc-chart` (live chart server, port 8787).
**What does NOT move automatically:** the OpenClaw gateway and the
`kc-daily-report` cron — those live with Bapo on the laptop. The runners trade
fine without them; you just won't get the daily Telegram report while the
laptop is off (see *Optional: server-side daily report*).

---

## 1. Create the VPS

Recommended: **Hetzner**, Falkenstein (fsn1) or Helsinki (hel1).
Hetzner's cost-optimized CX line has been out of stock across locations since
late 2026 — pick **CPX02** (1 vCPU / 1 GB / 20 GB, ~€5.99/mo + ~€0.60 IPv4)
instead; the setup script adds a 1G swap file, which is plenty for the two
runners + chart server. If you later want the SAME box to also host the
OpenClaw gateway (needs ~1GB on its own), rebuild as CPX22 (2 vCPU / 4 GB,
~€19.49/mo) or bigger — runner-only doesn't need it. Oracle Cloud Always Free
(ARM, 2 OCPU / 12 GB) also works — the Python deps have aarch64 wheels.

- OS: **Ubuntu 24.04 LTS** (x86_64 or aarch64)
- Add your SSH key at creation. No inbound ports needed except SSH (22).
  The chart server (8787) should stay closed — use an SSH tunnel instead.

## 2. First login + repo access

```bash
ssh root@<vps-ip>
# Private repo: create a read-only deploy key
ssh-keygen -t ed25519 -N "" -f /root/.ssh/junekctrading_deploy
cat /root/.ssh/junekctrading_deploy.pub
# -> GitHub repo -> Settings -> Deploy keys -> Add (read-only is enough)
```

Add to `/root/.ssh/config`:

```
Host github.com
  IdentityFile /root/.ssh/junekctrading_deploy
```

## 3. Run the setup script

```bash
git clone git@github.com:alexyapsl/JuneKCTrading.git /opt/junekctrading
bash /opt/junekctrading/deploy/setup_vps.sh
```

This installs Python + venv + deps, creates the `kc` service user, installs
the systemd units (`kc-primary`, `kc-control`, `kc-chart`) and logrotate, and
enables the services on boot — but does **not** start them.

Skip the chart server with `WITH_CHART=0 bash ...`.

## 4. Copy the IG credential files

From the Windows laptop (they are gitignored — never committed):

```powershell
scp C:\Users\alexy\.openclaw\workspace\JuneKCTrading\account1.env.demo `
    C:\Users\alexy\.openclaw\workspace\JuneKCTrading\account2.env.demo `
    root@<vps-ip>:/opt/junekctrading/
ssh root@<vps-ip> "chown kc:kc /opt/junekctrading/*.env.demo && chmod 600 /opt/junekctrading/*.env.demo"
```

## 5. Cutover (important — avoid duplicate orders)

The laptop and VPS runners must **never run at the same time**: both log into
the same two IG demo accounts and would place duplicate orders.

**Weekend cutover (safest — market closed, no new bars, no orders):**
1. On the VPS: `systemctl start kc-primary kc-control kc-chart`
2. Verify (below). Both will just sit subscribed with no bars — that's fine.
3. On the laptop: stop the python runner processes (Task Manager or
   `Get-Process python,py | Stop-Process`), and do NOT run
   `scripts\kc-autostart.ps1` again.
4. Monday US open (21:30 HKT): confirm bars are flowing on the VPS.

**Weekday cutover (brief gap instead):**
1. Stop the laptop runners first.
2. Immediately `systemctl start kc-primary kc-control` on the VPS.
3. A minute or two of missed 1-min bars is acceptable; the warm-up replay
   backfills KC state from the JSONL files on next start anyway.
   (Optional first: `rsync -avz` the laptop's `logs/` dir to the VPS so
   history + processed-signal state carry over — see below.)

### Optional: seed logs/state before cutover

`processed_signals.json` per experiment prevents re-processing old signals.
To carry it over (run once, before starting VPS services):

```powershell
scp -r C:\Users\alexy\.openclaw\workspace\JuneKCTrading\logs root@<vps-ip>:/opt/junekctrading/
ssh root@<vps-ip> "chown -R kc:kc /opt/junekctrading/logs"
```

## 6. Verify

```bash
systemctl status kc-primary kc-control
journalctl -u kc-primary -f
# Expect within ~1 min:
#   [IG] Logged in successfully as annionannuk (DEMO)
#   POST '/session', resp 200
#   [CONNECT] Subscribed to CHART:IX.D.DOW.IFS.IP:1MINUTE
#   [LS] Subscription successful
tail -f /opt/junekctrading/logs/experiments/42ecd00c/kc_stream.log   # primary
tail -f /opt/junekctrading/logs/experiments/26af14c5/kc_stream.log   # control
```

Health rule of thumb (same as the laptop heartbeat): log file fresh within
15 min during market hours; `Runner: OK` in the daily report.

## 7. Chart server — checking the chart from anywhere (optional)

Once on the VPS the chart is served by the VPS itself — the laptop can be off,
and you can view it from any device (phone, iPad, work laptop). NB: the chart
endpoints expose live positions + P&L, and the server has **no auth** — so
don't just open port 8787 to the internet. Pick one:

**Option A — Tailscale (recommended):** free private mesh VPN. Install
Tailscale on the VPS and on your phone/laptop, then browse
`http://<vps-tailscale-ip>:8787` from anywhere. Nothing is exposed publicly.
NB: Alex already runs a tailnet — the Windows laptop is `100.91.213.82`
(serves the Forecasting dashboard on :8788). Just `tailscale up` on the VPS
with the same account and it appears as a new machine.

```bash
curl -fsSL https://tailscale.com/install.sh | sh
tailscale up   # follow the login link
```

**Option B — SSH tunnel** (no extra software on the VPS, clunky on phones):

```powershell
ssh -L 8787:localhost:8787 root@<vps-ip>
# then open http://localhost:8787
```

**Option C — public port** (any browser, no client): open 8787 in the Hetzner
firewall/ufw. NOT recommended as-is (no auth, positions visible). If you want
this, ask Bapo to add a secret token gate to the chart server first.

## 8. Day-to-day ops on the VPS

```bash
journalctl -u kc-primary -n 100        # recent logs
systemctl restart kc-primary           # restart one runner
cd /opt/junekctrading && git pull && bash deploy/setup_vps.sh \
  && systemctl restart kc-primary kc-control   # deploy an update
```

- Units have `Restart=always` (15s) + a 45–50s boot delay — they self-heal
  crashes and start on boot.
- Runner config (account, filters, daily stop) is baked into the runner
  scripts (`scripts/primary_atr35_short_runner.py` etc.) — same as laptop.
- Weekend flatten (Fri 21:50 Europe/London) is handled inside the runner,
  unchanged.

## 9. Rollback

```bash
ssh root@<vps-ip> "systemctl disable --now kc-primary kc-control kc-chart"
```
Then on the laptop: `powershell JuneKCTrading\scripts\kc-autostart.ps1`.

**WARNING (learned 2026-12-19):** the laptop has a scheduled task
**"KC Trading Autostart"** (boot trigger + every 5 min) that auto-revives the
laptop runners. After migrating to the VPS it MUST stay **Disabled**
(`Disable-ScheduledTask -TaskName "KC Trading Autostart"`) — it respawned the
laptop runners 1 minute after the cutover kill and caused one duplicated
trade. Re-enable it ONLY as part of a deliberate rollback to the laptop.

## 10. Optional: server-side daily report (later)

If you want the daily Telegram report even with the laptop off, the report
script (`skills/kc-daily-report/scripts/kc_daily_report.py` in the OpenClaw
workspace) can run as a cron on the VPS and post to Telegram via Bot API
(needs bot token + chat id `-5586738259`). Ask Bapo to set this up once the
runner migration is verified — don't move it at the same time.

---

*Files: `requirements.txt`, `deploy/systemd/*.service`,
`deploy/logrotate.d/junekctrading`, `deploy/setup_vps.sh`. Added 2026-12-17.*
