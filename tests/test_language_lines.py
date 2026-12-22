"""Spoken lines, instructions and tools follow the call language (es localised, others -> en)."""
from __future__ import annotations

from hermes_phone.bridge import realtime as rt
from hermes_phone.bridge.settings import BridgeSettings

ES = rt.PHRASES["es"]


def test_language_tags_and_spoken_names():
    assert rt.lang_key("es") == "es" and rt.lang_key("es-MX") == "es"
    assert rt.lang_key("ES_es") == "es" and rt.lang_key("en-GB") == "en"
    assert rt.lang_key("fr") == "en"  # unsupported language falls back to English
    assert rt.language_name("es") == "Spanish (Spain)"
    assert rt.language_name("es-ES") == "Spanish (Spain)"
    assert rt.language_name("es-MX") == "Spanish (Mexico)"
    assert rt.language_name("en") == "English"
    assert rt.language_name("en-GB") == "English (United Kingdom)"
    assert rt.language_name("es-419") == "Spanish (419)"  # unknown subtag kept, not Spain
    assert rt.language_name("en-IN") == "English (IN)"
    assert rt.language_name("fr-CA") == "fr-CA"  # unknown language: the raw tag is kept


def test_english_constants_are_the_default_builders():
    assert rt.filler_instructions() == rt.FILLER_INSTRUCTIONS
    assert rt.hold_reply_instructions() == rt.HOLD_REPLY_INSTRUCTIONS
    assert rt.timeout_instructions() == rt.TIMEOUT_INSTRUCTIONS
    assert rt.goodbye_instructions() == rt.GOODBYE_INSTRUCTIONS
    assert rt.filler_instructions("fr") == rt.FILLER_INSTRUCTIONS


def test_instruction_builders_use_the_spanish_lines():
    assert ES["filler"] in rt.filler_instructions("es")
    assert ES["filler2"] in rt.filler_instructions("es")
    assert ES["hold_reply"] in rt.hold_reply_instructions("es")
    assert ES["timeout"] in rt.timeout_instructions("es")
    assert ES["goodbye"] in rt.goodbye_instructions("es")
    assert rt.filler_instructions("es-MX") == rt.filler_instructions("es")
    for text in (rt.filler_instructions("es"), rt.hold_reply_instructions("es"),
                 rt.timeout_instructions("es"), rt.goodbye_instructions("es")):
        assert rt.FILLER_LINE not in text and rt.HOLD_REPLY_LINE not in text
        assert rt.TIMEOUT_LINE not in text and rt.GOODBYE_LINE not in text


def test_build_instructions_for_a_spanish_call():
    payload = {"callee_name": "Taller", "user_name": "Angel", "goal": "Pedir presupuesto",
               "facts": {}, "opening_line": "Hola.", "language": "es"}
    text = rt.build_instructions(payload)
    assert "Speak Spanish (Spain)" in text
    assert 'say exactly: "' + ES["hold"] + '"' in text
    assert 'say exactly: "' + ES["timeout"] + '"' in text
    assert rt.HOLD_LINE not in text and rt.TIMEOUT_LINE not in text
    en = rt.build_instructions(dict(payload, language="en"))
    assert "Speak English" in en and rt.HOLD_LINE in en and rt.TIMEOUT_LINE in en


def test_tools_are_localized_per_call_without_mutating_the_shared_list():
    en_tools = rt.build_tools("en")
    es_tools = rt.build_tools("es")
    assert en_tools == rt.TOOLS and en_tools is not rt.TOOLS
    assert rt.HOLD_LINE in en_tools[0]["description"]
    es_desc = es_tools[0]["description"]
    assert ES["hold"] in es_desc and rt.HOLD_LINE not in es_desc
    assert rt.HOLD_LINE in rt.TOOLS[0]["description"]  # shared schemas untouched
    assert rt.build_tools("es-MX") == es_tools


def test_session_update_uses_the_call_language():
    settings = BridgeSettings(openai_api_key="sk-test")
    payload = {"callee_name": "Taller", "user_name": "Angel", "goal": "x", "facts": {},
               "opening_line": "Hola.", "language": "es"}
    session = rt.session_update(settings, payload)["session"]
    assert "Speak Spanish (Spain)" in session["instructions"]
    assert ES["hold"] in session["tools"][0]["description"]
