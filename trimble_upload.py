"""
trimble_upload.py — Upload IFC files to Trimble Connect.

Authentication: Authorization Code with PKCE (OAuth 2.0).
client_id:     config["trimble_connect"]["client_id"]  or  TRIMBLE_CLIENT_ID env var.
client_secret: TRIMBLE_CLIENT_SECRET environment variable only — never in config or git.
Tokens cached in ~/.gis_to_bim/tokens.json (user-specific, not in the project folder).

Usage:
    python trimble_upload.py --file path/to/file.ifc
    python trimble_upload.py --file path/to/file.ifc --config path/to/config.json
    python trimble_upload.py --reauth
"""

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

__version__ = "1.2"

SCRIPT_DIR  = Path(__file__).parent
TOKENS_FILE = Path.home() / ".gis_to_bim" / "tokens.json"

# (connect, read) in seconds. Without it a dead connection hangs forever.
TIMEOUT = (15, 300)

# Trimble's limit for one upload in one piece; it must finish within 90 minutes.
MAX_UPLOAD_BYTES = 5 * 1024 ** 3

_AUTH_URL  = "https://id.trimble.com/oauth/authorize"
_TOKEN_URL = "https://id.trimble.com/oauth/token"


# ---------------------------------------------------------------------------
# PKCE helpers
# ---------------------------------------------------------------------------

def _pkce_pair() -> tuple:
    verifier = secrets.token_urlsafe(64)[:128]
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


# ---------------------------------------------------------------------------
# Token management
# ---------------------------------------------------------------------------

def _load_tokens() -> dict:
    if not TOKENS_FILE.exists():
        return {}
    try:
        return json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_tokens(tokens: dict) -> None:
    TOKENS_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKENS_FILE.write_text(json.dumps(tokens, indent=2), encoding="utf-8")


def _token_valid(tokens: dict) -> bool:
    if not tokens.get("access_token") or not tokens.get("expires_at"):
        return False
    try:
        expires = datetime.fromisoformat(tokens["expires_at"])
        return datetime.now(timezone.utc) < expires
    except Exception:
        return False


def _parse_token_response(data: dict, previous_refresh_token: str = "") -> dict:
    # A refresh response does not always repeat the refresh_token. Keep the old one
    # then: saving an empty one would force the user to sign in again.
    expires_in = int(data.get("expires_in", 3600))
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat()
    return {
        "access_token":  data["access_token"],
        "refresh_token": data.get("refresh_token") or previous_refresh_token,
        "expires_at":    expires_at,
    }


class SignInExpired(RuntimeError):
    """Trimble refused the refresh token: the user must sign in again."""


def _refresh_tokens(tokens: dict, client_id: str, client_secret: str) -> dict:
    try:
        resp = requests.post(_TOKEN_URL, data={
            "grant_type":    "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id":     client_id,
            "client_secret": client_secret,
        }, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise RuntimeError(f"Token refresh failed: {e}") from e
    if not resp.ok:
        error = SignInExpired if resp.status_code in (400, 401) else RuntimeError
        raise error(
            f"Token refresh failed ({resp.status_code}).\n"
            f"Run with --reauth to re-authenticate."
        )
    return _parse_token_response(resp.json(), previous_refresh_token=tokens["refresh_token"])


# ---------------------------------------------------------------------------
# Interactive authorization
# ---------------------------------------------------------------------------

class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    code = None
    error = None

    def do_GET(self):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        _CallbackHandler.code  = params.get("code",  [None])[0]
        _CallbackHandler.error = params.get("error", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        body = (
            "<h2>Authentication successful.</h2>"
            "<p>You can close this tab and return to the terminal.</p>"
            if _CallbackHandler.code else
            f"<h2>Authentication failed.</h2><p>{_CallbackHandler.error}</p>"
        )
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def _interactive_auth(client_id: str, client_secret: str, redirect_uri: str) -> dict:
    verifier, challenge = _pkce_pair()

    auth_url = _AUTH_URL + "?" + urllib.parse.urlencode({
        "response_type":         "code",
        "client_id":             client_id,
        "redirect_uri":          redirect_uri,
        "scope":                 "openid profile email offline_access",
        "state":                 secrets.token_urlsafe(16),
        "code_challenge":        challenge,
        "code_challenge_method": "S256",
    })

    server = http.server.HTTPServer(("localhost", 8080), _CallbackHandler)
    server.timeout = 120

    print("Opening browser for Trimble Connect authentication...")
    webbrowser.open(auth_url)
    print("Waiting for callback on http://localhost:8080 ...")

    server.handle_request()
    server.server_close()

    if _CallbackHandler.error:
        raise RuntimeError(f"Authorization denied: {_CallbackHandler.error}")
    if not _CallbackHandler.code:
        raise RuntimeError("No authorization code received — authentication timed out.")

    resp = requests.post(_TOKEN_URL, data={
        "grant_type":    "authorization_code",
        "code":          _CallbackHandler.code,
        "redirect_uri":  redirect_uri,
        "client_id":     client_id,
        "client_secret": client_secret,
        "code_verifier": verifier,
    }, timeout=TIMEOUT)
    if not resp.ok:
        raise RuntimeError(
            f"Token exchange failed ({resp.status_code}): {resp.text}"
        )

    tokens = _parse_token_response(resp.json())
    _save_tokens(tokens)
    print("Authentication successful.")
    return tokens


# ---------------------------------------------------------------------------
# Token acquisition — public entry point
# ---------------------------------------------------------------------------

def get_valid_token(client_id: str, client_secret: str, redirect_uri: str,
                    force_reauth: bool = False, interactive: bool = True) -> str:
    """Return a valid access token, refreshing or re-authenticating as needed.

    Args:
        client_id: TRIMBLE_CLIENT_ID.
        client_secret: TRIMBLE_CLIENT_SECRET.
        redirect_uri: OAuth redirect URI from config.
        force_reauth: Discard cached tokens and run interactive auth.
        interactive: Open the browser if the user must sign in. False in the middle of a run.
    Returns:
        Valid access token string.
    Raises:
        RuntimeError on auth failure.
    """
    if force_reauth and TOKENS_FILE.exists():
        TOKENS_FILE.unlink()

    tokens = _load_tokens()

    if _token_valid(tokens):
        return tokens["access_token"]

    if tokens.get("refresh_token"):
        for wait in (2, 5, None):
            try:
                tokens = _refresh_tokens(tokens, client_id, client_secret)
                _save_tokens(tokens)
                return tokens["access_token"]
            except SignInExpired:
                if not interactive:
                    raise
                TOKENS_FILE.unlink(missing_ok=True)
                break
            except RuntimeError:  # network or server trouble: the saved sign-in is still good
                if wait is None:
                    raise
                time.sleep(wait)

    if not interactive:
        raise SignInExpired("Not signed in to Trimble Connect. Run with --reauth.")
    tokens = _interactive_auth(client_id, client_secret, redirect_uri)
    return tokens["access_token"]


# ---------------------------------------------------------------------------
# Region discovery
# ---------------------------------------------------------------------------

_MASTER_BASE = "https://app.connect.trimble.com/tc/api/2.0"


def _get_regional_base_url(project_id: str, token: str) -> tuple:
    """Discover the correct regional API base URL and display name for a given project.

    Returns:
        (base_url, region_name) — both strings.
        Falls back to (_MASTER_BASE, "North America") if discovery fails.
    """
    headers = {"Authorization": f"Bearer {token}"}
    try:
        r = requests.get(f"{_MASTER_BASE}/regions", headers=headers, timeout=TIMEOUT)
        regions = r.json()

        for region in regions:
            origin = region.get("origin", "")
            if origin.startswith("//"):
                origin = "https:" + origin
            base = origin + "/tc/api/2.0"
            if not origin:
                continue
            r = requests.get(f"{base}/projects/{project_id}", headers=headers, timeout=TIMEOUT)
            if r.status_code == 200:
                region_name = region.get("location", "").capitalize()
                return region["tc-api"].rstrip("/"), region_name
    except Exception:
        pass

    return _MASTER_BASE, "North America"


# ---------------------------------------------------------------------------
# Upload — public entry point
# ---------------------------------------------------------------------------

def upload_ifc(ifc_path: Path, config: dict, token: str, get_token=None) -> dict:
    """Upload an IFC file to Trimble Connect using the three-step initiate/upload/commit flow.

    Args:
        ifc_path: Path to the IFC file.
        config: Loaded config dict with trimble_connect section.
        token: Valid access token.
        get_token: Optional function that returns a valid token. Called after the transfer, since
            the first token can expire during a long upload.
    Returns:
        Commit response dict from the API.
    Raises:
        RuntimeError with plain-language message on failure.
        NotImplementedError for files over 5 GB (multipart not implemented).
    """
    file_size = ifc_path.stat().st_size
    if file_size > MAX_UPLOAD_BYTES:
        raise NotImplementedError(
            f"File is {file_size / 1024 ** 3:.1f} GB. Files over 5 GB need multipart upload, "
            "which is not implemented."
        )

    tc         = config["trimble_connect"]
    project_id = tc["project_id"]
    folder_id  = tc.get("folder_id")
    base, region_name = _get_regional_base_url(project_id, token)
    auth       = {"Authorization": f"Bearer {token}"}

    try:
        proj_resp    = requests.get(f"{base}/projects/{project_id}", headers=auth, timeout=TIMEOUT)
        project_name = proj_resp.json().get("name", project_id) if proj_resp.ok else project_id
    except Exception:
        project_name = project_id

    print(f"Uploading: {ifc_path.name}")

    # Step 1 — Initiate: get uploadId and pre-signed S3 URL
    init_resp = requests.post(
        f"{base}/files/fs/initiate",
        headers={**auth,
                 "Content-Type":            "application/json",
                 "X-Trimbleconnect-Client": "TCWEB"},
        json={"parentId":   folder_id,
              "parentType": "FOLDER",
              "name":       ifc_path.name},
        timeout=TIMEOUT,
    )
    if not init_resp.ok:
        raise RuntimeError(
            f"Upload initiation failed ({init_resp.status_code}): {init_resp.text}\n"
            f"Check folder_id in the config and that the token has write access."
        )
    init_data  = init_resp.json()
    upload_id  = init_data["uploadId"]
    upload_url = init_data["uploadURL"]

    # Step 2 — Upload raw bytes to pre-signed S3 URL (no Authorization header)
    try:
        f = open(ifc_path, "rb")
    except OSError as e:
        raise RuntimeError(f"Could not read '{ifc_path.name}': {e}")
    with f:
        s3_resp = requests.put(
            upload_url,
            headers={"Content-Type": "application/octet-stream"},
            data=f if file_size else b"",  # streamed; requests sends an empty file object chunked, which S3 refuses
            timeout=(60, 300),
        )
    if not s3_resp.ok:
        raise RuntimeError(
            f"S3 upload failed ({s3_resp.status_code}): {s3_resp.text}"
        )

    # Step 3 — Commit
    if get_token:
        auth = {"Authorization": f"Bearer {get_token()}"}
    commit_resp = requests.post(
        f"{base}/files/fs/commit",
        headers={**auth, "Content-Type": "application/json"},
        json={"uploadId": upload_id},
        timeout=TIMEOUT,
    )
    if commit_resp.status_code != 201:
        raise RuntimeError(
            f"Commit failed ({commit_resp.status_code}): {commit_resp.text}\n"
            f"File may be partially uploaded — check Trimble Connect before retrying."
        )

    result  = commit_resp.json()
    version = result.get("versionNumber") or result.get("version", "")
    url_out = result.get("viewerUrl") or result.get("url", "")

    if region_name:
        print(f"Region:  {region_name}")
    print(f"Project: {project_name}")
    print(f"Uploaded successfully.{f'  Version {version}.' if version else ''}")
    if url_out:
        print(f"URL: {url_out}")

    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _load_config(config_path: Path) -> dict:
    if not config_path.exists():
        raise RuntimeError(f"Config file not found: {config_path}")
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Config file is not valid JSON: {e}")


def _get_credentials(config: dict) -> tuple:
    tc = config.get("trimble_connect", {})
    client_id     = tc.get("client_id") or os.environ.get("TRIMBLE_CLIENT_ID")
    client_secret = os.environ.get("TRIMBLE_CLIENT_SECRET")
    if not client_id:
        raise RuntimeError(
            "Trimble client_id not found.\n"
            "Set trimble_connect.client_id in the config, or set the "
            "TRIMBLE_CLIENT_ID environment variable."
        )
    if not client_secret:
        raise RuntimeError(
            "TRIMBLE_CLIENT_SECRET environment variable is not set.\n"
            "Never store the client secret in config or git."
        )
    return client_id, client_secret


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Upload an IFC file to Trimble Connect."
    )
    parser.add_argument("--file",   type=str, default=None,
                        help="Path to the .ifc file to upload.")
    parser.add_argument("--config", type=str, default=None,
                        help="Path to config JSON (default: gis_to_ifc_config.json).")
    parser.add_argument("--reauth", action="store_true",
                        help="Force re-authentication, discarding cached tokens.")
    args = parser.parse_args()

    config_path = (
        Path(args.config) if args.config
        else SCRIPT_DIR / "gis_to_ifc_config.json"
    )

    try:
        config = _load_config(config_path)
    except RuntimeError as e:
        print(f"\nERROR: {e}")
        raise SystemExit(1)

    if "trimble_connect" not in config:
        print("\nERROR: No 'trimble_connect' section found in config.")
        print("Add project_id, folder_id, and redirect_uri to the config file.")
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

    if args.reauth and not args.file:
        raise SystemExit(0)

    if not args.file:
        print("\nERROR: --file is required for upload.")
        parser.print_usage()
        raise SystemExit(1)

    ifc_path = Path(args.file)
    if not ifc_path.exists():
        print(f"\nERROR: File not found: {ifc_path}")
        raise SystemExit(1)

    try:
        upload_ifc(ifc_path, config, token, get_token=lambda: get_valid_token(
            client_id, client_secret, redirect_uri, interactive=False))
    except RuntimeError as e:
        print(f"\nERROR: {e}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
