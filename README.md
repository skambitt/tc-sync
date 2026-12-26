# tc-sync

**Version:** 1.2 (2026-12-26)

Syncs local folders with [Trimble Connect](https://connect.trimble.com) project folders. Runs as a small local web app — double-click `start.bat` to launch, use the browser UI to configure and run syncs.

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
2. Select your **TC project**
3. For each folder pair: enter or browse to the **local folder** and choose the **TC folder** (`[ Prosjektrot ]` is the project root). **+ Legg til mapping** adds a pair
4. Tick **Tørrkjøring** (dry run) and click **Kjør synkronisering**. Read what would be uploaded and downloaded
5. Untick it and run again to sync. Your folder pairs are saved each time you run

Use **Tørrkjøring** (dry run) to preview what would be uploaded/downloaded without writing anything.

## Sync behaviour

- Runs two-way: uploads local-only files, downloads TC-only files
- Conflict (file changed on both sides): local copy renamed with a `(local conflict YYYY-MM-DD)` suffix, TC version downloaded
- Deletions are **not** synced — files only accumulate
- Empty TC folders are created locally on download
- A file you edit during a run is kept as a conflict copy, not overwritten
- If a TC folder cannot be read, that folder pair stops with an error and nothing in it is synced
- Files over 5 GB are skipped. Each upload must finish within 90 minutes (Trimble's limit)
- A file is held open while it uploads, so other programs may be unable to replace it until it is done
- A run continues if you close the browser page, but not if you close the black window

## Upgrading from the first release

- Enter your folder pairs again: they are now saved per project. The sync history of each pair is kept
- Do a dry run first: files over 5 MB used to be skipped and will now be uploaded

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
