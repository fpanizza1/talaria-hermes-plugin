"""The phones that registered with this Hermes, and the encrypted pushes sent to them.

Each Talaria install registers itself over the dashboard API (``dashboard/plugin_api.py``, behind
Hermes' own auth): a random install id, its FCM token and a 32-byte AES key it made. A push is the
data dict, zlib-compressed and sealed with AES-256-GCM under that phone's key, POSTed to the relay
(TALARIA_RELAY_URL, default :data:`DEFAULT_RELAY`), which forwards it to FCM. The relay and Google see
only ciphertext; no Firebase credential lives here.

This module is shared by the gateway side (``adapter.py``) and the dashboard API, which load it
separately: it keeps no state in memory, only ``<HERMES_HOME>/talaria/devices.json``.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Optional

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# The public Talaria relay (relay/ in the Talaria repo); TALARIA_RELAY_URL overrides it.
DEFAULT_RELAY = "https://talaria-push.fpanizza.workers.dev"
AAD = b"talaria-push-v1"
# The relay takes at most 3800 bytes of envelope; base64 grows the sealed bytes by 4/3.
MAX_SEALED_B64 = 3600
MAX_DEVICES = 20

_lock = threading.Lock()


def _home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return Path(os.path.expanduser("~/.hermes"))


def store_path() -> Path:
    return _home() / "talaria" / "devices.json"


def load() -> dict[str, dict[str, Any]]:
    """``{install id: {token, key, name, updated}}``; empty when nothing registered yet."""
    try:
        with open(store_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(devices: dict[str, dict[str, Any]]) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".devices-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(devices, f, indent=1)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def register(device: str, token: str, key_b64: str, name: str) -> None:
    """Adds or refreshes install ``device``. Raises ValueError on a malformed registration."""
    device, token, name = (device or "").strip(), (token or "").strip(), (name or "").strip()[:80]
    if not device or len(device) > 64 or not token or len(token) > 1024:
        raise ValueError("device and token are required")
    try:
        key = base64.b64decode(key_b64 or "", validate=True)
    except ValueError:
        raise ValueError("key must be base64") from None
    if len(key) != 32:
        raise ValueError("key must be 32 bytes")
    with _lock:
        devices = load()
        # A token belongs to one install: drop a stale entry that still holds it.
        for other in [d for d, v in devices.items() if d != device and v.get("token") == token]:
            del devices[other]
        devices[device] = {"token": token, "key": key_b64, "name": name or "Phone", "updated": int(time.time())}
        if len(devices) > MAX_DEVICES:
            for old in sorted(devices, key=lambda d: devices[d].get("updated", 0))[: len(devices) - MAX_DEVICES]:
                del devices[old]
        _save(devices)


def forget(device: str) -> bool:
    with _lock:
        devices = load()
        if devices.pop(device, None) is None:
            return False
        _save(devices)
        return True


def listing() -> list[dict[str, Any]]:
    """The registered phones without their secrets."""
    return [{"device": d, "name": v.get("name", ""), "updated": v.get("updated", 0)} for d, v in load().items()]


def seal(key_b64: str, data: dict[str, str]) -> dict[str, str]:
    """``data`` as the relay's envelope ``{v, n, c}``, clipping ``body`` until it fits."""
    aead = AESGCM(base64.b64decode(key_b64))
    body = data.get("body", "")
    while True:
        plain = zlib.compress(json.dumps({**data, "body": body}, ensure_ascii=False).encode("utf-8"), 9)
        nonce = os.urandom(12)
        sealed = base64.b64encode(aead.encrypt(nonce, plain, AAD)).decode("ascii")
        if len(sealed) <= MAX_SEALED_B64 or not body:
            return {"v": "1", "n": base64.b64encode(nonce).decode("ascii"), "c": sealed}
        body = body[: int(len(body) * 0.8)].rstrip() + "…"


def relay_url() -> str:
    try:
        from gateway.platforms._shared import get_scoped_secret

        url = str(get_scoped_secret("TALARIA_RELAY_URL", "") or "").strip()
    except Exception:
        url = os.environ.get("TALARIA_RELAY_URL", "").strip()
    return (url or DEFAULT_RELAY).rstrip("/")


async def push_all(data: dict[str, str]) -> tuple[bool, str]:
    """Sends ``data`` to every registered phone: ``(True, ids)`` if any got it, else ``(False, why)``.
    Phones whose token the relay reports gone are forgotten."""
    devices = load()
    if not devices:
        return False, "talaria: no phone registered yet (open Talaria once while connected to this Hermes)"
    data = {k: str(v or "") for k, v in data.items()}
    url = f"{relay_url()}/v1/push"
    sent, errors, gone = [], [], []
    async with httpx.AsyncClient(timeout=20.0) as client:
        for device, entry in devices.items():
            try:
                resp = await client.post(url, json={"token": entry["token"], "data": seal(entry["key"], data)})
            except Exception as e:
                errors.append(f"{entry.get('name', device)}: {e}")
                continue
            if resp.status_code == 410:
                gone.append(device)
            elif resp.status_code >= 300:
                errors.append(f"{entry.get('name', device)}: relay HTTP {resp.status_code} {resp.text[:200]}")
            else:
                sent.append(str(resp.json().get("id", "")))
    for device in gone:
        forget(device)
    if sent:
        return True, ",".join(sent)
    if gone and not errors:
        return False, "talaria: the registered phones are gone (app reinstalled?); open Talaria again"
    return False, "talaria push failed: " + "; ".join(errors)

