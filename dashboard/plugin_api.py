"""Talaria's dashboard API, at ``/api/plugins/talaria/`` behind Hermes' own auth (the session token or
password sign-in the app already uses): the app registers itself here for push notifications and
downloads files Hermes shares via ``MEDIA:<path>``.

- ``POST /register`` ``{device, token, key, name}``: install id, FCM token, base64 AES-256 key.
- ``POST /unregister`` ``{device}``.
- ``GET /devices``: the registered phones (names only).
- ``GET /file?path=...``: streams an allowed file to the client as an attachment.
"""

import importlib.util
import mimetypes
import os
import stat
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

# devices.py sits in the plugin's root, next to this dashboard/ folder; the dashboard loads this file
# on its own, so load it by path.
_name = "talaria_plugin_devices"
devices = sys.modules.get(_name)
if devices is None:
    _spec = importlib.util.spec_from_file_location(_name, Path(__file__).resolve().parent.parent / "devices.py")
    devices = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(devices)
    sys.modules[_name] = devices

router = APIRouter()

DEFAULT_MAX_FILE_MB = 256
_BLOCKED_PREFIXES = ("/proc", "/sys", "/dev")
_BLOCKED_HOME_DIRS = (".ssh", ".gnupg", ".aws", ".kube")
_BLOCKED_NAMES = {
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "shadow",
    "gshadow",
}
_SAFE_ENV_SUFFIXES = (".example", ".sample", ".template", ".dist")


def _get_setting(name: str, default: str = "") -> str:
    try:
        from gateway.platforms._shared import get_scoped_secret

        val = str(get_scoped_secret(name, "") or "").strip()
        if val:
            return val
    except Exception:
        pass
    return os.environ.get(name, default).strip()


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _is_blocked_secret(resolved: Path) -> bool:
    s = resolved.as_posix()
    for prefix in _BLOCKED_PREFIXES:
        if s == prefix or s.startswith(prefix + "/"):
            return True

    name_lower = resolved.name.lower()
    if name_lower in _BLOCKED_NAMES:
        return True
    if name_lower.startswith(".env.") and not any(name_lower.endswith(ok) for ok in _SAFE_ENV_SUFFIXES):
        return True

    try:
        home = Path.home().resolve()
    except Exception:
        home = None
    if home is not None:
        for d in _BLOCKED_HOME_DIRS:
            if _is_under(resolved, home / d):
                return True

    # Never expose the plugin's own device key store.
    try:
        if resolved == devices.store_path().resolve():
            return True
    except Exception:
        pass

    return False


def _allowed_roots() -> list[Path]:
    raw = _get_setting("TALARIA_FILE_ROOTS", "")
    if not raw:
        return []
    roots: list[Path] = []
    # Accept comma-separated paths (and os.pathsep if no commas are used on POSIX).
    parts = raw.split(",") if "," in raw else raw.split(os.pathsep)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        try:
            roots.append(Path(os.path.expanduser(part)).resolve())
        except OSError:
            continue
    return roots


def _max_file_bytes() -> int:
    raw = _get_setting("TALARIA_FILE_MAX_MB", str(DEFAULT_MAX_FILE_MB))
    try:
        mb = int(raw)
    except ValueError:
        mb = DEFAULT_MAX_FILE_MB
    return 0 if mb <= 0 else mb * 1024 * 1024


def resolve_download_path(raw: str) -> Path:
    """Validates and resolves a requested download path, raising HTTPException on refusal."""
    cleaned = (raw or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise HTTPException(status_code=400, detail="A valid file path is required")

    expanded = Path(os.path.expanduser(cleaned))
    if not expanded.is_absolute():
        raise HTTPException(status_code=400, detail="File path must be absolute")

    try:
        resolved = expanded.resolve(strict=True)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found") from None
    except OSError as e:
        raise HTTPException(status_code=400, detail=f"Cannot access file: {e}") from None

    if _is_blocked_secret(resolved):
        raise HTTPException(status_code=403, detail="Access to this file is not allowed")

    roots = _allowed_roots()
    if roots and not any(_is_under(resolved, r) for r in roots):
        raise HTTPException(status_code=403, detail="File is outside TALARIA_FILE_ROOTS")

    try:
        st = resolved.stat()
    except OSError as e:
        raise HTTPException(status_code=404, detail=f"Cannot stat file: {e}") from None

    if not stat.S_ISREG(st.st_mode):
        raise HTTPException(status_code=400, detail="Path is not a regular file")

    limit = _max_file_bytes()
    if limit and st.st_size > limit:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds the {limit // (1024 * 1024)} MB download limit",
        )

    return resolved


@router.post("/register")
def register(body: dict):
    try:
        devices.register(str(body.get("device", "")), str(body.get("token", "")), str(body.get("key", "")),
                         str(body.get("name", "")))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    return {"ok": True}


@router.post("/unregister")
def unregister(body: dict):
    return {"ok": devices.forget(str(body.get("device", "")))}


@router.get("/devices")
def list_devices():
    return {"devices": devices.listing()}


@router.get("/file")
def download_file(path: str = Query(..., description="Absolute path to the file on the Hermes host")):
    resolved = resolve_download_path(path)
    media_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    return FileResponse(
        path=resolved,
        filename=resolved.name,
        media_type=media_type,
        content_disposition_type="attachment",
    )
