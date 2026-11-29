"""Authenticated server tools and post-call events for the hosted ElevenLabs provider."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from .. import brief, consent, results, states
from ..elevenlabs import CONVERSATION_ID
from ..store import Store
from .settings import BridgeSettings

log = logging.getLogger(__name__)
QUESTION_TIMEOUT = 30
MAX_WEBHOOK_BYTES = 2 * 1024 * 1024
CALLBACK = {
    "status": "callback",
    "instruction": "Ask for other available times or next steps. Say you will call back after "
                   "checking, record the alternatives, then hang up without committing.",
}
OUTCOMES = frozenset({"success", "partial", "failed", "needs_followup"})


def _text(value: Any, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


async def _body(request: Request) -> bytes:
    content = bytearray()
    async for chunk in request.stream():
        content.extend(chunk)
        if len(content) > MAX_WEBHOOK_BYTES:
            raise HTTPException(413, "Webhook body is too large")
    return bytes(content)


def _json(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid JSON") from None
    if not isinstance(value, dict):
        raise HTTPException(400, "Expected a JSON object")
    return value


def _authenticated_tool(request: Request, token: str) -> None:
    supplied = request.headers.get("Authorization", "").encode()
    if not token or not hmac.compare_digest(supplied, f"Bearer {token}".encode()):
        raise HTTPException(403, "Invalid tool credential")


def valid_signature(secret: str, signature: str, raw: bytes, now: float) -> bool:
    try:
        pairs = dict(item.split("=", 1) for item in signature.split(","))
        stamp = pairs["t"]
        digest = pairs["v0"]
        if not secret or abs(now - int(stamp)) > 300:
            return False
    except (ValueError, KeyError):
        return False
    expected = hmac.new(secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256)
    return hmac.compare_digest(digest.encode(), expected.hexdigest().encode())


def _call(store: Store, conversation: object) -> dict | None:
    if not isinstance(conversation, str) or not CONVERSATION_ID.fullmatch(conversation):
        return None
    return store.call_for_conversation(conversation)


def _advance(store: Store, call_id: str, state: str, **fields: Any) -> dict | None:
    try:
        return states.transition(store, call_id, state, **fields)
    except states.IllegalTransition:
        return None


def _callback_state(store: Store, call: dict, event: str, data: dict,
                    store_transcripts: bool) -> None:
    cid = call["id"]
    if call["state"] in states.TERMINAL:
        return
    if event == "call_initiation_failure":
        reason = _text(data.get("failure_reason"), 40)
        state = {"busy": states.BUSY, "no-answer": states.NO_ANSWER}.get(reason, states.FAILED)
        if state == states.FAILED:
            outcome = "failed"
        else:
            outcome = state
        store.set_result_once(cid, {"outcome": outcome}, outcome)
        _advance(store, cid, state, outcome=outcome)
        return
    if call["state"] in {states.DIALING, states.RINGING}:
        _advance(store, cid, states.IN_PROGRESS)
    analysis = data.get("analysis")
    summary = analysis.get("transcript_summary") if isinstance(analysis, dict) else ""
    fallback = {"outcome": "needs_followup", "summary": results.scrub(_text(summary, 1500), call)}
    store.set_result_once(cid, fallback, "needs_followup")
    transcript = data.get("transcript")
    if isinstance(transcript, list):
        lines = []
        for turn in transcript:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role")
            line = _text(turn.get("message"), 3000)
            if role in ("agent", "user") and line:
                lines.append(("agent" if role == "agent" else "callee", line))
        opening = next((line for role, line in lines if role == "agent"), "")
        if opening:
            store.set_disclosure(cid, brief.disclosure_in(opening))
        if store_transcripts:
            store.import_transcript(cid, lines)
    for question in store.questions_for_call(cid):
        if question["status"] == "open":
            store.resolve_question(question["id"], "timeout")
    meta = data.get("metadata")
    duration = meta.get("call_duration_secs") if isinstance(meta, dict) else None
    fields = {"duration_s": duration} if type(duration) is int and duration >= 0 else {}
    _advance(store, cid, states.COMPLETED, **fields)


async def _wait_for_answer(store: Store, call_id: str, qid: str) -> dict:
    while True:
        question = store.get_question(qid)
        call = store.get_call(call_id)
        if not question or not call or call["state"] in states.TERMINAL:
            return {"status": "ended"}
        if store.hangup_requested(call_id):
            return {"status": "ended"}
        status = question["status"]
        if status == "answered":
            answer = question["answer"]
            if answer and not consent.text_fields(answer, store.consents(call_id)):
                return {"status": "approved", "answer": answer}
            return {"status": "declined"}
        if status == "declined":
            return {"status": "declined"}
        if status in {"timeout", "late"}:
            return CALLBACK
        remaining = question["deadline_at"] - store.clock()
        if remaining <= 0:
            store.resolve_question(qid, "timeout")
        else:
            await asyncio.sleep(min(0.2, remaining))


def register(app: FastAPI, *, settings: BridgeSettings, store: Store,
             get_client: Callable[[], Any]) -> None:
    env = settings.environ
    token = env.get("ELEVENLABS_TOOL_TOKEN", "")
    webhook_secret = env.get("ELEVENLABS_POST_CALL_SECRET", "")

    async def send_sms(body: str) -> None:
        await asyncio.wait_for(asyncio.to_thread(
            get_client().messages.create,
            to=env["HERMES_PHONE_SMS_OWNER_NUMBER"],
            from_=settings.twilio_from_number, body=body,
        ), timeout=5)

    async def send_followup(call_id: str) -> None:
        call = store.get_call(call_id)
        if not call or call["state"] != states.COMPLETED or call["outcome"] != "needs_followup":
            return
        questions = store.questions_for_call(call_id)
        if not any(q["status"] in {"timeout", "late"} for q in questions):
            return
        result = call["result"] or {}
        options = result.get("available_options")
        detail = (f"Options offered: {options}" if options else result.get("summary"))
        message = "\n".join([
            "Hermes: Follow-up needed for " + results.scrub(call["callee_name"], call, limit=100),
            detail or "Check Hermes for the call result.",
            f"Reply with a time, or CALLBACK {call_id} <option>, and Hermes will call back.",
        ])
        if not store.claim_sms_followup(call_id):
            return
        try:
            await send_sms(message)
        except Exception:  # noqa: BLE001 - Twilio errors may contain user data
            # A missing response may mean Twilio accepted the text. Avoid sending it twice.
            log.warning("Follow-up SMS delivery unknown for call %s", call_id)
        else:
            store.add_event(call_id, "sms_followup_accepted", {})

    @app.get("/elevenlabs/health")
    async def health() -> dict:
        if settings.missing_env():
            raise HTTPException(503, "Provider configuration incomplete")
        return {"ok": True}

    @app.post("/elevenlabs/ask-owner")
    async def ask_owner(request: Request) -> dict:
        _authenticated_tool(request, token)
        data = _json(await _body(request))
        call = _call(store, data.get("conversation_id"))
        if not call or call["state"] not in states.LIVE:
            raise HTTPException(404, "No matching active call")
        call_id = call["id"]
        if call["state"] in {states.DIALING, states.RINGING}:
            _advance(store, call_id, states.IN_PROGRESS)
        question = _text(data.get("question"), 280)
        offer = _text(data.get("offer"), 180)
        if not question or not offer or consent.classify_question("", question):
            return {"status": "declined"}
        if consent.text_fields(offer, set()):
            return {"status": "declined"}
        qid = "q" + hashlib.sha256(f"{call_id}:{offer.casefold()}".encode()).hexdigest()[:10]
        if not store.add_timed_question(qid, call_id, question, offer, QUESTION_TIMEOUT):
            if store.get_question(qid):
                return await _wait_for_answer(store, call_id, qid)
            return {"status": "busy"}
        if not _advance(store, call_id, states.ON_HOLD_FOR_USER):
            store.resolve_question(qid, "timeout")
            return CALLBACK
        message = (f"Hermes ({qid}): {question}\nOffer: {offer}\n"
                   f"Reply YES or NO within 30 seconds. If several are pending: PHONE {qid} YES.")
        store.mark_card_posted(qid, offer)
        try:
            await send_sms(message)
        except Exception:  # noqa: BLE001 - Twilio errors may contain user data
            log.warning("Approval SMS failed for call %s", call_id)
            store.resolve_question(qid, "timeout")
        try:
            return await _wait_for_answer(store, call_id, qid)
        finally:
            store.resolve_question(qid, "timeout")
            _advance(store, call_id, states.IN_PROGRESS)

    @app.post("/elevenlabs/report")
    async def report(request: Request) -> dict:
        _authenticated_tool(request, token)
        data = _json(await _body(request))
        call = _call(store, data.get("conversation_id"))
        if not call or call["state"] not in states.LIVE:
            raise HTTPException(404, "No matching active call")
        outcome = data.get("outcome")
        if not isinstance(outcome, str) or outcome not in OUTCOMES:
            raise HTTPException(422, "Unknown outcome")
        result = {"outcome": outcome}
        for name, limit in (("summary", 800), ("next_steps", 800),
                            ("confirmation_number", 100), ("available_options", 400)):
            value = results.scrub(_text(data.get(name), limit), call, limit=limit)
            if value:
                result[name] = value
        stored = store.set_result_once(call["id"], result, outcome)
        return {"stored": stored}

    @app.post("/elevenlabs/post-call")
    async def post_call(request: Request) -> dict:
        raw = await _body(request)
        if not valid_signature(webhook_secret, request.headers.get("ElevenLabs-Signature", ""),
                               raw, store.clock()):
            raise HTTPException(403, "Invalid webhook signature")
        event = _json(raw)
        event_type = event.get("type")
        if event_type not in ("post_call_transcription", "call_initiation_failure"):
            return {"ok": True}
        data = event.get("data")
        if not isinstance(data, dict):
            raise HTTPException(400, "Missing event data")
        if data.get("agent_id") != env.get("ELEVENLABS_AGENT_ID"):
            return {"ok": True}
        call = _call(store, data.get("conversation_id"))
        if not call:
            raise HTTPException(503, "Call not registered")
        _callback_state(store, call, event_type, data, settings.store_transcripts)
        if event_type == "post_call_transcription":
            await send_followup(call["id"])
        return {"ok": True}
