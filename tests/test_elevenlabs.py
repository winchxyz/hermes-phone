"""Hosted provider lifecycle tests with fake voice and SMS transports."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import OTHER_NUMBER, TEST_NUMBER

from hermes_phone import commands, hooks, mode, relay, reply, states, tools
from hermes_phone.bridge.app import create_app
from hermes_phone.bridge.settings import BridgeSettings
from hermes_phone.elevenlabs import ElevenLabsDialer

CONVERSATION = "conv_" + "7" * 24
RECAP_CALL = "c001abcde"
SID = "CA" + "1" * 32
OWNER = "+14155550122"
AUTH = {"Authorization": "Bearer test-tool"}
QUESTION = {
    "conversation_id": CONVERSATION,
    "question": "The host offered 8 p.m. for two. Is that okay?",
    "offer": "8 p.m. for two",
}
ENV = {
    **dict.fromkeys(mode.ELEVENLABS_ENV, "test"),
    mode.MODE_ENV: mode.ELEVENLABS,
    "ELEVENLABS_TOOL_TOKEN": "test-tool",
    "ELEVENLABS_POST_CALL_SECRET": "test-post",
    "HERMES_PHONE_SMS_OWNER_NUMBER": OWNER,
    "HERMES_PHONE_TEST_ALLOWLIST": TEST_NUMBER,
}


class SMS:
    def __init__(self):
        self.messages = self
        self.sent = []

    def create(self, **kwargs):
        self.sent.append(kwargs)


@pytest.fixture
def setup(store):
    store.create_call(
        "c1", state=states.DIALING, callee_name="Test Restaurant", number=TEST_NUMBER,
        number_source="owner", goal="a table for two", brief={"limits": {"max_duration_s": 120}},
        session_id="dashboard",
    )
    store.update_call("c1", provider_sid=SID, conversation_id=CONVERSATION)
    sms = SMS()
    app = create_app(BridgeSettings(environ=ENV, twilio_from_number="+14155550123"),
                     store=store, twilio_client=sms)
    return app, sms, tools.PhoneService(store=store, environ=ENV)


async def question_pending(client, sms):
    task = asyncio.create_task(client.post("/elevenlabs/ask-owner", json=QUESTION, headers=AUTH))
    async with asyncio.timeout(2):
        while not sms.sent:
            await asyncio.sleep(0.01)
    return task


@pytest.mark.asyncio
async def test_approved_sms_from_other_session(setup, store):
    app, sms, svc = setup
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://phone.example.test") as client:
        pending = await question_pending(client, sms)
        assert sms.sent[0]["to"] == OWNER
        assert "30 seconds" in sms.sent[0]["body"]
        assert not reply.try_handle(svc, "yes", "sms-session", "+14155550199", "sms")
        assert reply.try_handle(svc, "yes", "sms-session", OWNER, "sms").startswith("Sent.")
        assert (await pending).json() == {"status": "approved", "answer": QUESTION["offer"]}
        # Provider retries the same logical offer without sending another SMS.
        assert (await client.post("/elevenlabs/ask-owner", json=QUESTION,
                                  headers=AUTH)).json()["status"] == "approved"
        assert len(sms.sent) == 1
        assert store.get_call("c1")["state"] == states.IN_PROGRESS


@pytest.mark.asyncio
async def test_exact_deadline_falls_back_and_keeps_late_answer(setup, clock, store):
    app, sms, svc = setup
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://phone.example.test") as client:
        pending = await question_pending(client, sms)
        clock.advance(30)
        assert "saved for the callback" in reply.try_handle(svc, "yes", "sms", OWNER, "sms")
        result = (await pending).json()
        assert result["status"] == "callback"
        assert "other available times" in result["instruction"]
        assert store.questions_for_call("c1")[0]["status"] == "late"


@pytest.mark.asyncio
async def test_no_reply_timeout_and_signed_outcome(setup, clock, store):
    app, sms, svc = setup
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://phone.example.test") as client:
        pending = await question_pending(client, sms)
        clock.advance(31)
        assert (await pending).json()["status"] == "callback"
        assert store.questions_for_call("c1")[0]["status"] == "timeout"
        assert "saved for the callback" in reply.try_handle(svc, "yes", "sms", OWNER, "sms")
        options = "6, 7, or 8 p.m. tonight, or 9 p.m. tomorrow"
        report = {"conversation_id": CONVERSATION, "outcome": "needs_followup",
                  "summary": "No reservation was made", "next_steps": "Call back",
                  "available_options": options}
        assert (await client.post("/elevenlabs/report", json=report)).status_code == 403
        assert (await client.post("/elevenlabs/report", json=report, headers=AUTH)).is_success
        event = {"type": "post_call_transcription", "data": {
            "agent_id": ENV["ELEVENLABS_AGENT_ID"], "conversation_id": CONVERSATION,
            "metadata": {"call_duration_secs": 41},
        }}
        raw = json.dumps(event).encode()
        stamp = str(int(clock()))
        signed = hmac.new(b"test-post", stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
        headers = {"ElevenLabs-Signature": f"t={stamp},v0={signed}"}
        assert (await client.post("/elevenlabs/post-call", content=raw)).status_code == 403
        for _ in range(2):
            assert (await client.post("/elevenlabs/post-call", content=raw,
                                      headers=headers)).is_success
        call = store.get_call("c1")
        assert call["state"] == states.COMPLETED
        assert call["duration_s"] == 41
        assert call["result"]["available_options"] == options
        assert len(sms.sent) == 2
        assert sms.sent[1]["to"] == OWNER
        assert options in sms.sent[1]["body"]
        assert "Hermes will call back" in sms.sent[1]["body"]
        assert any(e["kind"] == "sms_followup_accepted" for e in store.events("c1"))


def test_dial_is_explicit_and_uses_the_hosted_agent(monkeypatch):
    delivered = []

    def post(url, **kwargs):
        delivered.append(kwargs["json"])
        return SimpleNamespace(is_error=False, json=lambda: {
            "success": True, "callSid": SID, "conversation_id": CONVERSATION,
        })

    monkeypatch.setattr(httpx, "post", post)
    dialer = ElevenLabsDialer(ENV)
    payload = {"goal": "a table for two", "facts": {"party_size": 2},
               "callee_name": "Bistro", "user_name": "Tester", "language": "en",
               "max_duration_s": 120, "opening_line": "Hello, this is an AI assistant."}
    assert not dialer.place_call({"number": "+12025550128"}, payload).ok
    assert not delivered
    result = dialer.place_call({"id": "c1", "number": TEST_NUMBER}, payload)
    assert result.ok and result.conversation_id == CONVERSATION and result.provider_sid == SID
    assert delivered[0]["call_recording_enabled"] is False
    assert delivered[0]["conversation_initiation_client_data"]["dynamic_variables"][
        "hermes_goal"] == "a table for two"
    assert delivered[0]["conversation_initiation_client_data"]["conversation_config_override"][
        "conversation"]["max_duration_seconds"] == 120


def test_non_allowlisted_destination_requires_exact_one_use_card(monkeypatch, store, ctx):
    sent = []

    def post(_url, **kwargs):
        sent.append(kwargs["json"]["to_number"])
        return SimpleNamespace(is_error=False, json=lambda: {
            "success": True, "callSid": SID, "conversation_id": CONVERSATION,
        })

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(relay, "start_watcher", lambda *_: None)
    args = {"callee_name": "Saved contact", "number": OTHER_NUMBER, "goal": "Relay a message."}
    original_chat = {"session_id": "owner-chat", "user_id": "owner"}
    tools.configure(store=store, ctx=ctx, environ=ENV)
    assert "allowlist" in json.loads(tools.phone_prepare(args, **original_chat))["error"]
    env = dict(ENV, **{mode.APPROVE_DESTINATIONS_ENV: "1"})
    dialer = ElevenLabsDialer(env, store=store, http_get=lambda *_: 200)
    tools.configure(store=store, ctx=ctx, environ=env, dialer=dialer)
    assert "emergency number" in json.loads(tools.phone_prepare(
        dict(args, number="911"), **original_chat,
    ))["error"]
    prepared = json.loads(tools.phone_prepare(args, **original_chat))
    cid = prepared["call_id"]
    assert OTHER_NUMBER in prepared["card"]
    assert "Not approved" in json.loads(tools.phone_call({"call_id": cid}))["error"]
    assert "Cannot approve" in commands.phone_command(
        f"approve {cid} confirm", session_id="another-chat", user_id="someone-else",
    )
    assert not dialer.place_call(store.get_call(cid), {}).ok
    assert "Reply CALL" in reply.try_handle(tools.get_service(), "yes", "owner-chat", "owner")
    assert sent == []
    assert "Dialing" in reply.try_handle(tools.get_service(), "call", "owner-chat", "owner")
    assert sent == [OTHER_NUMBER]
    approval = store.get_approval(cid)
    assert approval["approved_number"] == OTHER_NUMBER
    assert approval["destination_claimed_at"] is not None
    assert not dialer.place_call(store.get_call(cid), {}).ok
    assert not dialer.place_call({"id": cid, "number": "+14155550149"}, {}).ok
    assert sent == [OTHER_NUMBER]


def recorded_recap(store, call_id):
    original = "Could I book a table for two at 9 p.m.?"
    store.create_call(
        call_id, state=states.COMPLETED, callee_name="Test Restaurant", number=TEST_NUMBER,
        number_source="owner", goal=original, brief={"goal": original},
        session_id="dashboard",
    )
    store.set_result_once(call_id, {
        "outcome": "needs_followup",
        "available_options": "6, 7, or 8 p.m. tonight, or 9 p.m. tomorrow",
    }, "needs_followup")
    store.add_event(call_id, "sms_followup_accepted", {})


@pytest.mark.parametrize(("message", "choice"), [
    ("yeah, 8 p.m. is fine", "8 p.m."),
    ("6 pm is fine. Can you let them know?", "6 pm"),
])
def test_owner_sms_choice_approves_one_callback(monkeypatch, store, ctx, message, choice):
    recorded_recap(store, RECAP_CALL)
    dialer = tools.NullDialer()
    service = tools.PhoneService(store=store, ctx=ctx, dialer=dialer, environ=ENV)
    monkeypatch.setattr(tools, "_service", service)
    monkeypatch.setattr(relay, "start_watcher", lambda *_: None)
    identifiers = {"session_id": "sms-session", "platform": "sms"}
    assert hooks.pre_llm_call(user_message=message, sender_id="+14155550199",
                              **identifiers) is None
    assert not reply.try_handle(service, "Would 8 p.m. work?", "sms-session", OWNER, "sms")
    assert not dialer.calls
    response = hooks.pre_llm_call(user_message=message, sender_id=OWNER, **identifiers)
    assert response["action"] == "block"
    retry_ids = store.retries_of(RECAP_CALL)
    assert len(retry_ids) == 1
    new = store.get_call(retry_ids[0]["id"])
    assert response["message"].startswith(f"Got {choice.rstrip('.')}. Approved. Dialing")
    assert new["state"] == states.DIALING
    assert new["number"] == TEST_NUMBER
    assert new["session_id"] == "sms-session"
    assert f"go ahead with {choice.rstrip('.')}" in new["goal"]
    assert new["brief"]["facts_raw"]["Selected option"] == choice
    assert "9 p.m. tomorrow" in new["brief"]["facts_raw"]["Previously offered options"]
    approval = store.get_approval(new["id"])
    assert approval["user_id"] == OWNER and approval["used_at"] is not None
    assert not ctx.messages
    assert "already dialing" in reply.try_handle(service, message, "sms-session", OWNER, "sms")
    assert store.retries_of(RECAP_CALL) == retry_ids
    assert len(dialer.calls) == 1
    assert dialer.calls[0]["number"] == TEST_NUMBER


def test_sms_callback_respects_dial_gap_and_can_retry_same_approval(monkeypatch, store, clock, ctx):
    recorded_recap(store, RECAP_CALL)
    store.update_call(RECAP_CALL, dialed_at=clock())
    dialer = tools.NullDialer()
    service = tools.PhoneService(store=store, ctx=ctx, dialer=dialer, environ=ENV)
    monkeypatch.setattr(tools, "_service", service)
    monkeypatch.setattr(relay, "start_watcher", lambda *_: None)
    assert "Called this number moments ago" in reply.try_handle(
        service, "8 p.m. is fine", "sms", OWNER, "sms",
    )
    retry_id = store.retries_of(RECAP_CALL)[0]["id"]
    assert store.get_approval(retry_id)["used_at"] is None
    assert not dialer.calls
    clock.advance(60)
    assert "Dialing" in reply.try_handle(service, "8 p.m. is fine", "sms", OWNER, "sms")
    assert len(dialer.calls) == 1
    assert dialer.calls[0]["call_id"] == retry_id


def test_duplicate_sms_during_dial_start_does_not_interrupt_callback(monkeypatch, store, ctx):
    recorded_recap(store, RECAP_CALL)
    dialer = tools.NullDialer()
    service = tools.PhoneService(store=store, ctx=ctx, dialer=dialer, environ=ENV)
    monkeypatch.setattr(tools, "_service", service)
    monkeypatch.setattr(relay, "start_watcher", lambda *_: None)
    consume = store.consume_approval
    selection = (service, "yeah, 8 p.m. is fine", "sms", OWNER, "sms")

    def consume_then_receive_duplicate(call_id):
        assert consume(call_id)
        assert "already used" in reply.try_handle(*selection)
        return True

    monkeypatch.setattr(store, "consume_approval", consume_then_receive_duplicate)
    assert "Dialing" in reply.try_handle(*selection)
    assert len(dialer.calls) == 1


def test_sms_owner_can_disambiguate_recaps_by_call_id(monkeypatch, store, ctx):
    other = "c1234abcd"
    for call_id in (RECAP_CALL, other):
        recorded_recap(store, call_id)
    dialer = tools.NullDialer()
    service = tools.PhoneService(store=store, ctx=ctx, dialer=dialer, environ=ENV)
    monkeypatch.setattr(tools, "_service", service)
    monkeypatch.setattr(relay, "start_watcher", lambda *_: None)
    assert reply.try_handle(service, "6 pm", "sms", OWNER, "sms").startswith("Which follow-up?")
    assert not dialer.calls
    assert reply.try_handle(service, f"CALLBACK {other} 9 p.m. tomorrow", "sms",
                            OWNER, "sms").startswith("Got 9 p.m. tomorrow.")
    assert not store.retries_of(RECAP_CALL)
    assert len(store.retries_of(other)) == 1
    assert len(dialer.calls) == 1
