"""Brief builder, opening line, cost estimate, voice payload and approval card text."""
from __future__ import annotations

import math
import re
from typing import Any

from . import consent

DISCLOSURE = "Hi, this is an AI assistant calling on behalf of {user_name}."
DISCLOSURE_ES = "Hola, soy un asistente de IA que llama de parte de {user_name}."
DISCLOSURE_ES_NAMED = ("Hola, soy un asistente de IA llamado {agent_name} y llamo de parte "
                       "de {user_name}.")
RECORDED = "This call may be recorded."
RECORDED_ES = "Esta llamada puede ser grabada."
DEFAULT_MAX_DURATION_S = 300
DEFAULT_QUESTION_TIMEOUT_S = 75
MIN_QUESTION_TIMEOUT_S = 30
MAX_QUESTION_TIMEOUT_S = 120
HARD_MAX_DURATION_S = 900
MIN_DURATION_S = 30
COST_PER_MINUTE_USD = 0.25  # rough Twilio + Realtime estimate, shown as an estimate only
DEFAULT_USER_NAME = "my user"
DEFAULT_USER_NAME_ES = "mi usuario"
WONT_SHARE_ALWAYS = "card data, address, ID numbers, anything not listed above"


def _is_spanish(language: str | None) -> bool:
    base = str(language or "").strip().lower().replace("_", "-").split("-")[0]
    return base == "es"


MAX_AGENT_NAME_LEN = 40
MAX_AGENT_NAME_WORDS = 3
_NOT_NAME_CHARS_RE = re.compile(r"[^\w '\-]", re.UNICODE)


def clean_agent_name(raw: Any) -> str:
    """Display name the assistant may say in its introduction: one short line of plain text.

    Sentence punctuation, newlines and symbols are dropped, and anything longer than a
    few words is rejected, so a name can never end the disclosure sentence early or carry
    instructions into the opening line.
    """
    text = " ".join(str(raw or "").replace("_", " ").split())
    name = " ".join(_NOT_NAME_CHARS_RE.sub(" ", text).split())[:MAX_AGENT_NAME_LEN].strip()
    if len(name.split()) > MAX_AGENT_NAME_WORDS:  # a sentence, not a name
        return ""
    return name


def opening_line(user_name: str, record: bool = False, language: str = "en",
                 agent_name: str = "") -> str:
    """First thing the callee hears. AI disclosure is always the first sentence.

    Spanish is the only translated language; other languages keep the English line (the
    disclosure must never be dropped for an unknown language). agent_name is used only on
    the Spanish line, always after "asistente de IA", never before it.
    """
    name = (user_name or "").strip()
    if _is_spanish(language):
        agent = clean_agent_name(agent_name)
        line = (DISCLOSURE_ES_NAMED.format(agent_name=agent, user_name=name or DEFAULT_USER_NAME_ES)
                if agent else DISCLOSURE_ES.format(user_name=name or DEFAULT_USER_NAME_ES))
        if record:
            line += " " + RECORDED_ES
        return line
    line = DISCLOSURE.format(user_name=name or DEFAULT_USER_NAME)
    if record:
        line += " " + RECORDED
    return line


# The disclosure only counts when the caller identifies itself as an AI in the FIRST sentence.
# The identification must be grammatical ("this is an AI assistant", "soy un asistente de IA"),
# not just an AI mention anywhere near a pronoun: "I am calling about AI", "soy Marta y llamo
# por un curso de inteligencia artificial" and "I am not an AI assistant" do not count.
_EN_DISCLOSURE_RE = re.compile(
    r"\b(?:this is|i am|i'm|here is|you are speaking with|you're speaking with)\s+"
    r"(?:(?:an?|the|your)\s+)?"
    r"(?:ai|artificial intelligence|automated|digital)(?:\s+assistant)?\b", re.I)
_NEGATED_PREFIX_RE = re.compile(r"(?:\bnot|\bnever|\bno|\bnunca|\bjamás|n't)\s+$", re.I)
_ES_DISCLOSURE_RE = re.compile(
    r"\b(?:soy|habla|le habla|te habla|está hablando con|estás hablando con)\s+"
    r"(?:(?:un|una|el|la)\s+)?"
    r"(?:asistente de ia|asistente de inteligencia artificial|asistente automatizado"
    r"|inteligencia artificial)\b", re.I)


def _first_sentence(text: str) -> str:
    flat = " ".join(str(text or "").replace("A.I.", "AI").split())
    end = re.search(r"[.!?…]+", flat)
    return flat[:end.start()] if end else flat


def disclosure_in(text: str) -> bool:
    """Does this agent line open with the AI disclosure (SPEC criterion 4)?

    Only the first sentence counts, and it must identify the caller as an AI in so many words
    ("this is an AI assistant", "soy un asistente de IA"); a passing mention of AI, a mention in
    a later sentence or a negated one ("No soy un asistente de IA", "I am not an AI assistant")
    does not count. This is an audit signal on the agent's first transcript line, not an
    enforcement mechanism: the forced opening line is what makes the disclosure happen.
    """
    first = _first_sentence(text)
    if not first or len(first) > 240:
        return False
    for rx in (_EN_DISCLOSURE_RE, _ES_DISCLOSURE_RE):
        for match in rx.finditer(first):
            if not _NEGATED_PREFIX_RE.search(first[:match.start()]):
                return True
    return False


def clamp_duration(value: Any, default: int = DEFAULT_MAX_DURATION_S) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(MIN_DURATION_S, min(HARD_MAX_DURATION_S, n))


def clamp_question_timeout(value: Any) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = DEFAULT_QUESTION_TIMEOUT_S
    return max(MIN_QUESTION_TIMEOUT_S, min(MAX_QUESTION_TIMEOUT_S, n))


def estimate_cost_usd(duration_s: int) -> float:
    return round(math.ceil(duration_s / 60) * COST_PER_MINUTE_USD, 2)


def build_brief(*, callee_name: str, number: str, number_source: str, goal: str,
                facts: dict[str, Any], sensitive_requested: list[str], granted: set[str],
                user_name: str, max_duration_s: int, record: bool, leave_voicemail: bool,
                language: str, quiet_hours_override: bool,
                question_timeout_s: int = DEFAULT_QUESTION_TIMEOUT_S,
                agent_name: str = "") -> dict:
    safe, withheld = consent.build_safe_facts(facts, granted)
    needs_consent = [f for f in sensitive_requested if f not in granted]
    default_name = DEFAULT_USER_NAME_ES if _is_spanish(language) else DEFAULT_USER_NAME
    display_name = (user_name or "").strip() or default_name
    return {
        "who": callee_name,
        "number": number,
        "number_source": number_source or "unspecified",
        "goal": consent.redact_text(goal, granted),
        "opening_line": opening_line(display_name, record, language, agent_name),
        "will_share": safe,
        "wont_share": [WONT_SHARE_ALWAYS, *withheld],
        "needs_consent": needs_consent,
        "limits": {
            "max_duration_s": max_duration_s,
            "max_cost_estimate_usd": estimate_cost_usd(max_duration_s),
            "recording": bool(record),
            "voicemail_message": bool(leave_voicemail),
            "question_timeout_s": clamp_question_timeout(question_timeout_s),
        },
        "language": language,
        "quiet_hours_override": bool(quiet_hours_override),
        "user_name": display_name,
        "agent_name": clean_agent_name(agent_name),
    }


def refresh_brief(call: dict, granted: set[str]) -> dict:
    """Recompute the public parts of a stored brief after consent changed. Returns the new brief
    (without raw facts); the caller persists it merged with the raw data."""
    old = call["brief"]
    return build_brief(
        callee_name=call["callee_name"], number=call["number"],
        number_source=call.get("number_source") or "", goal=call["goal"],
        facts=old.get("facts_raw", {}), sensitive_requested=old.get("sensitive_requested", []),
        granted=granted, user_name=old.get("user_name", ""),
        max_duration_s=old["limits"]["max_duration_s"], record=old["limits"]["recording"],
        leave_voicemail=old["limits"]["voicemail_message"], language=old.get("language", "en"),
        quiet_hours_override=old.get("quiet_hours_override", False),
        question_timeout_s=old["limits"].get("question_timeout_s", DEFAULT_QUESTION_TIMEOUT_S),
        agent_name=old.get("agent_name", ""))


def voice_payload(call: dict, granted: set[str]) -> dict:
    """Everything the voice model may ever see for a call. Built only from consent-filtered data.

    P2 must build the Realtime session instructions and tool outputs from this dict only.
    """
    brief = call["brief"]
    raw_facts = brief.get("facts_raw", {})
    safe, _ = consent.build_safe_facts(raw_facts, granted)
    return {
        "call_id": call["id"],
        "callee_name": call["callee_name"],
        "goal": consent.redact_text(call["goal"], granted),
        "opening_line": brief["opening_line"],
        "facts": safe,
        "language": brief.get("language", "en"),
        "max_duration_s": brief["limits"]["max_duration_s"],
        "record": brief["limits"]["recording"],
        "leave_voicemail": brief["limits"]["voicemail_message"],
        "user_name": brief["user_name"],
    }


def format_card(brief: dict, call_id: str) -> str:
    lim = brief["limits"]
    lines = [
        f"Call brief {call_id}",
        f"Who: {brief['who']}",
        f"Number: {brief['number']} (source: {brief['number_source']})",
        f"Goal: {brief['goal']}",
        f'Opening line: "{brief["opening_line"]}"',
    ]
    if brief["will_share"]:
        shared = "; ".join(f"{k}: {_fmt(v)}" for k, v in brief["will_share"].items())
    else:
        shared = "nothing beyond the goal"
    lines.append(f"Will share: {shared}")
    lines.append("Won't share: " + "; ".join(brief["wont_share"]))
    if brief["needs_consent"]:
        lines.append("Needs your consent to share: " + ", ".join(brief["needs_consent"])
                     + " (left out unless you allow it when asked during the call)")
    lines.append(
        f"Limits: max {lim['max_duration_s']} s, "
        f"est. cost up to ${lim['max_cost_estimate_usd']:.2f}, "
        f"recording {'on' if lim['recording'] else 'off'}"
    )
    if brief["quiet_hours_override"]:
        lines.append("Quiet hours override: yes")
    lines.append('Reply "call" to dial or "cancel".')
    return "\n".join(lines)


def _fmt(value: Any) -> str:
    return value if isinstance(value, str) else str(value)
