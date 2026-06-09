"""
tc_sync.py — Sync a local folder with a Trimble Connect project folder.

Walks both sides, computes the minimal set of actions, and executes them.
Designed to run as a scheduled task. Invoke with --dry-run to preview.

Usage:
    python src/tc_sync.py --dry-run
    python src/tc_sync.py --config path/to/config.json
    python src/tc_sync.py --upload-only
    python src/tc_sync.py --reauth
"""

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# Reference scripts live in samples/ — add to path before importing.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests  # noqa: E402 — must follow sys.path setup
from trimble_upload import get_valid_token, _get_regional_base_url, upload_ifc
from trimble_download import _list_projects, _get_project_root_folder_id, _get_download_url, _download_file

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config(config_path: str) -> dict:
    """Load and validate config.json. Exits with code 1 if a required key is missing."""
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        logging.critical("Config file not found: %s", config_path)
        sys.exit(1)
    except json.JSONDecodeError as e:
        logging.critical("Config file is not valid JSON: %s", e)
        sys.exit(1)

    required_top = ["local_root", "manifest_path", "log_file"]
    for key in required_top:
        if key not in cfg:
            logging.critical("Config missing required key: %s", key)
            sys.exit(1)

    tc = cfg.get("trimble_connect")
    if not isinstance(tc, dict):
        logging.critical("Config missing required section: trimble_connect")
        sys.exit(1)

    required_tc = ["project_id", "client_id", "redirect_uri"]
    for key in required_tc:
        if key not in tc:
            logging.critical("Config missing required key: trimble_connect.%s", key)
            sys.exit(1)

    return cfg


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def load_manifest(manifest_path: str) -> dict:
    """Load manifest; return an empty first-run manifest if the file does not exist."""
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"version": 1, "last_sync": None, "files": {}}
    # json.JSONDecodeError is intentionally not caught — a corrupt manifest aborts the run.


def save_manifest(manifest: dict, manifest_path: str) -> None:
    """Atomic manifest write via .tmp → os.replace. Never call in dry-run mode."""
    manifest["last_sync"] = datetime.now(timezone.utc).isoformat()
    tmp_path = manifest_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp_path, manifest_path)


def write_run_log(cfg: dict, stats: dict, mode: str) -> None:
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        **stats,
    }
    with open(cfg["log_file"], "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


# ---------------------------------------------------------------------------
# Tree walks
# ---------------------------------------------------------------------------

def walk_local_tree(local_root: str) -> dict:
    """Return {rel_path: {"abs_path": str, "mtime": float, "size": int}} for all files under local_root."""
    result = {}
    for dirpath, dirnames, filenames in os.walk(local_root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            abs_path = os.path.join(dirpath, name)
            try:
                st = os.stat(abs_path)
            except OSError as e:
                logging.warning("Could not stat %s: %s", abs_path, e)
                continue
            rel_path = os.path.relpath(abs_path, local_root).replace(os.sep, "/")
            result[rel_path] = {"abs_path": abs_path, "mtime": st.st_mtime, "size": st.st_size}
    return result


def _list_all_folder_items(folder_id: str, base: str, token: str) -> tuple:
    """Return (subfolders, all_files) for any folder. All file types returned."""
    headers = {"Authorization": f"Bearer {token}"}
    try:
        r = requests.get(f"{base}/folders/{folder_id}/items", headers=headers)
    except Exception as e:
        logging.warning("Exception listing folder %s: %s", folder_id, e)
        return [], []
    if not r.ok:
        logging.warning("Folder listing failed %s: %s %s", folder_id, r.status_code, r.text[:500])
        return [], []
    items = r.json()
    subfolders = [i for i in items if i.get("type", "").upper() == "FOLDER"]
    files = [i for i in items if i.get("type", "").upper() == "FILE"]
    return subfolders, files


def walk_tc_tree(folder_id: str, base_url: str, token: str,
                 prefix: str = "", _folder_map: dict = None) -> tuple:
    """
    Recursively walk a TC folder tree.
    Returns (files, folder_map) where:
      files: {rel_path: {file_id, version_id, folder_id, size}}
      folder_map: {rel_dir: tc_folder_id} — populated as subfolders are visited
    The root folder mapping ("" → root_folder_id) must be added by the caller.
    """
    if _folder_map is None:
        _folder_map = {}
    result = {}
    subfolders, files = _list_all_folder_items(folder_id, base_url, token)

    for f in files:
        rel_path = prefix + f["name"]
        result[rel_path] = {
            "file_id": f["id"],
            "version_id": f["versionId"],
            "folder_id": folder_id,
            "size": f["size"],
        }

    for subfolder in subfolders:
        subfolder_rel_dir = prefix + subfolder["name"]
        _folder_map[subfolder_rel_dir] = subfolder["id"]
        sub_files, _ = walk_tc_tree(
            subfolder["id"], base_url, token,
            prefix=prefix + subfolder["name"] + "/",
            _folder_map=_folder_map,
        )
        result.update(sub_files)

    return result, _folder_map


# ---------------------------------------------------------------------------
# Sync decision logic
# ---------------------------------------------------------------------------

def compute_sync_decisions(
    local_files: dict, tc_files: dict, manifest: dict,
    force_upload_all: bool = False, force_upload_files: frozenset = frozenset(),
    force_download_all: bool = False, force_download_files: frozenset = frozenset(),
) -> list:
    """Apply sync decision rules. Return [(action, rel_path, details), ...]."""
    all_paths = sorted(set(local_files) | set(tc_files))
    decisions = []

    for rel_path in all_paths:
        in_local = rel_path in local_files
        in_tc = rel_path in tc_files
        entry = manifest["files"].get(rel_path)

        do_force_upload = force_upload_all or rel_path in force_upload_files
        do_force_download = force_download_all or rel_path in force_download_files

        if in_local and not in_tc:
            if do_force_upload or not entry:
                action = "upload"
                details = {
                    "abs_path": local_files[rel_path]["abs_path"],
                    "mtime": local_files[rel_path]["mtime"],
                    "size": local_files[rel_path]["size"],
                }
            else:
                action = "skip"
                details = {}

        elif not in_local and in_tc:
            if do_force_download or not entry:
                action = "download"
                details = {
                    "file_id": tc_files[rel_path]["file_id"],
                    "version_id": tc_files[rel_path]["version_id"],
                    "folder_id": tc_files[rel_path]["folder_id"],
                    "size": tc_files[rel_path]["size"],
                }
            else:
                action = "skip"
                details = {}

        else:  # present on both sides
            if do_force_upload:
                action = "upload"
                details = {
                    "abs_path": local_files[rel_path]["abs_path"],
                    "mtime": local_files[rel_path]["mtime"],
                    "size": local_files[rel_path]["size"],
                }
            elif do_force_download:
                action = "download"
                details = {
                    "file_id": tc_files[rel_path]["file_id"],
                    "version_id": tc_files[rel_path]["version_id"],
                    "folder_id": tc_files[rel_path]["folder_id"],
                    "size": tc_files[rel_path]["size"],
                }
            elif entry is None:
                action = "upload"
                details = {
                    "abs_path": local_files[rel_path]["abs_path"],
                    "mtime": local_files[rel_path]["mtime"],
                    "size": local_files[rel_path]["size"],
                }
            else:
                local_mtime_changed = local_files[rel_path]["mtime"] != entry["local_mtime"]
                local_size_changed = (
                    "local_size" in entry
                    and local_files[rel_path]["size"] != entry["local_size"]
                )
                local_changed = local_mtime_changed or local_size_changed
                tc_changed = tc_files[rel_path]["version_id"] != entry["tc_version_id"]

                if local_changed and tc_changed:
                    action = "conflict"
                    details = {
                        "local_mtime": local_files[rel_path]["mtime"],
                        "tc_version_id": tc_files[rel_path]["version_id"],
                        "abs_path": local_files[rel_path]["abs_path"],
                        "file_id": tc_files[rel_path]["file_id"],
                        "folder_id": tc_files[rel_path]["folder_id"],
                    }
                elif local_changed:
                    action = "upload"
                    details = {
                        "abs_path": local_files[rel_path]["abs_path"],
                        "mtime": local_files[rel_path]["mtime"],
                        "size": local_files[rel_path]["size"],
                    }
                elif tc_changed:
                    action = "download"
                    details = {
                        "file_id": tc_files[rel_path]["file_id"],
                        "version_id": tc_files[rel_path]["version_id"],
                        "folder_id": tc_files[rel_path]["folder_id"],
                        "size": tc_files[rel_path]["size"],
                    }
                else:
                    action = "skip"
                    details = {}

        decisions.append((action, rel_path, details))

    return decisions


# ---------------------------------------------------------------------------
# Action stubs
# ---------------------------------------------------------------------------

def upload_file(rel_path: str, local_path: str, folder_id: str, base_url: str,
                token: str, cfg: dict, dry_run: bool = False) -> "dict | None":
    """
    Upload a local file to TC.
    Returns {"tc_file_id": str, "tc_version_id": str} on success.
    Returns None in dry-run.
    Raises NotImplementedError if file > 5 MB (caught by execute_decisions).
    Raises other exceptions on API failure (caught by execute_decisions).
    """
    if dry_run:
        logging.info("[DRY-RUN] Would upload: %s", rel_path)
        return None

    # upload_ifc reads config["trimble_connect"]["folder_id"] as the TC parent.
    # Inject the resolved folder_id for this file's actual parent directory.
    upload_cfg = {**cfg, "trimble_connect": {**cfg["trimble_connect"], "folder_id": folder_id}}

    result = upload_ifc(Path(local_path), upload_cfg, token)
    # Commit response uses "id" for file ID. Version field may be "versionId" or "versionNumber"
    # depending on TC API endpoint — try both.
    tc_version_id = result.get("versionId") or result.get("versionNumber", "")
    logging.info("Uploaded: %s → TC file id %s", rel_path, result["id"])
    return {"tc_file_id": result["id"], "tc_version_id": tc_version_id}


def download_file(rel_path: str, file_id: str, version_id: str, local_path: str,
                  base_url: str, token: str, dry_run: bool = False) -> None:
    if dry_run:
        logging.info("[DRY-RUN] Would download: %s", rel_path)
        return
    download_url = _get_download_url(file_id, version_id, base_url, token)
    if download_url is None:
        raise RuntimeError(f"Could not get download URL for {rel_path} (file_id={file_id})")
    file_name = rel_path.rsplit("/", 1)[-1]
    bytes_written = _download_file(download_url, Path(local_path), file_name)
    logging.info("Downloaded: %s (%d bytes)", rel_path, bytes_written)


def create_tc_folder(folder_name: str, parent_folder_id: str, base_url: str,
                     token: str, dry_run: bool = False) -> "str | None":
    """Create a TC folder. Returns the new folder's id, or None in dry-run."""
    if dry_run:
        logging.info("[DRY-RUN] Would create TC folder: %s (parent: %s)", folder_name, parent_folder_id)
        return None
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"name": folder_name, "parentId": parent_folder_id}
    try:
        r = requests.post(f"{base_url}/folders", headers=headers, json=payload)
    except Exception as e:
        logging.error("Exception creating TC folder '%s': %s", folder_name, e)
        raise
    if not r.ok:
        logging.error(
            "TC folder creation failed for '%s': %s %s",
            folder_name, r.status_code, r.text[:500],
        )
        r.raise_for_status()
    data = r.json()
    logging.info("Created TC folder: %s (id: %s)", folder_name, data["id"])
    return data["id"]


def _ensure_tc_folder_path(rel_dir: str, tc_root_folder_id: str, base_url: str,
                            token: str, tc_folder_cache: dict,
                            dry_run: bool = False) -> "str | None":
    """
    Ensure the TC folder path exists, creating missing folders level by level.
    Returns the TC folder ID of the leaf directory, or None in dry-run.
    rel_dir: forward-slash relative dir, e.g. "drawings/arch". "" means the root.
    tc_folder_cache: {rel_dir: tc_folder_id}, modified in place.
    """
    if not rel_dir:
        return tc_root_folder_id

    if rel_dir in tc_folder_cache:
        return tc_folder_cache[rel_dir]

    segments = rel_dir.split("/")
    current_folder_id = tc_root_folder_id
    for i, segment in enumerate(segments):
        partial = "/".join(segments[: i + 1])
        if partial in tc_folder_cache:
            current_folder_id = tc_folder_cache[partial]
        else:
            new_id = create_tc_folder(segment, current_folder_id, base_url, token, dry_run=dry_run)
            if new_id is None:
                return None  # dry-run path — no ID available
            tc_folder_cache[partial] = new_id
            current_folder_id = new_id

    return current_folder_id


def create_local_dir(dir_path: str, dry_run: bool = False) -> None:
    if dry_run:
        logging.info("[DRY-RUN] Would create local directory: %s", dir_path)
        return
    os.makedirs(dir_path, exist_ok=True)
    logging.info("Created local directory: %s", dir_path)


def handle_conflict(rel_path: str, local_path: str, file_id: str, version_id: str,
                    base_url: str, token: str, dry_run: bool = False) -> None:
    """Rename local file to '<stem> (local conflict YYYY-MM-DD)<ext>', download TC version."""
    stem = Path(local_path).stem
    ext = Path(local_path).suffix
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conflict_name = f"{stem} (local conflict {date_str}){ext}"
    conflict_path = str(Path(local_path).parent / conflict_name)
    file_name = rel_path.rsplit("/", 1)[-1]

    if dry_run:
        logging.warning(
            "[DRY-RUN] Conflict: %s — would rename local to '%s' and download TC version",
            rel_path, conflict_name,
        )
        return

    os.rename(local_path, conflict_path)
    logging.warning("Conflict: renamed local %s → %s", rel_path, conflict_name)

    download_url = _get_download_url(file_id, version_id, base_url, token)
    if download_url is None:
        raise RuntimeError(
            f"Could not get TC download URL for conflict resolution of {rel_path}. "
            f"Local copy preserved as: {conflict_name}"
        )

    _download_file(download_url, Path(local_path), file_name)
    logging.info("Downloaded TC version for conflict: %s", rel_path)


# ---------------------------------------------------------------------------
# Decision execution
# ---------------------------------------------------------------------------

def execute_decisions(decisions: list, cfg: dict, manifest: dict, token: str, base_url: str,
                      tc_root_folder_id: str, tc_folder_cache: dict,
                      upload_only: bool, download_only: bool, dry_run: bool) -> dict:
    """Dispatch each decision. Returns stats dict. Updates manifest in place for uploads."""
    stats = {
        "uploaded": 0,
        "downloaded": 0,
        "skipped": 0,
        "conflicts": 0,
        "errors": 0,
        "large_skipped": 0,
    }

    for action, rel_path, details in decisions:

        if action == "upload":
            if download_only:
                stats["skipped"] += 1
                continue
            rel_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
            try:
                parent_folder_id = _ensure_tc_folder_path(
                    rel_dir, tc_root_folder_id, base_url, token, tc_folder_cache, dry_run=dry_run
                )
                result = upload_file(
                    rel_path,
                    details["abs_path"],
                    parent_folder_id or tc_root_folder_id,
                    base_url,
                    token,
                    cfg,
                    dry_run=dry_run,
                )
                if result:  # None in dry-run — manifest not updated in dry-run
                    manifest["files"][rel_path] = {
                        "tc_file_id": result["tc_file_id"],
                        "tc_version_id": result["tc_version_id"],
                        "local_mtime": details["mtime"],
                        "local_size": details["size"],
                        "last_synced": datetime.now(timezone.utc).isoformat(),
                    }
                stats["uploaded"] += 1
            except NotImplementedError:
                logging.warning("File >5 MB, skipping: %s", rel_path)
                stats["large_skipped"] += 1
            except Exception as exc:
                logging.error("Upload failed for %s: %s", rel_path, exc)
                stats["errors"] += 1

        elif action == "download":
            if upload_only:
                stats["skipped"] += 1
                continue
            try:
                local_path = os.path.join(cfg["local_root"], rel_path.replace("/", os.sep))
                download_file(
                    rel_path,
                    details["file_id"],
                    details["version_id"],
                    local_path,
                    base_url,
                    token,
                    dry_run=dry_run,
                )
                if not dry_run:
                    st = os.stat(local_path)
                    manifest["files"][rel_path] = {
                        "tc_file_id": details["file_id"],
                        "tc_version_id": details["version_id"],
                        "local_mtime": st.st_mtime,
                        "local_size": st.st_size,
                        "last_synced": datetime.now(timezone.utc).isoformat(),
                    }
                stats["downloaded"] += 1
            except Exception as exc:
                logging.error("Download failed for %s: %s", rel_path, exc)
                stats["errors"] += 1

        elif action == "conflict":
            if upload_only or download_only:
                stats["skipped"] += 1
                continue
            try:
                local_path = os.path.join(cfg["local_root"], rel_path.replace("/", os.sep))
                handle_conflict(
                    rel_path,
                    local_path,
                    details.get("file_id", ""),
                    details.get("tc_version_id", ""),
                    base_url,
                    token,
                    dry_run=dry_run,
                )
                if not dry_run:
                    st = os.stat(local_path)
                    manifest["files"][rel_path] = {
                        "tc_file_id": details.get("file_id", ""),
                        "tc_version_id": details.get("tc_version_id", ""),
                        "local_mtime": st.st_mtime,
                        "local_size": st.st_size,
                        "last_synced": datetime.now(timezone.utc).isoformat(),
                    }
                stats["conflicts"] += 1
            except Exception as exc:
                logging.error("Conflict handling failed for %s: %s", rel_path, exc)
                stats["errors"] += 1

        elif action == "skip":
            stats["skipped"] += 1

    return stats


# ---------------------------------------------------------------------------
# Dry-run output
# ---------------------------------------------------------------------------

def _print_dry_run_summary(decisions: list, cfg: dict) -> None:
    """Print a human-readable dry-run decision list to stdout."""
    print("")
    print("DRY-RUN — tc-sync decisions")
    print(f"  local_root: {cfg['local_root']}")
    print(f"  tc_project: {cfg['trimble_connect']['project_id']}")
    print("")

    counts = {"upload": 0, "download": 0, "conflict": 0, "skip": 0}

    for action, rel_path, details in decisions:
        counts[action] = counts.get(action, 0) + 1
        if action == "upload":
            print(f"  UPLOAD   {rel_path}")
        elif action == "download":
            print(f"  DOWNLOAD {rel_path}")
        elif action == "conflict":
            print(f"  CONFLICT {rel_path}  (local changed + TC changed)")
        elif action == "skip":
            print(f"  SKIP     {rel_path}")

    print("")
    print(
        f"  Summary: {counts['upload']} upload, {counts['download']} download, "
        f"{counts['conflict']} conflict, {counts['skip']} skip"
    )
    print("")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_project_root_folder(cfg: dict, token: str) -> str:
    """Resolve the TC root folder ID by searching _list_projects for the project."""
    project_id = cfg["trimble_connect"]["project_id"]
    logging.info("No folder_id in config — searching projects for root folder")
    projects = _list_projects(token)
    for project in projects:
        if project.get("id") == project_id or project.get("projectId") == project_id:
            root_id = _get_project_root_folder_id(project, "", token)
            if root_id:
                return root_id
            logging.critical("Project found but rootId is missing for project_id: %s", project_id)
            sys.exit(1)
    logging.critical("Project not found in any TC region for project_id: %s", project_id)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Sync a local folder with Trimble Connect.")
    parser.add_argument("--config", default="config.json", help="Path to config file")
    parser.add_argument("--dry-run", action="store_true", help="Preview decisions without writing")
    parser.add_argument("--reauth", action="store_true", help="Force re-authentication")
    parser.add_argument("--upload-only", action="store_true", help="Suppress TC→local direction")
    parser.add_argument("--download-only", action="store_true", help="Suppress local→TC direction")
    parser.add_argument("--force-upload", nargs="*", metavar="FILE", default=None,
                        help="Re-upload FILE(s) ignoring manifest state; use with --all for every local file")
    parser.add_argument("--force-download", nargs="*", metavar="FILE", default=None,
                        help="Re-download FILE(s) ignoring manifest state; use with --all for every TC file")
    parser.add_argument("--all", action="store_true",
                        help="With --force-upload or --force-download: apply to all files (nuclear)")
    args = parser.parse_args()

    if args.all and args.force_upload is None and args.force_download is None:
        logging.critical("--all requires --force-upload or --force-download")
        sys.exit(1)
    if args.force_upload is not None and len(args.force_upload) == 0 and not args.all:
        logging.critical("--force-upload requires at least one FILE path, or add --all")
        sys.exit(1)
    if args.force_download is not None and len(args.force_download) == 0 and not args.all:
        logging.critical("--force-download requires at least one FILE path, or add --all")
        sys.exit(1)

    force_upload_all = args.force_upload is not None and args.all
    force_upload_files = frozenset(args.force_upload) if args.force_upload else frozenset()
    force_download_all = args.force_download is not None and args.all
    force_download_files = frozenset(args.force_download) if args.force_download else frozenset()

    cfg = load_config(args.config)

    client_secret = os.environ.get("TRIMBLE_CLIENT_SECRET")
    if not client_secret:
        logging.critical("TRIMBLE_CLIENT_SECRET environment variable is not set")
        sys.exit(1)

    token = get_valid_token(
        client_id=cfg["trimble_connect"]["client_id"],
        client_secret=client_secret,
        redirect_uri=cfg["trimble_connect"]["redirect_uri"],
        force_reauth=args.reauth,
    )
    base_url, region = _get_regional_base_url(cfg["trimble_connect"]["project_id"], token)
    logging.info("Connected to TC region: %s", region)

    try:
        manifest = load_manifest(cfg["manifest_path"])
    except json.JSONDecodeError as e:
        logging.critical("Manifest file is corrupt — aborting: %s", e)
        sys.exit(1)

    local_files = walk_local_tree(cfg["local_root"])
    logging.info("Local files found: %d", len(local_files))

    tc_root_folder = cfg["trimble_connect"].get("folder_id") or _get_project_root_folder(cfg, token)
    tc_files, tc_folder_cache = walk_tc_tree(tc_root_folder, base_url, token)
    tc_folder_cache[""] = tc_root_folder
    logging.info("TC files found: %d", len(tc_files))

    decisions = compute_sync_decisions(
        local_files, tc_files, manifest,
        force_upload_all=force_upload_all,
        force_upload_files=force_upload_files,
        force_download_all=force_download_all,
        force_download_files=force_download_files,
    )

    if args.dry_run:
        _print_dry_run_summary(decisions, cfg)
        if not args.upload_only:
            for rel_dir in sorted(tc_folder_cache):
                if not rel_dir:
                    continue
                local_dir = os.path.join(cfg["local_root"], rel_dir.replace("/", os.sep))
                if not os.path.exists(local_dir):
                    print(f"  MKDIR    {rel_dir}")
    else:
        stats = execute_decisions(
            decisions,
            cfg,
            manifest,
            token,
            base_url,
            tc_root_folder_id=tc_root_folder,
            tc_folder_cache=tc_folder_cache,
            upload_only=args.upload_only,
            download_only=args.download_only,
            dry_run=False,
        )
        if not args.upload_only:
            for rel_dir in sorted(tc_folder_cache):
                if not rel_dir:
                    continue
                local_dir = os.path.join(cfg["local_root"], rel_dir.replace("/", os.sep))
                if not os.path.exists(local_dir):
                    os.makedirs(local_dir, exist_ok=True)
                    logging.info("Created local directory: %s", rel_dir)
        logging.info("Sync complete: %s", stats)
        save_manifest(manifest, cfg["manifest_path"])
        mode = "upload-only" if args.upload_only else "download-only" if args.download_only else "full"
        write_run_log(cfg, stats, mode)


if __name__ == "__main__":
    main()
