"""Talaria: push notifications to the Talaria app, even when it's closed. Each phone registers
itself with this Hermes (``dashboard/plugin_api.py``); a push is encrypted for that phone and sent
through the Talaria relay to Firebase Cloud Messaging (``devices.py``). Nothing to configure here:

- the ``talaria`` platform: cron results (``deliver: talaria``) and send_message, to every phone;
- hooks: a finished reply in a Talaria chat (``post_llm_call``), and an approval or question
  waiting for the user (``on_session_prompt``). A reply counts when its session's launch label
  (``ctx.session_source()`` on Hermes 1.0) is in TALARIA_PUSH_PLATFORMS; on older Hermes, where
  the label is unavailable, the hook's platform is matched instead.

Optional env (``~/.hermes/.env``): TALARIA_RELAY_URL (a relay of your own), TALARIA_PUSH_PLATFORMS
(whose launch labels notify, default ``tui``: the label Talaria creates its chats with; Hermes 1.0
reports those turns to the hook as platform ``local``).
"""

import asyncio
import contextvars
import logging
import os
import re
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

# The context register() was handed, kept for post_llm_call: on Hermes 1.0 it can name the launch
# label of the session the turn belongs to (``ctx.session_source()``). None until registration.
_CTX: Any = None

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
FILE_SEND_HINT = (
    "Talaria file sending: you are connected to the Talaria app, which supports inline file downloads. "
    "When the user asks you to send or share a file (or when delivering a generated file), write "
    "MEDIA:/absolute/path/to/file inline (or quote paths with spaces: "
    'MEDIA:"/absolute/path/with spaces.pdf"). '
    "Talaria replaces MEDIA:<path> with a clickable file icon and filename that downloads straight to "
    "the client. Use normal plain text or backticks when only mentioning paths in prose. "
    "If a turn starts from a background process, subagent, or other system notice and nothing needs "
    "the user's attention, reply with only [SILENT]."
)
_MEDIA_TAG_RE = re.compile(r'(?<![A-Za-z0-9_])MEDIA:(?:"([^"\r\n]+)"|\'([^\'\r\n]+)\'|([^\s"\'<>`]+))')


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
        "kind": "cron" if cron else "message",
        "title": title,
        "body": _strip_media_tags(body) or "Finished",
        "job_id": job_id,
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
        if ok:
            logger.info("[talaria] pushed %s %s", data.get("kind", ""), detail)
        else:
            logger.warning("[talaria] push failed: %s", detail)

    threading.Thread(target=run, name="talaria-push", daemon=True).start()


def _first_line(text: Any, limit: int = 80) -> str:
    line = next((l.strip() for l in str(text or "").splitlines() if l.strip()), "")
    return line if len(line) <= limit else line[:limit].rstrip() + "…"


def _launch_label() -> Optional[str]:
    """The calling session's launch label when Hermes can name it (1.0), else None.

    Older Hermes has no ``ctx.session_source``; a failed read is also just "unavailable", so the
    platform fallback still works and a hook never raises over a label.
    """
    try:
        source = getattr(_CTX, "session_source", None)
        if not callable(source):
            return None
        label = source()
    except Exception:
        logger.debug("[talaria] could not read the calling session's launch label", exc_info=True)
        return None
    return label.strip().lower() if isinstance(label, str) and label.strip() else None


def _notification_source(platform: Any) -> str:
    """What TALARIA_PUSH_PLATFORMS matches: the launch label if known, else the hook's platform."""
    return (_launch_label() or str(platform or "").strip().lower())


def _strip_media_tags(text: str) -> str:
    """Replaces ``MEDIA:/path/to/file`` with just the filename in push notification previews."""
    def _name(m: re.Match) -> str:
        raw = m.group(1) or m.group(2)
        trail = ""
        if raw is None:
            raw = m.group(3) or ""
            while raw and (
                raw[-1] in ".,;:!?"
                or (raw[-1] == ")" and raw.count(")") > raw.count("("))
                or (raw[-1] == "]" and raw.count("]") > raw.count("["))
                or (raw[-1] == "}" and raw.count("}") > raw.count("{"))
            ):
                trail = raw[-1] + trail
                raw = raw[:-1]
        name = os.path.basename(raw.rstrip("/\\")) or raw
        return name + trail

    return _MEDIA_TAG_RE.sub(_name, text or "")


def _is_talaria_session(platform: Any) -> bool:
    allowed = {
        p.strip().lower()
        for p in (_get_scoped_secret("TALARIA_PUSH_PLATFORMS", "") or DEFAULT_PUSH_PLATFORMS).split(",")
        if p.strip()
    }
    return _notification_source(platform) in allowed


# Hermes' bare silence markers: a turn that ends in one is intentionally unanswered and must
# never become a push notification.
_SILENCE_MARKERS = frozenset({
    "[SILENT]", "SILENT", "NO_REPLY", "NO REPLY",
    "[静默]", "静默", "[沉默]", "沉默", "[审核]", "审核",
})
# User-row display kinds Hermes types as machinery (not a person's message).
_MACHINERY_KINDS = frozenset({"process_complete", "async_delegation_complete", "internal_notification"})
# The internal notice texts Hermes injects as the "user" turn for such machinery turns.
_NOTICE_PREFIXES = (
    "[important:", "[background process", "[background task", "[async delegation",
    "[delegation", "[subagent", "[scheduled cron", "[scheduled job", "[scheduled task",
    "[cron job", "[cron:", "[cron]", "[system:", "[system]", "[system note",
    "[system message", "[system notice", "[system notification", "[runtime note",
    "[notification:", "[notification]", "[notice:", "[notice]", "[context compaction",
    "[context summary]", "[prior context", "[planning state preserved",
    "[your active task list", "[worktree isolation]", "[current run time:",
    "<background-process", "<background_process", "<background-task", "<background_task",
    "<task-notification", "<task_notification", "<cron-job", "<cron_job",
    "<scheduled-job", "<scheduled_job", "<system-reminder", "<system_reminder",
    "<system-message", "<system_message", "<system-notification", "<system_notification",
    "<system>",
)
_NO_ACTION_RE = re.compile(
    r"\bno action (?:is )?(?:needed|required|necessary)\b"
    r"|\bnothing (?:else )?(?:to do|needs? (?:your )?attention|required)\b"
    r"|\bno (?:further action|response needed|reply needed)\b"
    r"|\bnot a notification event\b",
    re.IGNORECASE,
)


def _message_text(message: Any) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        parts = []
        for part in message:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "\n".join(parts)
    return str(message or "")


def _is_silence_marker(text: Any) -> bool:
    """True when the reply is exactly a Hermes silence marker (NO_REPLY / [SILENT] …)."""
    candidate = "".join(ch for ch in str(text or "") if ch.isprintable() or ch == " ").strip().upper()
    candidate = " ".join(candidate.split())
    candidate = re.sub(r"\[\s+", "[", re.sub(r"\s+\]", "]", candidate))
    return candidate in _SILENCE_MARKERS


def _strip_trailing_silence_marker(text: str) -> str:
    lines = text.rstrip().splitlines()
    if len(lines) > 1 and _is_silence_marker(lines[-1]):
        return "\n".join(lines[:-1]).rstrip()
    return text


def _is_machinery_turn(conversation_history: Any, user_message: Any) -> bool:
    """Whether this turn came from a Hermes-injected notice, not a person."""
    if isinstance(conversation_history, list):
        for message in reversed(conversation_history):
            if isinstance(message, dict) and message.get("role") == "user":
                kind = message.get("display_kind")
                if kind in _MACHINERY_KINDS:
                    return True
                if kind:
                    return False
                user_message = message.get("content", user_message)
                break
    low = _message_text(user_message).lstrip().lower()
    return low.startswith(_NOTICE_PREFIXES)


def _on_pre_llm_call(platform=None, **_):
    """``pre_llm_call``: tells Hermes how to emit downloadable files in Talaria chats."""
    if not _is_talaria_session(platform):
        return None
    return {"context": FILE_SEND_HINT}


def _on_turn(session_id=None, user_message=None, assistant_response=None, platform=None,
             conversation_history=None, **_):
    """``post_llm_call``: a turn in one of Talaria's chats finished; push its reply."""
    if not session_id or not _is_talaria_session(platform):
        return
    reply = assistant_response if isinstance(assistant_response, str) else str(assistant_response or "")
    if not reply.strip() or _is_silence_marker(reply):
        return
    reply = _strip_trailing_silence_marker(reply)
    if not reply.strip():
        return
    # A machinery turn (background process / subagent completion notice) with no action for the
    # user stays in the chat only: no push for an acknowledgement such as "No action needed".
    if _is_machinery_turn(conversation_history, user_message) and _NO_ACTION_RE.search(reply):
        return
    _fire({
        "kind": "reply",
        "session": session_id,
        "title": _first_line(user_message) or "Hermes",
        "body": _strip_media_tags(reply),
    })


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
    global _CTX
    _CTX = ctx
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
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
