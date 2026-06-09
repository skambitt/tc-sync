"""Standalone TC Sync server — minimal FastAPI wrapping tc_sync.py."""

import os
import sys
import json
import subprocess
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).parent))

_SYNC_SCRIPT = Path(__file__).parent / "tc_sync.py"
_SYNC_DIR    = Path(__file__).parent

for _sub in ("configs", "manifests", "logs"):
    (_SYNC_DIR / _sub).mkdir(exist_ok=True)

app = FastAPI()


class SyncConfigRequest(BaseModel):
    project_id: str
    folder_id: str
    local_root: str


class SyncRunRequest(BaseModel):
    config_path: str
    mode: str = "full"
    dry_run: bool = False
    force_upload_all: bool = False
    force_upload_files: list[str] = []
    force_download_all: bool = False
    force_download_files: list[str] = []


class SyncCreateFolderRequest(BaseModel):
    project_id: str
    parent_folder_id: str
    folder_name: str


def _sync_config_path(project_id: str, folder_id: str) -> Path:
    safe = f"{project_id}-{folder_id}".replace("/", "_")
    return _SYNC_DIR / "configs" / f"{safe}.json"


def _sync_manifest_path(project_id: str, folder_id: str) -> Path:
    safe = f"{project_id}-{folder_id}".replace("/", "_")
    return _SYNC_DIR / "manifests" / f"{safe}.json"


def _sync_log_path(project_id: str, folder_id: str) -> Path:
    safe = f"{project_id}-{folder_id}".replace("/", "_")
    return _SYNC_DIR / "logs" / f"{safe}.jsonl"


@app.get('/')
def index():
    html = (_SYNC_DIR / "ui.html").read_text(encoding='utf-8')
    return HTMLResponse(content=html)


@app.get('/trimble-projects')
def trimble_list_projects() -> dict:
    client_id     = os.environ.get('TRIMBLE_CLIENT_ID', '')
    client_secret = os.environ.get('TRIMBLE_CLIENT_SECRET', '')
    redirect_uri  = os.environ.get('TRIMBLE_REDIRECT_URI', 'http://localhost:8080')
    try:
        from trimble_upload import get_valid_token
        token = get_valid_token(client_id, client_secret, redirect_uri)
    except Exception as exc:
        return {'projects': [], 'message': f'Auth error: {exc}'}
    import requests as _requests
    _TC_MASTER = 'https://app.connect.trimble.com/tc/api/2.0'
    headers = {'Authorization': f'Bearer {token}'}
    bases = [_TC_MASTER]
    try:
        rr = _requests.get(f'{_TC_MASTER}/regions', headers=headers, timeout=15)
        if rr.ok:
            for region in rr.json():
                tc_api = region.get('tc-api', '').rstrip('/')
                if tc_api and tc_api not in bases:
                    bases.append(tc_api)
    except Exception:
        pass
    seen_ids: set = set()
    projects = []
    for base in bases:
        try:
            r = _requests.get(f'{base}/projects', headers=headers, timeout=15)
            if r.status_code == 200:
                data = r.json()
                items = data if isinstance(data, list) else data.get('projects', data.get('items', data.get('results', [])))
                if isinstance(items, list):
                    for p in items:
                        pid = p.get('id') or p.get('projectId', '')
                        name = p.get('name', '')
                        if pid and pid not in seen_ids:
                            seen_ids.add(pid)
                            projects.append({'id': pid, 'name': name})
        except Exception:
            pass
    if projects:
        return {'projects': projects}
    return {'projects': [], 'message': 'Project listing unavailable — enter project ID manually'}


@app.get('/trimble-folders')
def trimble_list_folders(project_id: str) -> dict:
    client_id     = os.environ.get('TRIMBLE_CLIENT_ID', '')
    client_secret = os.environ.get('TRIMBLE_CLIENT_SECRET', '')
    redirect_uri  = os.environ.get('TRIMBLE_REDIRECT_URI', 'http://localhost:8080')
    try:
        from trimble_upload import get_valid_token, _get_regional_base_url
        token = get_valid_token(client_id, client_secret, redirect_uri)
        base, _ = _get_regional_base_url(project_id, token)
    except Exception as exc:
        return {'folders': [], 'message': f'Auth/region error: {exc}'}
    import requests as _requests
    headers = {'Authorization': f'Bearer {token}'}
    try:
        rp = _requests.get(f'{base}/projects/{project_id}', headers=headers, timeout=15)
        if not rp.ok:
            return {'folders': [], 'message': f'Project unavailable ({rp.status_code})'}
        root_id = rp.json().get('rootId', '')
        if not root_id:
            return {'folders': [], 'message': 'Could not determine root folder ID — enter folder ID manually'}
        r2 = _requests.get(f'{base}/folders/{root_id}/items', headers=headers, timeout=15)
        if not r2.ok:
            return {'folders': [], 'message': f'Folder listing unavailable ({r2.status_code})'}
        items = r2.json()
        if isinstance(items, dict):
            items = items.get('list', items.get('items', items.get('children', [])))
        folders = [{'id': f.get('id') or f.get('folderId', ''),
                    'name': f.get('name', '')}
                   for f in items
                   if f.get('type', '').upper() == 'FOLDER'
                   and f.get('name')]
        if folders:
            return {'folders': folders, 'root_id': root_id}
        return {'folders': [], 'root_id': root_id, 'message': 'No folders found — enter folder ID manually'}
    except Exception as exc:
        return {'folders': [], 'message': f'Request failed: {exc}'}


@app.post('/sync/config')
def sync_write_config(req: SyncConfigRequest) -> dict:
    client_id    = os.environ.get('TRIMBLE_CLIENT_ID', '')
    redirect_uri = os.environ.get('TRIMBLE_REDIRECT_URI', 'http://localhost:8080')
    config_path   = _sync_config_path(req.project_id, req.folder_id)
    manifest_path = _sync_manifest_path(req.project_id, req.folder_id)
    log_path      = _sync_log_path(req.project_id, req.folder_id)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "trimble_connect": {
            "client_id":    client_id,
            "redirect_uri": redirect_uri,
            "project_id":   req.project_id,
            "folder_id":    req.folder_id,
        },
        "local_root":     req.local_root.replace("\\", "/"),
        "manifest_path":  str(manifest_path).replace("\\", "/"),
        "log_file":       str(log_path).replace("\\", "/"),
    }
    config_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
    return {
        "config_path":   str(config_path),
        "manifest_path": str(manifest_path),
        "log_path":      str(log_path),
    }


@app.get('/sync/config')
def sync_read_config(project_id: str, folder_id: str) -> dict:
    config_path = _sync_config_path(project_id, folder_id)
    if not config_path.exists():
        raise HTTPException(status_code=404, detail='Config not found')
    return json.loads(config_path.read_text(encoding='utf-8'))


@app.post('/sync/run')
def sync_run(req: SyncRunRequest) -> dict:
    if not _SYNC_SCRIPT.exists():
        raise HTTPException(status_code=503, detail=f'tc_sync.py not found at {_SYNC_SCRIPT}')
    if not Path(req.config_path).exists():
        raise HTTPException(status_code=404, detail=f'Config not found: {req.config_path}')
    cmd = [sys.executable, str(_SYNC_SCRIPT), "--config", req.config_path]
    if req.mode == "upload-only":
        cmd.append("--upload-only")
    elif req.mode == "download-only":
        cmd.append("--download-only")
    if req.dry_run:
        cmd.append("--dry-run")
    if req.force_upload_all:
        cmd.extend(["--force-upload", "--all"])
    elif req.force_upload_files:
        cmd.extend(["--force-upload"] + req.force_upload_files)
    if req.force_download_all:
        cmd.extend(["--force-download", "--all"])
    elif req.force_download_files:
        cmd.extend(["--force-download"] + req.force_download_files)
    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8'}
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                encoding='utf-8', errors='replace',
                                timeout=300, env=env)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail='Sync timed out after 300 s')
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f'Subprocess error: {exc}')
    if result.returncode != 0:
        return {
            "status": "error",
            "returncode": result.returncode,
            "stderr": result.stderr[-2000:] if result.stderr else "",
            "stdout": result.stdout[-2000:] if result.stdout else "",
        }
    try:
        cfg = json.loads(Path(req.config_path).read_text(encoding='utf-8'))
        log_file = Path(cfg.get("log_file", ""))
        if log_file.exists():
            lines = [l for l in log_file.read_text(encoding='utf-8').splitlines() if l.strip()]
            if lines:
                return {"status": "ok", "last_entry": json.loads(lines[-1])}
    except Exception:
        pass
    return {"status": "ok", "stdout": result.stdout[-2000:]}


@app.get('/sync/status')
def sync_status(project_id: str, folder_id: str) -> dict:
    log_path = _sync_log_path(project_id, folder_id)
    if not log_path.exists():
        return {"status": "no_log"}
    lines = [l for l in log_path.read_text(encoding='utf-8').splitlines() if l.strip()]
    if not lines:
        return {"status": "empty_log"}
    try:
        return {"status": "ok", "last_entry": json.loads(lines[-1])}
    except Exception:
        return {"status": "error", "raw": lines[-1]}


@app.get('/sync/log')
def sync_log(project_id: str, folder_id: str, n: int = 10) -> dict:
    log_path = _sync_log_path(project_id, folder_id)
    if not log_path.exists():
        return {"entries": []}
    lines = [l for l in log_path.read_text(encoding='utf-8').splitlines() if l.strip()]
    entries = []
    for line in lines[-n:]:
        try:
            entries.append(json.loads(line))
        except Exception:
            pass
    return {"entries": entries}


@app.post('/sync/create-folder')
def sync_create_folder(req: SyncCreateFolderRequest) -> dict:
    client_id     = os.environ.get('TRIMBLE_CLIENT_ID', '')
    client_secret = os.environ.get('TRIMBLE_CLIENT_SECRET', '')
    redirect_uri  = os.environ.get('TRIMBLE_REDIRECT_URI', 'http://localhost:8080')
    import requests as _requests
    try:
        from trimble_upload import get_valid_token, _get_regional_base_url
        token = get_valid_token(client_id, client_secret, redirect_uri)
        base, _ = _get_regional_base_url(req.project_id, token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f'Auth error: {exc}')
    r = _requests.post(
        f'{base}/folders',
        json={"name": req.folder_name, "parentId": req.parent_folder_id},
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        timeout=15,
    )
    if r.status_code == 201:
        data = r.json()
        return {"id": data.get("id"), "name": data.get("name"), "parentId": data.get("parentId")}
    raise HTTPException(status_code=r.status_code, detail=r.text[:500])


@app.get('/browse-folder')
def browse_folder() -> dict:
    try:
        result = subprocess.run(
            ['powershell', '-NonInteractive', '-Command',
             'Add-Type -AssemblyName System.Windows.Forms; '
             '$d = New-Object System.Windows.Forms.OpenFileDialog; '
             '$d.ValidateNames = $false; '
             '$d.CheckFileExists = $false; '
             '$d.CheckPathExists = $false; '
             '$d.FileName = "Mappe valgt"; '
             '$d.Title = "Velg mappe"; '
             'if ($d.ShowDialog() -eq "OK") { '
             '  $p = $d.FileName; '
             '  if ([System.IO.Directory]::Exists($p)) { $p } '
             '  else { [System.IO.Path]::GetDirectoryName($p) } '
             '} else { "" }'],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120,
        )
        return {'path': result.stdout.strip()}
    except subprocess.TimeoutExpired:
        return {'path': '', 'error': 'Dialog timed out — skriv inn stien manuelt'}
    except Exception as exc:
        return {'path': '', 'error': str(exc)}
