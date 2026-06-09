# tc-sync

Syncs a local folder with a [Trimble Connect](https://connect.trimble.com) project folder. Runs as a small local web app — double-click `start.bat` to launch, use the browser UI to configure and run syncs.

## Requirements

| Requirement | Notes |
|-------------|-------|
| Windows 10 / 11 | `.bat` launcher is Windows-only |
| Python 3.10 or newer | [python.org/downloads](https://www.python.org/downloads/) — tick "Add Python to PATH" during install |
| Python packages | `pip install fastapi uvicorn requests` |
| Trimble Connect account | Must have access to the project you want to sync |
| Trimble OAuth credentials | Client ID + Client Secret from the [Trimble Developer Portal](https://developer.trimble.com) |

## Setup

Run `setup.bat` once. It will:
1. Detect your Python installation
2. Ask for your Trimble **Client ID** → saved to `client_id.txt`
3. Ask for your Trimble **Client Secret** → saved to `.secret`

These files are local only and are listed in `.gitignore`.

## Usage

1. Double-click `start.bat` — the browser opens to `http://localhost:8765`
2. Select your **TC project** and **TC folder** (or choose `[ Prosjektrot ]` to sync directly to the project root)
3. Enter or browse to your **local folder**
4. Click **Lagre konfigurasjon** to save
5. Click **Kjør synkronisering** to sync

Use **Tørrkjøring** (dry run) to preview what would be uploaded/downloaded without writing anything.

## Sync behaviour

- Runs two-way: uploads local-only files, downloads TC-only files
- Conflict (file changed on both sides): local copy renamed with a `(local conflict YYYY-MM-DD)` suffix, TC version downloaded
- Deletions are **not** synced — files only accumulate
- Empty TC folders are created locally on download

## Credentials security

- Client Secret is read from the `TRIMBLE_CLIENT_SECRET` environment variable only — never stored in config files or committed to git
- `start.bat` reads `.secret` and sets the env var in memory before starting the server
- OAuth tokens are cached in `~/.gis_to_bim/tokens.json` (your user home folder, not the app folder)

## File overview

| File | Purpose |
|------|---------|
| `start.bat` | Launch the app |
| `setup.bat` | First-time credential setup |
| `server.py` | FastAPI server (port 8765) |
| `ui.html` | Browser UI |
| `tc_sync.py` | Sync engine |
| `trimble_upload.py` | Trimble Connect upload + auth |
| `trimble_download.py` | Trimble Connect download |
| `config.json.example` | Config file template |
