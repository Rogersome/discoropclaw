# Running tradeagent on Google Cloud (free trial or always-free VM)

中文概要：在 Google Cloud 開一台 Ubuntu 虛擬機，跑每天的模擬交易（forward test）、回測，也可以跑
Claude Code。新帳號有 90 天、300 美元的試用額度，試用期間不會自動扣款。另外有永久免費的
`e2-micro`（1 GB 記憶體），只夠跑模擬交易。下面一步一步照做，約 30–60 分鐘。金鑰只放在
伺服器上，不要貼到聊天裡。

Paper trading and backtests only. Nothing here touches order execution, and the Alpaca broker
refuses live (AK) keys.

## 0. Which free option

| | Free trial (recommended to start) | Always free |
|---|---|---|
| Credit | US$300 for 90 days, new accounts | Forever, one VM |
| Machine | `e2-medium`: 2 shared vCPU, 4 GB | `e2-micro`: 2 shared vCPU (a quarter of a core sustained), 1 GB |
| Region | `us-east1` (South Carolina) | `us-east1`, `us-central1` or `us-west1` only |
| Disk | Balanced, 50 GB | **Standard** persistent disk, 30 GB at most (other types are billed) |
| Runs | Forward test, backtests and Claude Code together | Forward test only (setup adds 2 GB of swap) |
| Cost | About US$30–35 a month, taken from the credit (~US$100 of the 300 over 90 days) | US$0 within the limits (1 GB/month of outbound traffic) |

The trial does not charge your card when it ends: Google stops the VM unless you upgrade to a paid
account. Before day 90, either move to the always-free `e2-micro` (forward test only) or to a cheap
paid server (OVHcloud VPS-1, about US$5–8 a month); this guide's scripts work on any Ubuntu server.

Google changes its offers and console; check the current terms at
<https://cloud.google.com/free> before signing up.

## 1. Sign up

1. Go to <https://console.cloud.google.com> with your Google account and start the free trial.
   A card is needed for verification (a temporary hold, not a charge).
2. A project ("My First Project") is created for you; that is fine.
3. Optional but useful: **Billing → Budgets & alerts → Create budget**, amount US$40, alerts at
   50/90/100%. In the budget's credits setting, leave the trial credit out so the alerts track
   how fast the credit is used.

## 2. Create the VM

**Compute Engine → VM instances → Create instance** (the first time, click **Enable** for the
Compute Engine API and wait a minute). Section names can differ slightly from these.

- **Name:** `tradeagent`
- **Region:** `us-east1`, any zone
- **Machine configuration:** series **E2**, type `e2-medium` (trial) or `e2-micro` (always free)
- **OS and storage → Change:**
  - Operating system **Ubuntu**, version **Ubuntu 24.04 LTS** (x86/64; not "Minimal")
  - Boot disk type: **Balanced persistent disk**, 50 GB (trial) or **Standard persistent disk**,
    30 GB (always free)
- **Networking:** leave "Allow HTTP/HTTPS traffic" unticked. Nothing needs to reach the VM from
  the internet.
- **Advanced / provisioning model:** leave **Standard**. Not Spot: Spot VMs can be stopped in the
  middle of a trading day.
- Click **Create**.

Google's Ubuntu images only accept key-based SSH logins, so the default SSH firewall rule is fine.

## 3. Connect and install

Click **SSH** next to the VM. A terminal opens in your browser (approve the key prompt the first
time). Paste with Ctrl+V or right-click. Then:

```bash
git clone -b claude/new-session-q0nup6 https://github.com/rogersome/discoropclaw.git
cd discoropclaw
bash deploy/setup_server.sh
```

The script installs Python and the packages, adds swap on small machines, creates the keys file
`~/.config/tradeagent/env` (only your user can read it), installs the forward-test service without
starting it, and runs the offline tests (259 should pass). It is safe to run again.

The repository is public, so cloning needs no GitHub login.

## 4. Put your keys on the server

```bash
nano ~/.config/tradeagent/env
```

Paste each key after its `=` with no spaces, then Ctrl+O, Enter, Ctrl+X. To see the keys you set on
Windows, run this in PowerShell on the laptop (it prints them on your own screen only):

```powershell
[Environment]::GetEnvironmentVariable("APCA_API_KEY_ID", "User")
[Environment]::GetEnvironmentVariable("APCA_API_SECRET_KEY", "User")
[Environment]::GetEnvironmentVariable("DATABENTO_API_KEY", "User")
```

Never paste keys into a chat. If a key was ever exposed, revoke it and make a new one.

## 5. Copy the data cache from the laptop (saves paying Databento twice)

On the laptop, in the project folder:

1. Right-click the `cache` folder → **Compress to ZIP file** (Windows 11; on Windows 10:
   **Send to → Compressed (zipped) folder**). Optionally do the same for `runs` (past results and
   the forward test's journal).
2. In the console: **Cloud Storage → Buckets → Create**. Any unique name, location type
   **Region** `us-east1`, class **Standard**, keep public access prevention on. Create it, open it,
   **Upload files** → `cache.zip` (and `runs.zip`).

On the VM (replace `BUCKET` with the bucket's name):

```bash
cd ~/discoropclaw
gcloud storage cp gs://BUCKET/cache.zip ~/
unzip -l ~/cache.zip | head -5     # paths should start with cache/
unzip -q ~/cache.zip && rm ~/cache.zip
```

Same for `runs.zip` if you uploaded it. If `gcloud` is missing, install it with
`sudo snap install google-cloud-cli --classic`. If it reports a permission error, use the SSH
window's **Upload file** button instead (slow for big files). Afterwards delete the bucket, or at
least the zip files in it, so storage is not billed.

## 6. Start the forward test

Stop the forward test on the laptop first: two copies on the same Alpaca paper account would
fight over the same positions.

```bash
sudo systemctl enable --now tradeagent-forward     # starts now and after every reboot
journalctl -u tradeagent-forward -f                # watch; Ctrl+C stops watching, not the bot
```

The first lines should say `Alpaca OK`. Then it waits for 09:25 New York time, scans, and decides
at each 15-minute candle close. Results go to `runs/forward-h2/` (`trades.csv` after each close).

- Simulated fills are the default. To send orders to the Alpaca **paper** account, set
  `FORWARD_ARGS="--mode h2 --broker alpaca-paper"` in the keys file, then
  `sudo systemctl restart tradeagent-forward` (results then go to `runs/forward-h2-alpaca/`).
- Stop new entries without stopping the bot: `touch runs/forward-h2/KILL`.
- Stop it: `sudo systemctl stop tradeagent-forward`. Stop and keep it off after reboots:
  `sudo systemctl disable --now tradeagent-forward`.
- Status: `systemctl status tradeagent-forward`.
- If it crashes (for example on a network error), systemd starts it again after 2 minutes.

## 7. Run backtests

Long runs go inside `tmux`, so they keep going after you close the browser:

```bash
tmux new -s bt
cd ~/discoropclaw
deploy/ta backtest --source alpaca --days 250 --end 2026-06-12 --out runs/bt-alpaca-1y
```

Detach with Ctrl+B then D; come back with `tmux attach -t bt`. `deploy/ta` is
`python -m tradeagent` with the keys file loaded.

Databento runs cost money: price them first and only start when the estimate is acceptable.

```bash
deploy/ta backtest --check --source databento                   # free: checks the key and datasets
deploy/ta backtest --source databento --days 60 --end 2026-12-04 --out runs/bt-db-v3 --estimate-only
deploy/ta backtest --source databento --days 60 --end 2026-09-10 --out runs/bt-db-oos-v3 --estimate-only
```

Then the same commands without `--estimate-only`.

## 8. Claude Code on the server (optional, ends the copy-pasting)

Needs the `e2-medium` (4 GB); the `e2-micro` is too small for it next to the bot.

```bash
curl -fsSL https://claude.ai/install.sh | bash
cd ~/discoropclaw && claude
```

Sign in with the link it shows. That session can run the backtests, read the output and fix
problems by itself; `CLAUDE.md` in the repository gives it the standing rules (paper only, no
secrets, ask before spending money). To reach it from your phone or the Claude app, start it with
`claude remote-control` in the same folder instead. Pushing fixes to GitHub needs a GitHub login
on the server; the session can walk you through it when needed.

## 9. Updating

```bash
cd ~/discoropclaw && deploy/update.sh
```

It pulls the latest code, updates packages and restarts the forward test if it is running. Do it
outside US market hours: a restart drops a simulated position that is open at that moment.

## 10. When you are done or the trial ends

- Download what you want to keep (for example zip `runs` and use the SSH window's **Download
  file**, or copy it to a bucket).
- **Compute Engine → VM instances → Delete** removes the VM and its disk; delete leftover buckets
  in Cloud Storage. Nothing is billed after that.
