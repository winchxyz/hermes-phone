"""Dial through a hosted ElevenLabs agent, while Hermes retains approval and call state."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping

import httpx

from . import brief, mode, safety
from .dialer import TwilioDialer
from .store import Store
from .tools import DialResult

API_URL = "https://api.elevenlabs.io/v1/convai/twilio/outbound-call"
CONVERSATION_ID = re.compile(r"conv_[A-Za-z0-9]{8,80}")
CALL_SID = re.compile(r"CA[0-9a-fA-F]{32}")


class ElevenLabsDialer(TwilioDialer):
    health_path = "/elevenlabs/health"

    def __init__(self, environ: Mapping[str, str], *, store: Store | None = None, **kwargs):
        super().__init__(environ, **kwargs)
        self.store = store

    def place_call(self, call: dict, payload: dict) -> DialResult:
        number = call["number"]
        e164, reason = safety.validate_number(number)
        if e164 != number:
            return DialResult(ok=False, error=reason or "number failed validation")
        allowed = safety.check_allowlist(number, self.environ)
        missing = mode.resolve(self.environ).missing
        if missing:
            return DialResult(ok=False, error="missing settings: " + ", ".join(missing))
        if not allowed.ok and not (
            mode.per_call_destinations(self.environ) and self.store is not None
            and self.store.claim_approved_destination(call.get("id", ""), number)
        ):
            return DialResult(ok=False, error=allowed.reason)
        request = {
            "agent_id": self.environ["ELEVENLABS_AGENT_ID"],
            "agent_phone_number_id": self.environ["ELEVENLABS_PHONE_NUMBER_ID"],
            "to_number": number,
            "call_recording_enabled": False,
            "telephony_call_config": {"ringing_timeout_secs": 30},
            "conversation_initiation_client_data": {
                "conversation_config_override": {
                    "conversation": {
                        "max_duration_seconds": brief.clamp_duration(payload["max_duration_s"]),
                    },
                },
                "dynamic_variables": {
                    "hermes_call_id": call["id"],
                    "hermes_opening": payload["opening_line"],
                    "hermes_goal": payload["goal"],
                    "hermes_facts": json.dumps(payload["facts"], ensure_ascii=False),
                    "hermes_callee": payload["callee_name"],
                    "hermes_owner": payload["user_name"],
                    "hermes_language": payload["language"],
                },
            },
        }
        try:
            response = httpx.post(
                API_URL, headers={"xi-api-key": self.environ[mode.ELEVENLABS_KEY_ENV]},
                json=request, timeout=12.0, follow_redirects=False,
            )
            if response.is_error:
                return DialResult(
                    ok=False, error=f"ElevenLabs returned HTTP {response.status_code}"
                )
            data = response.json()
        except (httpx.HTTPError, ValueError):
            # A lost response can mean the provider is already dialing.
            return DialResult(ok=False, error="ElevenLabs dial outcome unknown; check call history")
        if not isinstance(data, dict) or data.get("success") is not True:
            return DialResult(ok=False, error="ElevenLabs did not accept the call")
        conversation = data.get("conversation_id") or ""
        sid = data.get("callSid") or ""
        if not (isinstance(conversation, str) and CONVERSATION_ID.fullmatch(conversation)
                and isinstance(sid, str) and CALL_SID.fullmatch(sid)):
            return DialResult(ok=False, error="ElevenLabs dial outcome unknown; check call history")
        return DialResult(ok=True, provider_sid=sid, conversation_id=conversation)
