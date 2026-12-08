"""Talaria's dashboard API, at ``/api/plugins/talaria/`` behind Hermes' own auth (the session token or
password sign-in the app already uses): the app registers itself here for push notifications.

- ``POST /register`` ``{device, token, key, name}``: install id, FCM token, base64 AES-256 key.
- ``POST /unregister`` ``{device}``.
- ``GET /devices``: the registered phones (names only).
"""

import importlib.util
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException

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
