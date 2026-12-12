# GA6 Night-Chart Agent (TDS 2026 Sep GA6)

Monitors the GA6 "The chart without a CSV" question every 30 seconds, and when a chart window opens:
1. captures chart evidence (screenshot, DOM, network JSON),
2. extracts `assignment` + `values` (Dxx -> whole-dollar integers),
3. publishes `report.json`, `README.md`, `extract.txt` to the configured public GitHub repo (same commit),
4. submits the commit permalink to `/night-chart-submit`,
5. saves all evidence under `runtime-data/`.

## What is already configured
- GA6 URL: `https://exam.sanand.workers.dev/tds-2026-09-ga6`
- Question: `q-night-chart-server`
- Poll: 30s
- GitHub repo: `24f2005529/tds-ga6-night-chart` (public)
- `.env` contains the current exam session (`GA6_EMAIL` + `GA6_QUIZ_SIGN`) and a GitHub token.

## Run locally (Windows / Linux)
```bash
cd ga6-night-agent
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux:   source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
python agent.py
```

## Run 24/7 (survives sleep/reboot) on a Linux VM (required if your laptop is shut down)
A laptop that is shut down cannot run this agent. Use a small always-on VM (e.g. Oracle Always Free / any VPS).

1. Copy this folder to the VM and create `.env` (keep it private).
2. Install:
   ```bash
   sudo apt-get update && sudo apt-get install -y python3-venv python3-pip
   cd /opt/ga6-night-agent
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   .venv/bin/playwright install --with-deps chromium
   ```
3. Install the systemd service (edit paths/user in `ga6-night-agent.service`):
   ```bash
   sudo cp ga6-night-agent.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now ga6-night-agent
   sudo systemctl status ga6-night-agent
   journalctl -u ga6-night-agent -f
   ```

## Important notes
- **Session expiry:** `GA6_QUIZ_SIGN` is an exam session token. If it expires, the agent logs an AUTH ERROR and waits; re-login on the exam page and update `GA6_QUIZ_SIGN` in `.env` (then restart the service).
- **Safety:** the agent only submits when it confidently extracts `assignment` + values; otherwise it saves evidence to `runtime-data/runs/<ts>/BLOCKED.txt` for review.
- **No secrets published:** report/README/extract do not include sign-in links, tokens, or student emails.
- **State:** SQLite + run artifacts are stored in `runtime-data/`.
