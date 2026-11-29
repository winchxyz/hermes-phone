"""Which kind of call the plugin places: a Twilio PSTN call or a browser "web phone" call.

Pure env logic, no imports of heavy packages, shared by the plugin, the bridge and the CLI.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

MODE_ENV = "HERMES_PHONE_MODE"
TWILIO = "twilio"
WEB = "web"
ELEVENLABS = "elevenlabs"
TWILIO_ENV = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "PUBLIC_BASE_URL")
WEB_ENV = ("OPENAI_API_KEY", "PUBLIC_BASE_URL")
ELEVENLABS_KEY_ENV = "HERMES_PHONE_ELEVENLABS_API_KEY"
SMS_OWNER_ENV = "HERMES_PHONE_SMS_OWNER_NUMBER"
APPROVE_DESTINATIONS_ENV = "HERMES_PHONE_APPROVE_DESTINATIONS"
ELEVENLABS_ENV = (*TWILIO_ENV, ELEVENLABS_KEY_ENV, "ELEVENLABS_AGENT_ID",
                  "ELEVENLABS_PHONE_NUMBER_ID", "ELEVENLABS_TOOL_TOKEN",
                  "ELEVENLABS_POST_CALL_SECRET", SMS_OWNER_ENV)


@dataclass
class Mode:
    name: str
    missing: list[str] = field(default_factory=list)  # env names still needed for this mode
    how: str = ""  # "explicit", "default" or "auto"


def _unset(environ: Mapping[str, str], names: tuple[str, ...]) -> list[str]:
    return [k for k in names if not (environ.get(k) or "").strip()]


def per_call_destinations(environ: Mapping[str, str]) -> bool:
    """Allow an ElevenLabs call card to request approval of its exact destination."""
    return (environ.get(MODE_ENV, "").strip().lower() == ELEVENLABS
            and environ.get(APPROVE_DESTINATIONS_ENV) == "1")


def resolve(environ: Mapping[str, str]) -> Mode:
    """An explicit mode wins. Unset: Twilio when fully configured, web when
    Twilio is incomplete but OPENAI_API_KEY and PUBLIC_BASE_URL are set, else Twilio (missing)."""
    explicit = (environ.get(MODE_ENV) or "").strip().lower()
    if explicit == ELEVENLABS:
        missing = _unset(environ, ELEVENLABS_ENV)
        owner = environ.get(SMS_OWNER_ENV, "")
        if owner.strip() and not re.fullmatch(r"\+[1-9][0-9]{5,14}", owner):
            missing.append(SMS_OWNER_ENV)
        return Mode(ELEVENLABS, missing, "explicit")
    if explicit == WEB:
        return Mode(WEB, _unset(environ, WEB_ENV), "explicit")
    twilio_missing = _unset(environ, TWILIO_ENV)
    if explicit == TWILIO:
        return Mode(TWILIO, twilio_missing, "explicit")
    if not twilio_missing:
        return Mode(TWILIO, [], "default")
    if not _unset(environ, WEB_ENV):
        return Mode(WEB, [], "auto")
    return Mode(TWILIO, twilio_missing, "default")
