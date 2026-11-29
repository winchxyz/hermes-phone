"""Plain-text replies: answer a callee question or approve a call without typing a command.

Runs from the ``pre_llm_call`` hook. The hook only ever sees a message the human typed in that
chat (the model cannot produce it), so a reply of "call" or "yes" is the same explicit human
decision as ``/phone approve``. Everything is bound to the session that started the call.
A handled message returns the text to show; the hook then blocks the LLM turn (no model call).
Anything not recognised returns None and passes through to the model unchanged.
"""
from __future__ import annotations

import re
from typing import Any

from . import commands, mode, relay, safety, states

MAX_PLAIN_LEN = 300  # longer messages are conversation, not an answer
EXPLICIT_CALL_WORDS = frozenset({"call", "звони", "позвони"})
APPROVE_WORDS = EXPLICIT_CALL_WORDS | {"yes", "go", "approve", "да"}
CANCEL_WORDS = frozenset({"cancel", "no", "нет", "отмена", "отменить"})
YES_WORDS = frozenset({"yes", "ok", "okay", "yep", "sure", "да", "ок", "ага"})
DECLINE_WORDS = frozenset({"no", "nope", "decline", "don't share", "dont share", "do not share",
                           "не говори", "нет", "не надо"})
_TRIM = re.compile(r"^[\s\W_]+|[\s\W_]+$")


def normalize(text: str) -> str:
    return _TRIM.sub("", (text or "").lower().replace("’", "'")).strip()


def try_handle(svc: Any, message: Any, session_id: str, sender: str = "",
               platform: str = "") -> str | None:
    """Text to show the user when this message was a reply to a pending card, else None."""
    if not isinstance(message, str) or not session_id:
        return None
    text = message.strip()
    if not text or text.startswith("/") or len(text) > MAX_PLAIN_LEN:
        return None
    if mode.resolve(svc.environ).name == mode.ELEVENLABS and platform.lower() in (
        "sms", "platform.sms"
    ):
        response = _sms_answer(svc, text, sender, session_id)
        if response is not None:
            return response
    store = svc.store
    questions = [q for q in store.open_questions_for_session(session_id)
                 if q.get("deadline_at") is None]
    if questions:
        return _answer(svc, questions, text, sender or platform)
    return _approval(svc, session_id, normalize(text), sender, platform)


SMS_YES = YES_WORDS | {"yes please", "that's fine", "that works", "that's okay"}
SMS_QUESTION_WINDOW = 24 * 60 * 60
_CALLBACK_REPLY = re.compile(r"callback\s+(c[0-9a-f]{8})\s+(\w.*)", re.IGNORECASE)
_TIME_REPLY = re.compile(
    r"(?:(?:yeah|yes|yep|okay|ok|sure)\s*,?\s+)?"
    r"(?P<choice>(?:(?:today|tonight|tomorrow)\s+(?:at\s+)?)?"
    r"(?:1[0-2]|0?[1-9])(?::[0-5][0-9])?\s*[ap]\.?m\.?"
    r"(?:\s+(?:today|tonight|tomorrow))?)"
    r"(?:\s+(?:is fine|is good|works(?: for me)?|please))?[.!]?"
    r"(?:\s+can you let them know\??)?",
    re.IGNORECASE,
)


def _sms_answer(svc: Any, text: str, sender: str, session_id: str) -> str | None:
    owner = svc.environ.get("HERMES_PHONE_SMS_OWNER_NUMBER")
    if not owner or sender != owner:
        return None
    match = re.fullmatch(r"(?i)phone\s+(q[0-9a-f]{10})\s+(.+)", text)
    word = normalize(match[2] if match else text)
    explicit = _CALLBACK_REPLY.fullmatch(text)
    time_reply = _TIME_REPLY.fullmatch(text)
    if not (match or explicit or time_reply or word in SMS_YES or word in DECLINE_WORDS):
        return None
    now = svc.store.clock()
    questions = svc.store.recent_sms_questions(now - SMS_QUESTION_WINDOW)
    if explicit or (time_reply and not any(q["status"] == "open" for q in questions)):
        followups = svc.store.recent_sms_followups(now - SMS_QUESTION_WINDOW)
        if explicit:
            followups = [f for f in followups if f["id"] == explicit[1].lower()]
        if len(followups) > 1:
            return "Which follow-up? Reply CALLBACK <call ID> <choice> using the ID in the recap."
        if followups:
            choice = explicit[2].strip() if explicit else time_reply["choice"]
            return commands.call_sms_callback(followups[0]["id"], choice, {
                "session_id": session_id, "user_id": sender, "platform": "sms",
            })
        if explicit:
            return "I couldn't find a recent SMS recap for that call."
    if not match and word not in SMS_YES and word not in DECLINE_WORDS:
        return None
    qs = questions
    if match:
        qs = [q for q in qs if q["id"] == match[1].lower()]
        if not qs:
            return "That phone offer is closed or unknown."
    if not qs:
        return None
    if len(qs) > 1:
        ids = ", ".join(q["id"] for q in qs)
        return f"Which offer? Reply PHONE <offer ID> YES or NO. Offer IDs: {ids}."
    q = qs[0]
    if word in DECLINE_WORDS:
        if q["status"] == "open" and svc.store.clock() < q["deadline_at"]:
            if svc.store.resolve_question(q["id"], "declined") == "declined":
                return "Offer declined."
        return "The call moved on after the reply window closed."
    answer = q["card_suggestion"] if word in SMS_YES else match[2].strip()
    return relay.answer_question(svc, q["id"], answer, sender, authenticated_sms=True)


# ---- questions --------------------------------------------------------------------------------
def _answer(svc: Any, questions: list[dict], text: str, user: str) -> str:
    if len(questions) > 1:
        return ("More than one question is waiting. Answer one by id: /phone answer <id> <text>\n"
                + relay.list_open(svc))
    q = questions[0]
    call = svc.store.get_call(q["call_id"])
    if call is None:
        return ""
    word = normalize(text)
    who = call["callee_name"]
    if word in DECLINE_WORDS:
        relay.answer_question(svc, q["id"], "decline", user)
        return f"Okay, nothing was shared with {who}."
    if q["kind"] == "consent":
        fld = q.get("consent_field") or "that"
        return (f"{who} is asking for your {fld}. That needs your explicit consent for this call "
                f"only: /phone consent {call['id']} {fld} (your stored value), or "
                f"/phone answer {q['id']} <value>. Reply \"decline\" to not share.")
    if word in YES_WORDS:
        suggestion = str(q.get("card_suggestion") or "").strip()
        if not suggestion:
            return relay.NEED_ANSWER
        text = suggestion
    out = relay.answer_question(svc, q["id"], text, user)
    if out.startswith("Sent."):
        return f'Sent to {who}: "{text.strip()[:relay.MAX_ANSWER]}"'
    return out


# ---- approvals --------------------------------------------------------------------------------
def _approval(svc: Any, session_id: str, word: str, sender: str, platform: str) -> str | None:
    if word not in APPROVE_WORDS and word not in CANCEL_WORDS:
        return None
    store = svc.store
    waiting = []
    for row in store.awaiting_for_session(session_id):
        call = states.expire_if_stale(store, row["id"])
        if call is not None and call["state"] == states.AWAITING_APPROVAL:
            waiting.append(call)
    if not waiting:
        return None
    if word in CANCEL_WORDS and len(waiting) > 1:
        for older in waiting[:-1]:
            commands.cancel_by_reply(older["id"])
    call = waiting[-1]  # the newest card is the one the user is looking at
    kwargs = {"user_id": sender or platform or "local", "session_id": session_id,
              "platform": platform}
    if word in APPROVE_WORDS:
        if (word not in EXPLICIT_CALL_WORDS and mode.per_call_destinations(svc.environ)
                and not safety.check_allowlist(call["number"], svc.environ).ok):
            return f"Reply CALL to approve dialing {call['number']} for call {call['id']}."
        return commands.approve_by_reply(call["id"], kwargs)
    return commands.cancel_by_reply(call["id"])
