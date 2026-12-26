"""
trimble_download.py — Browse Trimble Connect projects and download IFC files.

Authentication: reuses get_valid_token and all auth infrastructure from
trimble_upload.py — no duplication.

Usage:
    python trimble_download.py
    python trimble_download.py --config path/to/config.json
    python trimble_download.py --output-dir C:/path/to/folder
    python trimble_download.py --reauth

NOTE: API endpoints below are assumptions based on Trimble Connect REST API v2
documentation. Flag any 4xx responses — the warning output includes status and
body to aid diagnosis and correction.
"""

import argparse
import getpass
import json
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

import requests

from trimble_upload import (
    TIMEOUT,
    TOKENS_FILE,
    _MASTER_BASE,
    _get_credentials,
    _get_regional_base_url,
    _load_config,
    get_valid_token,
)

SCRIPT_DIR = Path(__file__).parent


# ---------------------------------------------------------------------------
# Project listing
# ---------------------------------------------------------------------------

def _list_projects(token: str) -> list:
    """Return all Trimble Connect projects visible to the authenticated user.

    Always sweeps every regional endpoint from GET {_MASTER_BASE}/regions so
    that projects on non-North-American servers (e.g. Europe) are included.
    The master endpoint is also queried and merged. Results are deduplicated
    by project id.

    Returns:
        list of project dicts (each has at minimum "id" and "name").
    """
    headers = {"Authorization": f"Bearer {token}"}
    projects_by_id = {}

    # Fetch regions list — this is the authoritative source of all API bases
    try:
        r = requests.get(f"{_MASTER_BASE}/regions", headers=headers, timeout=TIMEOUT)
        if not r.ok:
            print(f"\nWARNING: Could not fetch regions ({r.status_code}): {r.text}")
            regions = []
        else:
            regions = r.json()
            if isinstance(regions, dict):
                regions = regions.get("regions", [])
    except Exception as e:
        print(f"\nWARNING: Exception fetching regions: {e}")
        regions = []

    # Build the set of API bases to query — include master so NA projects aren't missed
    bases_to_query = [_MASTER_BASE]
    for region in regions:
        # tc-api is the authoritative regional base; fall back to origin + path
        base = region.get("tc-api", "").rstrip("/")
        if not base:
            origin = region.get("origin", "")
            if origin.startswith("//"):
                origin = "https:" + origin
            if not origin:
                continue
            base = origin + "/tc/api/2.0"
        if base not in bases_to_query:
            bases_to_query.append(base)

    for base in bases_to_query:
        try:
            r = requests.get(f"{base}/projects", headers=headers, timeout=TIMEOUT)
            if not r.ok:
                # 401/403 on a regional endpoint just means no access there — not an error
                if r.status_code not in (401, 403):
                    print(f"\nWARNING: {base}/projects returned {r.status_code}: {r.text}")
                continue
            data = r.json()
            page = data if isinstance(data, list) else data.get("projects", [])
            for p in page:
                pid = p.get("id") or p.get("projectId")
                if pid and pid not in projects_by_id:
                    projects_by_id[pid] = p
        except Exception:
            continue

    return list(projects_by_id.values())


# ---------------------------------------------------------------------------
# Folder browsing
# ---------------------------------------------------------------------------

def _get_project_root_folder_id(project: dict, base: str, token: str,
                                debug: bool = False) -> str | None:
    """Return the root folder ID for a project.

    Reads project["rootId"]. If absent, prints available project keys as a
    WARNING to aid future debugging and returns None.
    """
    headers = {"Authorization": f"Bearer {token}"}

    if debug:
        print(f"\n[DEBUG] project dict: {json.dumps(project, indent=2, default=str)}")

    root = project.get("rootId")
    if root:
        return root

    print(f"\nWARNING: 'rootId' not found in project dict. "
          f"Available keys: {list(project.keys())}")
    return None


def _list_folder_contents(folder_id: str, base: str, token: str,
                          debug: bool = False) -> tuple:
    """Fetch subfolders and IFC files in a folder.

    Endpoint: GET {base}/folders/{folderId}/items
    Response is a plain JSON array. type == "FOLDER" for directories,
    type == "FILE" for files. hasChildren indicates a folder has subfolders.
    Fields carried per item: id, name, type, versionId, size.
    Returns (subfolders, ifc_files) — each a list of dicts.
    Prints a WARNING on unexpected status; returns ([], []) on failure.
    """
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{base}/folders/{folder_id}/items"

    try:
        r = requests.get(url, headers=headers, timeout=TIMEOUT)
    except Exception as e:
        print(f"\nWARNING: Exception fetching folder contents: {e}")
        return [], []

    if not r.ok:
        print(f"\nWARNING: {url} returned {r.status_code}: {r.text}")
        return [], []

    items = r.json()

    if debug and items:
        print(f"\n[DEBUG] raw item[0]: {json.dumps(items[0], indent=2, default=str)}")

    subfolders = []
    ifc_files  = []
    for item in items:
        item_type = item.get("type", "").upper()
        name = item.get("name", "")
        if item_type == "FOLDER":
            subfolders.append(item)
        elif item_type == "FILE" and name.lower().endswith(".ifc"):
            ifc_files.append(item)

    return subfolders, ifc_files


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------

def _get_download_url(file_id: str, version_id: str, base: str,
                      token: str) -> str | None:
    """Resolve the download URL for a file.

    Endpoint: GET {base}/files/fs/{fileId}/downloadurl?versionId={versionId}
    fileId and versionId come from item["id"] and item["versionId"].
    Returns the URL string from the JSON response body, or None on failure.
    Prints a WARNING with the full response body if the URL field is missing.
    """
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{base}/files/fs/{file_id}/downloadurl"
    params = {"versionId": version_id} if version_id else {}

    try:
        r = requests.get(url, headers=headers, params=params, timeout=TIMEOUT)
    except Exception as e:
        print(f"\nWARNING: Exception requesting download URL: {e}")
        return None

    if not r.ok:
        print(f"\nWARNING: {url} returned {r.status_code}: {r.text}")
        return None

    try:
        body = r.json()
    except Exception:
        print(f"\nWARNING: {url} response is not JSON: {r.text}")
        return None

    download_url = body.get("url") or body.get("downloadUrl")
    if not download_url:
        print(f"\nWARNING: download URL field not found in response body: {r.text}")
    return download_url


def _resolve_local_path(file_name: str, output_dir: Path) -> Path | None:
    """Determine local save path, prompting on conflict.

    Returns the resolved Path, or None if the user chose to skip.
    """
    dest = output_dir / file_name
    if not dest.exists():
        return dest

    print(f"\nFile already exists: {dest}")
    while True:
        choice = input("  [O]verwrite  [S]kip  [R]ename: ").strip().upper()
        if choice == "O":
            return dest
        if choice == "S":
            return None
        if choice == "R":
            stem = Path(file_name).stem
            ext  = Path(file_name).suffix
            i = 2
            while True:
                candidate = output_dir / f"{stem}_{i}{ext}"
                if not candidate.exists():
                    return candidate
                i += 1
        print("  Invalid choice — enter O, S, or R.")


def _download_file(download_url: str, dest: Path, file_name: str, before_replace=None) -> int:
    """Stream-download from download_url to dest.

    Shows percentage progress if Content-Length is present.
    before_replace: called when the download is complete, just before dest is written. An OSError
        from it stops the replacement.
    Returns the number of bytes written.
    Raises RuntimeError on HTTP or IO failure.
    """
    try:
        r = requests.get(download_url, stream=True, timeout=TIMEOUT)
    except Exception as e:
        raise RuntimeError(f"Download request failed: {e}")

    if not r.ok:
        raise RuntimeError(
            f"Download failed ({r.status_code}): {r.text}"
        )

    total = int(r.headers.get("Content-Length", 0))
    dest.parent.mkdir(parents=True, exist_ok=True)

    written = 0
    chunk_size = 64 * 1024

    try:
        tmp_fd, tmp_name = tempfile.mkstemp(dir=dest.parent, suffix=".part")
        tmp_path = Path(tmp_name)
        with open(tmp_fd, "wb") as f:
            for chunk in r.iter_content(chunk_size=chunk_size):
                if not chunk:
                    continue
                f.write(chunk)
                written += len(chunk)
                if total:
                    pct = written * 100 // total
                    print(f"\r  Downloading {file_name} … {pct}%", end="", flush=True)
        if total:
            print()  # newline after progress

        if before_replace:
            before_replace()
        # Atomic rename
        shutil.move(str(tmp_path), str(dest))
    except OSError as e:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Could not write '{dest}': {e}")

    return written


# ---------------------------------------------------------------------------
# Interactive browse loop
# ---------------------------------------------------------------------------

def _browse_and_select(projects: list, base_for_project,
                       token: str, debug: bool = False) -> tuple | None:
    """Interactive project → folder → file selection.

    Args:
        projects: list of project dicts.
        base_for_project: callable(project) -> (base_url, region_name)
        token: valid access token.
        debug: print raw API responses for diagnostic purposes.
    Returns:
        (file_item, project, base_url) tuple, or None if user quit.
    """
    # --- Project selection ---
    print("\nAvailable projects:")
    for i, p in enumerate(projects, 1):
        print(f"  [{i}] {p.get('name', p.get('id', '?'))}")

    while True:
        choice = input("\nEnter project number (or 0 to quit): ").strip()
        try:
            idx = int(choice)
        except ValueError:
            print(f"  Invalid input — enter a number.")
            continue
        if idx == 0:
            return None
        if not 1 <= idx <= len(projects):
            print(f"  Enter a number between 0 and {len(projects)}.")
            continue
        project = projects[idx - 1]
        break

    base, region_name = base_for_project(project)
    if region_name:
        print(f"  Region: {region_name}")

    root_id = _get_project_root_folder_id(project, base, token, debug=debug)
    if not root_id:
        print("\nERROR: Could not determine root folder for this project.")
        return None

    # --- Folder navigation ---
    # Stack: list of (folder_id, folder_name) — root at index 0
    nav_stack = [(root_id, project.get("name", "root"))]

    while True:
        folder_id, folder_name = nav_stack[-1]
        print(f"\n[{' / '.join(n for _, n in nav_stack)}]")

        subfolders, ifc_files = _list_folder_contents(folder_id, base, token, debug=debug)

        entries = []    # (label, kind, item)
        for f in subfolders:
            has_children = f.get("hasChildren", False)
            label = f.get("name", "?") + (" [+]" if has_children else "")
            entries.append((label, "folder", f))
        for f in ifc_files:
            size = f.get("size") or f.get("fileSize")
            size_str = f"  ({_fmt_size(size)})" if size else ""
            entries.append((f"{f.get('name', '?')}{size_str}", "file", f))

        at_root = len(nav_stack) == 1

        print(f"  [0] {'Quit' if at_root else 'Back'}")
        for i, (label, kind, _) in enumerate(entries, 1):
            tag = "[DIR] " if kind == "folder" else "      "
            print(f"  [{i}] {tag}{label}")

        if not entries:
            print("  (empty folder)")

        while True:
            choice = input("\nEnter number: ").strip()
            try:
                idx = int(choice)
            except ValueError:
                print(f"  Invalid input — enter a number.")
                continue

            if idx == 0:
                if at_root:
                    return None
                nav_stack.pop()
                break

            if not 1 <= idx <= len(entries):
                print(f"  Enter a number between 0 and {len(entries)}.")
                continue

            label, kind, item = entries[idx - 1]
            if kind == "folder":
                fid = item.get("id")
                fname = item.get("name", "?")
                nav_stack.append((fid, fname))
                break
            else:
                return item, project, base


def _fmt_size(size_bytes) -> str:
    """Format a byte count as a human-readable string."""
    try:
        n = int(size_bytes)
    except (TypeError, ValueError):
        return str(size_bytes)
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def _write_download_log(config: dict, run_record: dict) -> None:
    """Append a download run record to the log. Silent on failure."""
    import logger

    log_path = config.get("trimble_connect", {}).get("download_log_file") or \
               config.get("log_file")
    status_path = config.get("trimble_connect", {}).get("status_file") or \
                  config.get("status_file")

    if log_path:
        try:
            logger.write_log(run_record, Path(log_path))
        except RuntimeError:
            print(
                "\nWARNING: Download complete but log file could not be updated. "
                "The file was downloaded successfully."
            )

    if status_path:
        try:
            logger.update_status("trimble_download", run_record, Path(status_path))
        except RuntimeError:
            pass


# ---------------------------------------------------------------------------
# Main download flow
# ---------------------------------------------------------------------------

def download_ifc(config: dict, token: str, output_dir: Path | None = None,
                 debug: bool = False) -> None:
    """Interactive browse-and-download flow.

    Args:
        config: Loaded config dict with trimble_connect section.
        token: Valid access token.
        output_dir: Override download destination (from --output-dir CLI flag).
        debug: print raw API responses for diagnostic purposes.
    Raises:
        RuntimeError with plain-language message on fatal failure.
    """
    tc = config.get("trimble_connect", {})

    if output_dir is None:
        folder_str = tc.get("download_folder")
        if folder_str:
            output_dir = Path(folder_str)
        else:
            output_dir = SCRIPT_DIR / "downloads"

    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"Download folder: {output_dir}")

    print("\nFetching project list…")
    projects = _list_projects(token)
    if not projects:
        raise RuntimeError(
            "No Trimble Connect projects found for the authenticated user.\n"
            "Check that the token has project read access and that the account "
            "belongs to at least one project."
        )

    def base_for_project(project):
        pid = project.get("id") or project.get("projectId", "")
        return _get_regional_base_url(pid, token)

    result = _browse_and_select(projects, base_for_project, token, debug=debug)
    if result is None:
        print("Download cancelled.")
        return

    file_item, project, base = result

    file_name    = file_item.get("name", "download.ifc")
    file_size    = file_item.get("size")
    file_id      = file_item.get("id")
    version_id   = file_item.get("versionId", "")
    project_name = project.get("name", "")

    print(f"\nSelected: {file_name}")
    if file_size:
        print(f"Size:     {_fmt_size(file_size)}")

    if not file_id:
        raise RuntimeError(
            f"Could not determine fileId for '{file_name}'.\n"
            "Run with --debug to inspect the raw file object field names."
        )

    dest = _resolve_local_path(file_name, output_dir)
    if dest is None:
        print("Skipped.")
        return

    print(f"\nFetching download URL…")
    download_url = _get_download_url(file_id, version_id, base, token)
    if not download_url:
        raise RuntimeError(
            f"Could not retrieve a download URL for '{file_name}'.\n"
            "Check API endpoint assumptions in trimble_download.py "
            "(see _get_download_url)."
        )

    bytes_written = _download_file(download_url, dest, file_name)

    print(f"\nSaved to: {dest}")

    run_record = {
        "timestamp":       datetime.now().isoformat(timespec="seconds"),
        "user":            getpass.getuser(),
        "source":          "trimble_connect",
        "file_name":       file_name,
        "file_size_bytes": bytes_written,
        "local_path":      str(dest),
        "project_name":    project_name,
        "status":          "SUCCESS",
        # Pad fields required by logger._format_log_entry
        "layer":           file_name,
        "features":        0,
        "dtm":             "N/A",
        "attributes":      [],
        "missing_count":   0,
        "missing_ids":     [],
        "output":          dest.name,
    }
    _write_download_log(config, run_record)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Browse Trimble Connect projects and download an IFC file."
    )
    parser.add_argument("--config",     type=str, default=None,
                        help="Path to config JSON (default: ifc_to_arcgis_config.json).")
    parser.add_argument("--output-dir", type=str, default=None,
                        help="Local folder to save downloaded files.")
    parser.add_argument("--reauth",     action="store_true",
                        help="Force re-authentication, discarding cached tokens.")
    parser.add_argument("--debug",      action="store_true",
                        help="Print raw API responses to aid endpoint diagnosis.")
    args = parser.parse_args()

    config_path = (
        Path(args.config) if args.config
        else SCRIPT_DIR / "ifc_to_arcgis_config.json"
    )

    try:
        config = _load_config(config_path)
    except RuntimeError as e:
        print(f"\nERROR: {e}")
        raise SystemExit(1)

    if "trimble_connect" not in config:
        print("\nERROR: No 'trimble_connect' section found in config.")
        print("Add client_id and redirect_uri to the config file.")
        raise SystemExit(1)

    try:
        client_id, client_secret = _get_credentials(config)
    except RuntimeError as e:
        print(f"\nERROR: {e}")
        raise SystemExit(1)

    redirect_uri = config["trimble_connect"].get("redirect_uri", "http://localhost:8080")

    try:
        token = get_valid_token(client_id, client_secret, redirect_uri,
                                force_reauth=args.reauth)
    except RuntimeError as e:
        print(f"\nERROR: {e}")
        raise SystemExit(1)

    if args.reauth and args.output_dir is None:
        # --reauth with no download action requested — just refresh and exit
        print("Re-authentication complete.")
        raise SystemExit(0)

    output_dir = Path(args.output_dir) if args.output_dir else None

    try:
        download_ifc(config, token, output_dir, debug=args.debug)
    except RuntimeError as e:
        print(f"\nERROR: {e}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
