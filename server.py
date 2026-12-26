"""Standalone TC Sync server — minimal FastAPI wrapping tc_sync.py."""

import os
import sys
import json
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

_SYNC_DIR = Path(__file__).parent
# The zip for colleagues has the sync modules beside this file; in git they live in the master folder.
_CLIENT_DIR = _SYNC_DIR if (_SYNC_DIR / "tc_sync.py").exists() else _SYNC_DIR.parent / "Trimble_Connect_sync"
_SYNC_SCRIPT = _CLIENT_DIR / "tc_sync.py"
sys.path.insert(0, str(_CLIENT_DIR))

for _sub in ("configs", "manifests", "logs"):
    (_SYNC_DIR / _sub).mkdir(exist_ok=True)

app = FastAPI()


class MappingItem(BaseModel):
    label: str
    local_folder: str
    tc_folder_id: str
    manifest_path: str = ""
    log_file: str = ""


class SyncConfigRequest(BaseModel):
    project_id: str
    trimble_connect: dict          # {client_id, redirect_uri}
    mappings: list[MappingItem]


class SyncRunRequest(BaseModel):
    project_id: str
    mapping_index: int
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


def _sync_config_path(project_id: str) -> Path:
    safe = project_id.replace("/", "_")
    return _SYNC_DIR / "configs" / f"{safe}.json"


def _sync_manifest_path(project_id: str, folder_id: str) -> Path:
    safe = f"{project_id}-{folder_id}".replace("/", "_")
    return _SYNC_DIR / "manifests" / f"{safe}.json"


def _sync_log_path(project_id: str, folder_id: str) -> Path:
    safe = f"{project_id}-{folder_id}".replace("/", "_")
    return _SYNC_DIR / "logs" / f"{safe}.jsonl"


def _migrate_config(raw: dict, project_id: str, token: str, base: str) -> dict:
    """Convert old flat config format to new multi-mapping format."""
    if "mappings" in raw:
        return raw
    import requests as _requests
    folder_id = raw["trimble_connect"]["folder_id"]
    label = folder_id
    try:
        r = _requests.get(
            f"{base}/folders/{folder_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        if r.ok:
            label = r.json().get("name", folder_id)
    except Exception:
        pass
    return {
        "project_id": project_id,
        "trimble_connect": {
            "client_id":    raw["trimble_connect"].get("client_id", ""),
            "redirect_uri": raw["trimble_connect"].get("redirect_uri", "http://localhost:8080"),
        },
        "mappings": [
            {
                "label":         label,
                "local_folder":  raw.get("local_root", ""),
                "tc_folder_id":  folder_id,
                "manifest_path": raw.get("manifest_path", ""),
                "log_file":      raw.get("log_file", ""),
            }
        ],
    }


def _get_auth(project_id: str):
    """Return (token, base_url). Raises on failure."""
    client_id     = os.environ.get("TRIMBLE_CLIENT_ID", "")
    client_secret = os.environ.get("TRIMBLE_CLIENT_SECRET", "")
    redirect_uri  = os.environ.get("TRIMBLE_REDIRECT_URI", "http://localhost:8080")
    from trimble_upload import get_valid_token, _get_regional_base_url
    token = get_valid_token(client_id, client_secret, redirect_uri)
    base, _ = _get_regional_base_url(project_id, token)
    return token, base


@app.get("/")
def index():
    html = (_SYNC_DIR / "ui.html").read_text(encoding="utf-8")
    return HTMLResponse(content=html)


@app.get("/trimble-projects")
def trimble_list_projects() -> dict:
    client_id     = os.environ.get("TRIMBLE_CLIENT_ID", "")
    client_secret = os.environ.get("TRIMBLE_CLIENT_SECRET", "")
    redirect_uri  = os.environ.get("TRIMBLE_REDIRECT_URI", "http://localhost:8080")
    try:
        from trimble_upload import get_valid_token
        token = get_valid_token(client_id, client_secret, redirect_uri)
    except Exception as exc:
        return {"projects": [], "message": f"Auth error: {exc}"}
    import requests as _requests
    _TC_MASTER = "https://app.connect.trimble.com/tc/api/2.0"
    headers = {"Authorization": f"Bearer {token}"}
    bases = [_TC_MASTER]
    try:
        rr = _requests.get(f"{_TC_MASTER}/regions", headers=headers, timeout=15)
        if rr.ok:
            for region in rr.json():
                tc_api = region.get("tc-api", "").rstrip("/")
                if tc_api and tc_api not in bases:
                    bases.append(tc_api)
    except Exception:
        pass
    seen_ids: set = set()
    projects = []
    for base in bases:
        try:
            r = _requests.get(f"{base}/projects", headers=headers, timeout=15)
            if r.status_code == 200:
                data = r.json()
                items = data if isinstance(data, list) else data.get(
                    "projects", data.get("items", data.get("results", []))
                )
                if isinstance(items, list):
                    for p in items:
                        pid = p.get("id") or p.get("projectId", "")
                        name = p.get("name", "")
                        if pid and pid not in seen_ids:
                            seen_ids.add(pid)
                            projects.append({"id": pid, "name": name})
        except Exception:
            pass
    if projects:
        return {"projects": projects}
    return {"projects": [], "message": "Project listing unavailable — enter project ID manually"}


@app.get("/trimble-folders")
def trimble_list_folders(project_id: str) -> dict:
    client_id     = os.environ.get("TRIMBLE_CLIENT_ID", "")
    client_secret = os.environ.get("TRIMBLE_CLIENT_SECRET", "")
    redirect_uri  = os.environ.get("TRIMBLE_REDIRECT_URI", "http://localhost:8080")
    try:
        from trimble_upload import get_valid_token, _get_regional_base_url
        token = get_valid_token(client_id, client_secret, redirect_uri)
        base, _ = _get_regional_base_url(project_id, token)
    except Exception as exc:
        return {"folders": [], "message": f"Auth/region error: {exc}"}
    import requests as _requests
    headers = {"Authorization": f"Bearer {token}"}
    try:
        rp = _requests.get(f"{base}/projects/{project_id}", headers=headers, timeout=15)
        if not rp.ok:
            return {"folders": [], "message": f"Project unavailable ({rp.status_code})"}
        root_id = rp.json().get("rootId", "")
        if not root_id:
            return {"folders": [], "message": "Could not determine root folder ID — enter folder ID manually"}
        r2 = _requests.get(f"{base}/folders/{root_id}/items", headers=headers, timeout=15)
        if not r2.ok:
            return {"folders": [], "message": f"Folder listing unavailable ({r2.status_code})"}
        items = r2.json()
        if isinstance(items, dict):
            items = items.get("list", items.get("items", items.get("children", [])))
        folders = [
            {"id": f.get("id") or f.get("folderId", ""), "name": f.get("name", "")}
            for f in items
            if f.get("type", "").upper() == "FOLDER" and f.get("name")
        ]
        if folders:
            return {"folders": folders, "root_id": root_id}
        return {"folders": [], "root_id": root_id, "message": "No folders found — enter folder ID manually"}
    except Exception as exc:
        return {"folders": [], "message": f"Request failed: {exc}"}


@app.get("/trimble-folders-all")
def trimble_list_folders_all(project_id: str) -> dict:
    """BFS walk from project root; returns all folders with slash-joined path strings. Capped at 200."""
    try:
        token, base = _get_auth(project_id)
    except Exception as exc:
        return {"folders": [], "message": f"Auth/region error: {exc}"}
    import requests as _requests
    headers = {"Authorization": f"Bearer {token}"}
    try:
        rp = _requests.get(f"{base}/projects/{project_id}", headers=headers, timeout=15)
        if not rp.ok:
            return {"folders": [], "message": f"Project unavailable ({rp.status_code})"}
        root_id = rp.json().get("rootId", "")
        if not root_id:
            return {"folders": [], "message": "Could not determine root folder ID"}
    except Exception as exc:
        return {"folders": [], "message": f"Request failed: {exc}"}

    result = []
    queue = [(root_id, "")]
    while queue and len(result) < 200:
        folder_id, parent_path = queue.pop(0)
        try:
            r = _requests.get(f"{base}/folders/{folder_id}/items", headers=headers, timeout=15)
            if not r.ok:
                continue
            items = r.json()
            if isinstance(items, dict):
                items = items.get("list", items.get("items", items.get("children", [])))
        except Exception:
            continue
        for item in items:
            if item.get("type", "").upper() != "FOLDER":
                continue
            name = item.get("name", "")
            fid = item.get("id", "")
            if not name or not fid:
                continue
            path = f"{parent_path} / {name}" if parent_path else name
            result.append({"id": fid, "name": name, "path": path})
            queue.append((fid, path))

    return {"folders": result, "root_id": root_id}


@app.get("/sync/config")
def sync_read_config(project_id: str) -> dict:
    config_path = _sync_config_path(project_id)
    if not config_path.exists():
        return {"project_id": project_id, "mappings": [], "trimble_connect": {}}
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if "local_root" in raw:
        # Old format — migrate
        try:
            token, base = _get_auth(project_id)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Auth error during migration: {exc}")
        migrated = _migrate_config(raw, project_id, token, base)
        config_path.write_text(json.dumps(migrated, indent=2, ensure_ascii=False), encoding="utf-8")
        return migrated
    return raw


@app.post("/sync/config")
def sync_write_config(req: SyncConfigRequest) -> dict:
    config_path = _sync_config_path(req.project_id)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    client_id    = os.environ.get("TRIMBLE_CLIENT_ID", "")
    redirect_uri = os.environ.get("TRIMBLE_REDIRECT_URI", "http://localhost:8080")
    tc = {
        "client_id":    req.trimble_connect.get("client_id") or client_id,
        "redirect_uri": req.trimble_connect.get("redirect_uri") or redirect_uri,
    }
    mappings = []
    for m in req.mappings:
        manifest_path = m.manifest_path or str(_sync_manifest_path(req.project_id, m.tc_folder_id))
        log_file      = m.log_file      or str(_sync_log_path(req.project_id, m.tc_folder_id))
        Path(manifest_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        mappings.append({
            "label":         m.label,
            "local_folder":  m.local_folder.replace("\\", "/"),
            "tc_folder_id":  m.tc_folder_id,
            "manifest_path": manifest_path.replace("\\", "/"),
            "log_file":      log_file.replace("\\", "/"),
        })
    payload = {
        "project_id":      req.project_id,
        "trimble_connect": tc,
        "mappings":        mappings,
    }
    config_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"config_path": str(config_path), "mapping_count": len(mappings)}


_RUN_TIMEOUT_S = 6 * 3600  # large files take time
_KEEPALIVE_S = 15


@app.post("/sync/run")
def sync_run(req: SyncRunRequest) -> StreamingResponse:
    if not _SYNC_SCRIPT.exists():
        raise HTTPException(status_code=503, detail=f"tc_sync.py not found at {_SYNC_SCRIPT}")
    config_path = _sync_config_path(req.project_id)
    if not config_path.exists():
        raise HTTPException(status_code=404, detail=f"Config not found for project {req.project_id}")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    mappings = config.get("mappings", [])
    if req.mapping_index >= len(mappings) or req.mapping_index < 0:
        raise HTTPException(status_code=400, detail=f"mapping_index {req.mapping_index} out of range ({len(mappings)} mappings)")
    mapping = mappings[req.mapping_index]
    run_start = datetime.now(timezone.utc)

    cmd = [
        sys.executable, str(_SYNC_SCRIPT),
        "--config", str(config_path),
        "--mapping-index", str(req.mapping_index),
    ]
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

    # The browser gives up on a request that is silent for some minutes. Send a space now and then
    # (valid before JSON) until the result is ready. The sync runs on if the page is closed.
    answer = {}

    def work():
        try:
            answer.update(_run_mapping(cmd, req, mapping, run_start))
        except Exception as exc:
            answer.update({"status": "error", "entries": [], "detail": f"{type(exc).__name__}: {exc}"})

    thread = threading.Thread(target=work)
    thread.start()

    def body():
        while True:
            thread.join(_KEEPALIVE_S)
            if not thread.is_alive():
                break
            yield " "
        yield json.dumps(answer)

    return StreamingResponse(body(), media_type="application/json")


def _run_mapping(cmd: list, req: SyncRunRequest, mapping: dict, run_start: datetime) -> dict:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=_RUN_TIMEOUT_S, env=env)

    label = mapping.get("label", "")
    log_file = Path(mapping.get("log_file", ""))

    if result.returncode != 0:
        entries = []
        if log_file.exists():
            entries = _read_log_since(log_file, run_start, label)
        entries.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "type": "error",
            "mapping_label": label,
            "action": "ERROR",
            "stderr": result.stderr[-1000:] if result.stderr else "",
        })
        return {"status": "error", "entries": entries, "mapping_label": label}

    if req.dry_run and result.stdout:
        return {
            "status": "ok",
            "entries": [],
            "stdout": result.stdout,
            "mapping_label": label,
        }

    entries = []
    if log_file.exists():
        entries = _read_log_since(log_file, run_start, label)
    return {"status": "ok", "entries": entries, "mapping_label": label}


def _read_log_since(log_file: Path, since: datetime, label: str) -> list:
    """Read JSONL log entries written at or after `since`."""
    entries = []
    try:
        lines = [l for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        for line in lines:
            try:
                e = json.loads(line)
                ts_str = e.get("timestamp", "")
                if ts_str:
                    ts = datetime.fromisoformat(ts_str)
                    if ts.tzinfo is None:
                        from datetime import timezone as _tz
                        ts = ts.replace(tzinfo=_tz.utc)
                    if ts >= since:
                        entries.append(e)
            except Exception:
                pass
    except Exception:
        pass
    return entries


@app.post("/sync/create-folder")
def sync_create_folder(req: SyncCreateFolderRequest) -> dict:
    client_id     = os.environ.get("TRIMBLE_CLIENT_ID", "")
    client_secret = os.environ.get("TRIMBLE_CLIENT_SECRET", "")
    redirect_uri  = os.environ.get("TRIMBLE_REDIRECT_URI", "http://localhost:8080")
    import requests as _requests
    try:
        from trimble_upload import get_valid_token, _get_regional_base_url
        token = get_valid_token(client_id, client_secret, redirect_uri)
        base, _ = _get_regional_base_url(req.project_id, token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Auth error: {exc}")
    r = _requests.post(
        f"{base}/folders",
        json={"name": req.folder_name, "parentId": req.parent_folder_id},
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        timeout=15,
    )
    if r.status_code == 201:
        data = r.json()
        return {"id": data.get("id"), "name": data.get("name"), "parentId": data.get("parentId")}
    raise HTTPException(status_code=r.status_code, detail=r.text[:500])


@app.get("/browse-folder")
def browse_folder() -> dict:
    try:
        result = subprocess.run(
            ["powershell", "-NonInteractive", "-Command",
             "Add-Type -AssemblyName System.Windows.Forms; "
             "$d = New-Object System.Windows.Forms.OpenFileDialog; "
             "$d.ValidateNames = $false; "
             "$d.CheckFileExists = $false; "
             "$d.CheckPathExists = $false; "
             "$d.FileName = \"Mappe valgt\"; "
             "$d.Title = \"Velg mappe\"; "
             "if ($d.ShowDialog() -eq \"OK\") { "
             "  $p = $d.FileName; "
             "  if ([System.IO.Directory]::Exists($p)) { $p } "
             "  else { [System.IO.Path]::GetDirectoryName($p) } "
             "} else { \"\" }"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        return {"path": result.stdout.strip()}
    except subprocess.TimeoutExpired:
        return {"path": "", "error": "Dialog timed out — skriv inn stien manuelt"}
    except Exception as exc:
        return {"path": "", "error": str(exc)}
