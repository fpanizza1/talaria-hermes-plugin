"""Talaria: push notifications to the Talaria app, even when it's closed. Each phone registers
itself with this Hermes (``dashboard/plugin_api.py``); a push is encrypted for that phone and sent
through the Talaria relay to Firebase Cloud Messaging (``devices.py``). Nothing to configure here:

- the ``talaria`` platform: cron results (``deliver: talaria``) and send_message, to every phone;
- hooks: a finished reply in a Talaria chat (``post_llm_call`` on TALARIA_PUSH_PLATFORMS), and an
  approval or question waiting for the user (``on_session_prompt``).

Optional env (``~/.hermes/.env``): TALARIA_RELAY_URL (a relay of your own), TALARIA_PUSH_PLATFORMS
(whose turns notify, default ``tui``: the sessions Talaria creates).
"""

import asyncio
import contextvars
import logging
import threading
import uuid
from typing import Any, Optional

try:
    import httpx  # noqa: F401
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401

    from . import devices

    DEPS_AVAILABLE = True
except ImportError:
    devices = None  # type: ignore[assignment]
    DEPS_AVAILABLE = False

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms._shared import get_scoped_secret as _get_scoped_secret
from gateway.platforms._shared import seed_extra_from_env as _seed_extra_from_env
from gateway.platforms._shared import send_error
from gateway.platforms.send_targets import parse_nonempty

logger = logging.getLogger(__name__)

# Every registered phone: the only "chat" there is.
HOME = "phones"
DEFAULT_PUSH_PLATFORMS = "tui"
# What an open prompt asks for, as the notification's title.
PROMPT_TITLES = {
    "approval": "Approval needed",
    "clarify": "Hermes has a question",
    "sudo": "Hermes needs your password",
    "secret": "Hermes needs a secret",
}
# The notification shows a preview; devices.seal clips further to fit FCM's 4 KB.
MAX_BODY = 3000
MAX_MESSAGE_LENGTH = 4000
CRON_HEADER = "Cronjob Response: "
CRON_FOOTER = "\n\nTo stop or manage this job"


def _split(content: str) -> tuple[str, str, str, bool]:
    """Cron's delivery wrapper (``Cronjob Response: <name>``, ``(job_id: …)``, a rule, the output and a
    how-to-stop footer) as ``(title, body, job_id, is_cron)``; anything else is a plain message."""
    text = (content or "").strip()
    if not text.startswith(CRON_HEADER):
        return "Hermes", text, "", False
    lines = text.split("\n")
    title = lines[0][len(CRON_HEADER):].strip() or "Scheduled task"
    rest = lines[1:]
    job_id = ""
    if rest and rest[0].startswith("(job_id:"):
        job_id = rest[0][len("(job_id:"):].strip().rstrip(")").strip()
        rest = rest[1:]
    if rest and rest[0].strip() and set(rest[0].strip()) == {"-"}:
        rest = rest[1:]
    body = "\n".join(rest).strip()
    cut = body.rfind(CRON_FOOTER.strip())
    if cut != -1:
        body = body[:cut].strip()
    return title, body, job_id, True


def _clip(text: str, limit: int = MAX_BODY) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


async def push(content: str) -> tuple[bool, str]:
    """Sends cron/send_message ``content`` to every phone: ``(True, ids)`` or ``(False, error)``."""
    title, body, job_id, cron = _split(content)
    return await send_data({
        "kind": "cron" if cron else "message", "title": title, "body": body or "Finished", "job_id": job_id,
    })


async def send_data(data: dict[str, str]) -> tuple[bool, str]:
    """One push (string values) to every registered phone."""
    if not DEPS_AVAILABLE:
        return False, "talaria: httpx / cryptography not importable"
    data = {k: str(v or "") for k, v in data.items()}
    data["body"] = _clip(data.get("body", ""))
    data.setdefault("id", uuid.uuid4().hex[:12])
    try:
        return await devices.push_all(data)
    except Exception as e:  # a failed push is reported to cron, never raised into it
        return False, f"talaria push failed: {e}"


def check_requirements() -> bool:
    return DEPS_AVAILABLE


def validate_config(config) -> bool:
    return DEPS_AVAILABLE


def is_connected(config) -> bool:
    return DEPS_AVAILABLE


class TalariaAdapter(BasePlatformAdapter):
    """Outbound-only: every send is one push to each registered phone; there is nothing to receive."""

    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH

    def __init__(self, config: PlatformConfig):
        super().__init__(config=config, platform=Platform("talaria"))

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not DEPS_AVAILABLE:
            logger.warning("[%s] httpx / cryptography not importable", self.name)
            return False
        self._mark_connected()
        self._wire_plugin_handlers(None)
        logger.info("[%s] Ready to push to Talaria through %s", self.name, devices.relay_url())
        return True

    async def disconnect(self) -> None:
        self._mark_disconnected()

    async def send(
        self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None
    ) -> SendResult:
        ok, detail = await push(content)
        if ok:
            return SendResult(success=True, message_id=detail or uuid.uuid4().hex[:12])
        logger.warning("[%s] %s", self.name, detail)
        return SendResult(success=False, error=detail)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": f"Talaria ({chat_id})", "type": "dm"}


def _env_enablement() -> dict | None:
    """Always on: the home channel (cron's ``deliver: talaria``) is every registered phone."""
    if not DEPS_AVAILABLE:
        return None
    return _seed_extra_from_env((), home_env="TALARIA_HOME_CHANNEL", home_default=HOME)


async def _standalone_send(
    pconfig, chat_id: str, message: str, *,
    thread_id: Optional[str] = None, media_files: Optional[list[str]] = None, force_document: bool = False,
) -> dict[str, Any]:
    """Out-of-process delivery (cron firing outside the gateway, send_message)."""
    ok, detail = await push(message)
    if not ok:
        return send_error(detail)
    return {"success": True, "platform": "talaria", "chat_id": HOME, "message_id": detail}


# -- Hooks: replies and prompts in Talaria's own chats ------------------------


def _fire(data: dict[str, str]) -> None:
    """Pushes ``data`` off the calling thread (the agent's, or the prompt observers'), keeping the
    caller's profile scope so the secrets resolve as they would there."""
    if not DEPS_AVAILABLE:
        return
    scope = contextvars.copy_context()

    def run() -> None:
        ok, detail = scope.run(lambda: asyncio.run(send_data(data)))
        if not ok:
            logger.warning("[talaria] push failed: %s", detail)

    threading.Thread(target=run, name="talaria-push", daemon=True).start()


def _first_line(text: Any, limit: int = 80) -> str:
    line = next((l.strip() for l in str(text or "").splitlines() if l.strip()), "")
    return line if len(line) <= limit else line[:limit].rstrip() + "…"


def _on_turn(session_id=None, user_message=None, assistant_response=None, platform=None, **_):
    """``post_llm_call``: a turn in one of Talaria's chats finished; push its reply."""
    allowed = {p.strip().lower() for p in
               (_get_scoped_secret("TALARIA_PUSH_PLATFORMS", "") or DEFAULT_PUSH_PLATFORMS).split(",") if p.strip()}
    if str(platform or "").lower() not in allowed or not session_id:
        return
    reply = assistant_response if isinstance(assistant_response, str) else str(assistant_response or "")
    if not reply.strip():
        return
    _fire({"kind": "reply", "session": session_id, "title": _first_line(user_message) or "Hermes", "body": reply})


def _on_prompt(session_id=None, kind=None, prompt_id=None, params=None, **_):
    """``on_session_prompt``: an approval or a question waits for the user in a client's session."""
    if not session_id:
        return
    detail = ""
    if isinstance(params, dict):
        for key in ("question", "description", "command", "prompt", "message", "title"):
            if isinstance(params.get(key), str) and params[key].strip():
                detail = params[key]
                break
    _fire({"kind": "prompt", "session": session_id, "title": PROMPT_TITLES.get(str(kind), "Hermes needs you"),
           "body": detail or "Open Talaria to answer"})


def register(ctx) -> None:
    ctx.register_hook("post_llm_call", _on_turn)
    ctx.register_hook("on_session_prompt", _on_prompt)
    ctx.register_platform(
        target_ref_syntax_fn=parse_nonempty,
        name="talaria", label="Talaria", adapter_factory=lambda cfg: TalariaAdapter(cfg),
        dashboard_description="Push notifications to the Talaria app (encrypted, through the Talaria relay).",
        check_fn=check_requirements, validate_config=validate_config, is_connected=is_connected,
        install_hint="httpx and cryptography ship with Hermes",
        env_enablement_fn=_env_enablement,
        # Its value is ignored (every phone gets every push); it makes ``deliver: talaria`` a cron target.
        cron_deliver_env_var="TALARIA_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        max_message_length=MAX_MESSAGE_LENGTH, emoji="📱",
        pii_safe=True,
        platform_hint=(
            "This message goes to the user's phone as a push notification in the Talaria app. "
            "Lead with the result in the first line (it is the notification preview); keep it short."
        ),
    )
