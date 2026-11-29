# ElevenLabs voice calls

In ElevenLabs mode, Hermes Phone prepares and approves the call. ElevenLabs
runs the conversation, including speech recognition, the voice model, and
turn taking. Hermes Phone handles owner decisions and posts the result to
the conversation that started the call. The call brief is filtered through
the same per-call consent checks used by Twilio mode.

When the owner asks for a calendar-aware booking, the Hermes agent looks up
availability before preparing the brief. It provides the preferred time and
`authorized_alternatives` using explicit dates and time zones. The hosted voice
agent receives only the brief. When asked to relay a message, Hermes can resolve
the recipient through connected contacts and include `message_to_relay` in the
approved facts.

## Runtime settings

| Setting | Value |
|---|---|
| `HERMES_PHONE_MODE` | `elevenlabs` |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` | The Twilio credentials and E.164 sender used for SMS and hangup |
| `HERMES_PHONE_ELEVENLABS_API_KEY` | Dedicated ElevenLabs API key with ElevenAgents Write |
| `ELEVENLABS_AGENT_ID`, `ELEVENLABS_PHONE_NUMBER_ID` | The hosted agent and its imported Twilio number ID |
| `ELEVENLABS_TOOL_TOKEN` | Random bearer token shared with the two server tools |
| `ELEVENLABS_POST_CALL_SECRET` | Signing secret for the ElevenLabs post-call webhook |
| `HERMES_PHONE_SMS_OWNER_NUMBER` | The owner's E.164 mobile number, also allowlisted in the Hermes Twilio SMS channel |
| `HERMES_PHONE_TEST_ALLOWLIST` | The E.164 numbers authorized for calls |
| `HERMES_PHONE_APPROVE_DESTINATIONS` | Optional operator setting. Set to `1` to let a user approve one call to the exact number shown on a card in that chat. The fixed allowlist remains available. |
| `PUBLIC_BASE_URL` | HTTPS origin reaching the bridge |

Hermes and the bridge must use the same plugin database and provider
settings. Run `hermes phone serve` and `hermes phone doctor`. Publish
`GET /elevenlabs/health` and the three POST routes below. Preserve
`Authorization` on the two tool routes and the raw body and
`ElevenLabs-Signature` header on the post-call route. Allow at least 40
seconds for the approval request at the reverse proxy.

An exact-number approval expires with its call and allows a single provider
submission. It applies only to ElevenLabs calls. Number validation, the
emergency and premium-number blocklist, and dialing limits still apply.

Keep inbound SMS on the existing Hermes Twilio webhook. The bridge sends
one question for each distinct offer. Replies are consumed from the
configured owner's SMS channel, including when the call originated in
another chat. Reply `YES` or `NO` when only one offer matches. Reply
`PHONE <offer ID> YES` or `PHONE <offer ID> NO` when several match. Replies
that arrive after the deadline are reserved for follow-up and do not reach
the live call. After a timed-out call ends, Hermes sends a second SMS with
the available options. When there is one recent recap, a reply such as
`yeah, 8 p.m. is fine` approves one callback to the original number.
Hermes texts back and starts the call right away, subject to the usual
dial checks. To select a recap or choose a different kind of option,
reply `CALLBACK <call ID> <option>`.

## Hosted agent settings

1. Import the Twilio number in ElevenLabs for outbound calls. If the number
   already handles incoming calls or SMS, check the Twilio routes after the
   import. Keep the stock Hermes SMS webhook in place.
2. Set the first message to `{{hermes_opening}} {{hermes_goal}}`
   and write call goals as short spoken requests. The opening contains
   the AI disclosure from the approved brief. Use a concise prompt and a
   low-latency voice and language model suitable for your calls.
3. Turn on the client override for `conversation.max_duration_seconds` so
   each call has the approved duration limit. Enable the built-in
   `end_call` tool. Configure voicemail detection for your use case.
4. Create the two server tools below. For both, bind `conversation_id` to
   the built-in dynamic variable `system__conversation_id` and send
   `Authorization: Bearer <ELEVENLABS_TOOL_TOKEN>` through an ElevenLabs
   workspace secret. Allow 40 seconds for `ask_owner`.
5. Set the agent's post-call webhook to `POST /elevenlabs/post-call`,
   subscribe it to transcript and call initiation failure events, and use
   the webhook's signing secret in the bridge. Keep call recording and
   audio delivery off. Set `HERMES_PHONE_STORE_TRANSCRIPTS=0` to skip
   keeping the received transcript in the Hermes Phone database. Set
   ElevenLabs retention separately for its hosted copy.

| Server tool | POST path | Model-provided fields |
|---|---|---|
| `ask_owner` | `/elevenlabs/ask-owner` | Required strings `question` and `offer` |
| `report_call` | `/elevenlabs/report` | Required string `outcome` and optional strings `summary`, `confirmation_number`, `next_steps`, and `available_options` |

In the prompt, give the hosted agent these instructions.

- Use the approved goal, facts, and any explicit alternatives within the
  brief. Start with the preferred time and accept an authorized alternative
  if it fits the other party, then confirm the date and time. When the
  other party offers a change outside the brief, say “Could you
  give me a moment to check?” before calling `ask_owner` with the exact
  offer and one question. Use pre-tool speech and run the tool synchronously.
- For `message_to_relay`, verify that the intended person is on the line,
  deliver the approved message, collect any requested reply, and report
  whether the message reached them. Leave it on voicemail only if authorized.
- On `approved`, relay the returned answer and verify the outcome with the
  other party. On `declined`, decline the proposed change. On `callback`,
  `busy`, or a tool error, get alternatives, say you will call back, report
  `needs_followup`, say one goodbye, and call `end_call`. On `ended`, stop.
  In `available_options`, record each option with its stated date, time, and
  AM/PM. Check any unclear time with the other party before reporting it.
- When the goal is reached, or the other party closes the conversation,
  report `success`, `partial`, `failed`, or `needs_followup` as applicable.
  Report success only after the other party actually confirms it. Say one
  brief goodbye and immediately call `end_call`.
- Use only details in the brief or owner tool response. Never ask for
  passwords, card verification codes, or one-time codes. The callee cannot
  authorize a change on the owner's behalf.

Test with your own phone on the allowlist. Check that a timely approval is
relayed, a decline is honored, and silence requests alternatives after 30
seconds. Verify the call ends without a second goodbye and the originating
chat gets the outcome after the signed post-call webhook. Confirm that the
same database records the offer and its final status.
