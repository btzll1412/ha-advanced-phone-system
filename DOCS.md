# Advanced Phone System — Documentation

This page is the full reference for the add-on: every configuration option, how
calls are timed and queued, the Home Assistant services, events and sensors, and
the REST API. For installation see the [README](README.md).

- [How a call works](#how-a-call-works)
- [Configuration options](#configuration-options)
- [Home Assistant integration](#home-assistant-integration)
  - [Services](#services)
  - [Events](#events)
  - [Sensors](#sensors)
  - [Automation examples](#automation-examples)
- [Voicemail detection (AMD)](#voicemail-detection-amd)
- [Timezone](#timezone)
- [Text-to-speech and the TTS cache](#text-to-speech-and-the-tts-cache)
- [REST API](#rest-api)
- [Troubleshooting](#troubleshooting)

---

## How a call works

Every outbound call (dashboard, Home Assistant service, REST API, broadcast or
scheduled call) goes through the same steps:

1. **Audio**: the message is turned into speech (or a recording is used).
2. **Queue**: if `max_concurrent_calls` calls are already in progress, the call
   waits in a queue (status `queued`) until a slot frees up.
3. **Dial**: the call is handed to Asterisk. It rings for `max_ring_time`
   seconds. If nobody answers, the line is busy or the call fails, Asterisk
   tries again after `retry_delay` seconds, up to `max_retries` more times
   (status `retrying` between attempts).
4. **Answer**: if voicemail detection (AMD) is on, the system listens to tell a
   person from a voicemail box. After `pre_message_delay` seconds the message
   plays (on voicemail it first waits for the beep, or hangs up — see
   [AMD](#voicemail-detection-amd)).
5. **Result**: when the call is over, its result is stored and Home Assistant
   receives a `phone_system_call_ended` event.

Call statuses shown on the dashboard and in the API:

| Status | Meaning |
|---|---|
| `queued` | Waiting for a free call slot |
| `initiated` | Dialling / ringing |
| `retrying` | An attempt failed; waiting `retry_delay` before the next one |
| `completed` | Answered by a person (result `answered`) |
| `voicemail` | Answered by voicemail (result `voicemail`) |
| `no_answer` / `busy` / `failed` | Not reached after all attempts |
| `hangup` | Cancelled or hung up from the dashboard/API (result `cancelled`) |

---

## Configuration options

All options are on the add-on's **Configuration** tab. Restart the add-on after
changing them.

### `sip_trunk`

Your SIP provider account.

| Option | Description |
|---|---|
| `enabled` | Turn the trunk on. Without it no external calls can be made. |
| `provider` | `flowroute`, `twilio`, `voipms`, `vonage`, `bandwidth` or `custom`. |
| `host` / `port` | Provider SIP server, e.g. `us-east-nj.sip.flowroute.com` / `5060`. |
| `username` / `password` | SIP credentials (for Flowroute: tech prefix / SIP password). |
| `from_domain` | Optional From domain; defaults to `host`. |
| `caller_number` | Fallback caller ID when no default DID is set in the dashboard. |

### `extensions`

Internal SIP phones/speakers that register to the add-on (local network only).
Each has a `number` (2–4 digits), `name`, `secret` (password), optional
`caller_id` used when the extension dials out, and optional `host` for devices
with a static IP that don't register (e.g. Algo paging speakers).

### `contact_groups`

Groups you want to manage from the configuration instead of the dashboard:

```yaml
contact_groups:
  - name: Family
    numbers:
      - "+12125551234"
      - "+12125555678"
    caller_id: "+12125550000"
```

At start-up each group is **created if missing**, **missing numbers are added**
and `caller_id` is applied. Nothing is ever removed, so groups and contacts you
edit in the dashboard are safe. Groups with an empty `numbers` list are ignored
(the default config contains an empty example "Family" group).

### `call_timing`

Defaults for every call. A value sent with a specific call (dashboard form,
service call or API request) overrides the default for that call only. The
dashboard's call and broadcast forms are pre-filled with these values.

| Option | Default | Range | Description |
|---|---|---|---|
| `max_ring_time` | `45` | 10–120 s | How long each attempt rings before giving up. |
| `max_retries` | `2` | 0–10 | Extra attempts after the first one (0 = try once). |
| `retry_delay` | `60` | 10–3600 s | Wait between attempts. |
| `pre_message_delay` | `1` | 0–10 s | Silence after answer before the message plays. |

The longest a call can stay unanswered is
`(max_ring_time + retry_delay) × (max_retries + 1)`; with the defaults that is
`(45 + 60) × 3 = 315` seconds. A safety sweep closes any call still open
2 minutes after that (for example if a call record was lost).

### `max_concurrent_calls`

Default `5` (1–20). The most outbound calls in progress at once, across single
calls and all broadcasts together. A call waiting for its next retry still counts.
Extra calls are queued and dialled in order as slots free up. Set this to the
number of simultaneous channels your SIP provider allows.

A broadcast's own `concurrent_calls` setting can lower the limit for that
broadcast but never raise it above `max_concurrent_calls`.

### `tts_engine`, `tts_entity`, `tts_cache_days`

| Option | Default | Description |
|---|---|---|
| `tts_engine` | `google_translate` | `google_translate` uses Google's free TTS (needs internet). `piper` uses Home Assistant's Piper voice. `home_assistant` uses any TTS entity in Home Assistant (set `tts_entity`). |
| `tts_entity` | *(empty)* | TTS entity for `piper`/`home_assistant`, e.g. `tts.piper` or `tts.home_assistant_cloud`. Empty with `piper` means `tts.piper`. |
| `tts_cache_days` | `7` | Delete cached TTS audio not used for this many days. `0` keeps it forever. |

See [Text-to-speech and the TTS cache](#text-to-speech-and-the-tts-cache).

### `recordings_path`

Default `/data/recordings`. Folder for uploaded recordings, IVR recordings and
cached TTS audio. It must be under:

- `/data` — private add-on storage, included in add-on backups (default)
- `/share` — the shared folder, reachable over Samba
- `/media` — Home Assistant's media folder

Any other path, or one containing `..`, falls back to `/data/recordings`. When
you change it, existing recordings are **copied** (never moved or overwritten)
into the new folder on the next start; the old folder is left in place.

### `timezone`

Default empty, which means **use Home Assistant's timezone** (Settings → System
→ General). Set an IANA name such as `America/New_York` to override it. See
[Timezone](#timezone).

### `log_level`

`debug`, `info` (default), `warning` or `error`. Controls the API service log
on the **Log** tab.

### `web_auth`

Protects the dashboard and the REST API with a username and password. When it
is enabled, the Home Assistant integration needs the same credentials (see
[integration setup](#setup)).

### `recording_extension`, `recording_password`

The internal extension (default `999`) that phones dial to record and play
messages, and its PIN.

### `security`

fail2ban protection for the SIP port: `max_failed_attempts` failed logins within
10 minutes ban an IP for `ban_time` seconds. `allowed_ips` are never banned;
`blocked_ips` are always dropped. Local networks are always allowed.

---

## Home Assistant integration

The `advanced_phone_system` custom integration provides services, sensors, and
refreshes its sensors as soon as the add-on reports a call event.

### Setup

```yaml
# configuration.yaml
advanced_phone_system:
  host: localhost      # optional, default localhost
  port: 8088           # optional, default 8088
  # Only when web_auth is enabled in the add-on:
  username: admin
  password: !secret phone_system_password
  scan_interval: 30    # optional, seconds between sensor updates
```

### Services

All call/broadcast services accept these **optional per-call settings**. Leave
one out to use the add-on default.

| Field | Description |
|---|---|
| `max_ring_time` | Seconds each attempt rings (10–120). |
| `max_retries` | Extra attempts if not answered (0–10). |
| `retry_delay` | Seconds between attempts (10–3600). |
| `pre_message_delay` | Seconds of silence after answer (0–10). |
| `amd` | `true`/`false`: voicemail detection for this call. Default: dashboard **Call Settings → Voicemail Detection**. |
| `leave_voicemail` | `true`/`false`: on voicemail, leave the message or hang up. Default: dashboard **Call Settings → Leave Message on Voicemail**. |
| `tag` | Your own label. It is copied into every event for this call so automations can tell calls apart. |

| Service | Purpose |
|---|---|
| `advanced_phone_system.make_call` | Call a number and play `tts_text` or a `recording_file`. |
| `advanced_phone_system.call_with_sensor` | Same, with a templated `message`. |
| `advanced_phone_system.call_extension` | Call an internal extension (no AMD, no callback). |
| `advanced_phone_system.create_broadcast` | Call a list of numbers and/or a contact group. Extra field `concurrent_calls`. |
| `advanced_phone_system.broadcast_with_sensor` | Same, with a templated `message`. |
| `advanced_phone_system.create_group` | Create a contact group. |

The call and broadcast services **return a response**. Use `response_variable`
to get the `call_id` (or `broadcast_id`) and match it to later events:

```yaml
- action: advanced_phone_system.make_call
  data:
    phone_number: "+12125551234"
    tts_text: "Test"
  response_variable: call
# call.call_id, call.queued, call.max_retries, ...
```

If the add-on rejects a call (e.g. invalid number) or can't be reached, the
service raises an error, so the automation shows it instead of failing silently.

### Events

The add-on fires these on the Home Assistant event bus:

| Event | When |
|---|---|
| `phone_system_call_started` | A call was handed to Asterisk (after any queue wait). |
| `phone_system_call_retrying` | An attempt failed and another one is scheduled. |
| `phone_system_call_ended` | The call is finished, with its final result. |
| `phone_system_broadcast_started` | A broadcast was created. |
| `phone_system_broadcast_completed` | The **last** call of a broadcast finished. |

`phone_system_call_*` event data:

| Field | Description |
|---|---|
| `call_id` | Unique id of the call (also returned by the service). |
| `tag` | The `tag` you passed, or `schedule:<id>` for scheduled calls. |
| `phone_number`, `direction`, `caller_id` | Who was called (`direction`: `outbound` or `internal`) and from which caller ID. |
| `result` | `call_ended` only: `answered`, `voicemail`, `no_answer`, `busy`, `failed` or `cancelled`. |
| `amd_status` | `HUMAN`, `MACHINE`, `NOTSURE` or `HANGUP` when AMD ran, else empty. |
| `message_left` | `call_ended` with result `voicemail`: whether the message was left. |
| `attempts`, `max_retries` | Attempts made so far / allowed retries. |
| `duration`, `talk_time` | Seconds (`call_ended`). |
| `broadcast_id`, `group_name` | Set when the call is part of a broadcast. |
| `started_at`, `ended_at` | Local time (see [Timezone](#timezone)). |
| `last_result`, `next_attempt_in` | `call_retrying` only. |
| `error` | Why a call failed or was cancelled, when known. |

`phone_system_broadcast_completed` data: `broadcast_id`, `name`, `total`,
`answered`, `voicemail`, `no_answer`, `busy`, `failed`, `cancelled`.

> The integration also fires its own `advanced_phone_system_call_initiated` and
> `advanced_phone_system_broadcast_started` events when a service call is
> accepted (kept for older automations).

### Sensors

| Entity | State | Attributes |
|---|---|---|
| `sensor.phone_system_active_calls` | Calls in progress | `queued`, `max_concurrent` |
| `sensor.phone_system_last_call` | Result of the last finished call | `call_id`, `tag`, `phone_number`, `amd_status`, `attempts`, `duration`, `ended_at`, … |
| `binary_sensor.phone_system_sip_registered` | `on` while the SIP trunk is registered | `trunk_enabled`, `reachable`, `peer_status` |

They update every `scan_interval` seconds and right after every add-on event.
If the add-on can't be reached they become `unavailable`.

### Automation examples

**Call me; if I don't pick up, call my partner**

```yaml
automation:
  - alias: Water leak - call me
    triggers:
      - trigger: state
        entity_id: binary_sensor.water_leak
        to: "on"
    actions:
      - action: advanced_phone_system.make_call
        data:
          phone_number: "+12125551234"
          tts_text: "Water leak detected in the basement!"
          amd: true
          leave_voicemail: false   # don't talk to my voicemail
          max_retries: 0
          tag: water_leak

  - alias: Water leak - escalate
    triggers:
      - trigger: event
        event_type: phone_system_call_ended
        event_data:
          tag: water_leak
    conditions:
      - condition: template
        value_template: "{{ trigger.event.data.result != 'answered' }}"
    actions:
      - action: advanced_phone_system.make_call
        data:
          phone_number: "+12125555678"
          tts_text: "Water leak detected in the basement. I could not reach the owner."
          tag: water_leak_escalation
```

**Wait for the result inside one script**

```yaml
- action: advanced_phone_system.make_call
  data:
    phone_number: "+12125551234"
    tts_text: "Garage door is open"
  response_variable: call
- wait_for_trigger:
    - trigger: event
      event_type: phone_system_call_ended
      event_data:
        call_id: "{{ call.call_id }}"
  timeout: "00:10:00"
- if: "{{ wait.trigger and wait.trigger.event.data.result == 'answered' }}"
  then:
    - action: notify.mobile_app_phone
      data:
        message: "Garage alert was answered"
```

**Alert when the phone line goes down**

```yaml
- alias: SIP trunk down
  triggers:
    - trigger: state
      entity_id: binary_sensor.phone_system_sip_registered
      to: "off"
      for: "00:05:00"
  actions:
    - action: notify.mobile_app_phone
      data:
        message: "Phone system lost its SIP registration"
```

**Report broadcast results**

```yaml
- alias: Broadcast summary
  triggers:
    - trigger: event
      event_type: phone_system_broadcast_completed
  actions:
    - action: notify.mobile_app_phone
      data:
        message: >
          {{ trigger.event.data.name }}: {{ trigger.event.data.answered }} answered,
          {{ trigger.event.data.voicemail }} voicemail,
          {{ trigger.event.data.no_answer + trigger.event.data.busy + trigger.event.data.failed }} not reached
```

---

## Voicemail detection (AMD)

When AMD is on, the system listens to the first seconds after answer:

- **HUMAN** (or NOTSURE): the message plays after `pre_message_delay`.
- **MACHINE**: with *Leave message on voicemail* on, it waits for the greeting and
  beep to finish (1.5 s of silence, at most 30 s), then plays the message; with
  it off, it hangs up. Either way the result is `voicemail`.

The defaults come from the dashboard's **Settings → Call Settings** toggles;
the `amd` / `leave_voicemail` service fields and API fields override them per
call. Calls to internal extensions never use AMD.

---

## Timezone

All times — scheduled calls, call history, call records, callback expiry, and
the `started_at`/`ended_at` event fields — use one timezone:

1. the add-on `timezone` option, if set;
2. otherwise Home Assistant's timezone (Settings → System → General);
3. otherwise UTC.

The start-up log shows which one is used. The dashboard's schedule pickers are
pre-filled and labelled in that timezone.

> **Upgrading from 1.1.x:** some times used to be stored in UTC. On first start
> of 1.2.0 existing records are converted to local time once. If you never
> changed `timezone`, it still holds the old default `America/New_York`; clear
> it to follow Home Assistant's timezone instead.

---

## Text-to-speech and the TTS cache

Generated speech is stored as `tts_<hash>.wav` in the recordings folder, so a
repeated message is only generated once.

- **Google** (`google_translate`): free, needs internet access.
- **Piper / Home Assistant TTS** (`piper`, `home_assistant`): the add-on asks
  Home Assistant to synthesise the message with `tts_entity` and downloads the
  audio. For Piper, install the *Piper* add-on and the *Wyoming Protocol*
  integration; the entity is normally `tts.piper`. If Home Assistant TTS fails,
  the add-on falls back to Google and logs a warning.

**Cache cleanup** runs one minute after start and then every 6 hours. It deletes
`tts_*` files not used for `tts_cache_days` days (using a cached message resets
its age). It never deletes:

- audio for calls that are queued, ringing or waiting to retry;
- audio behind a callback that hasn't expired (recipients can call back and hear
  a message for 7 days);
- your own uploaded or recorded files (only `tts_*` files are touched).

---

## REST API

Base URL `http://<home-assistant>:8088`. With `web_auth` enabled send either the
dashboard session cookie or HTTP Basic auth with the `web_auth` credentials.

| Method & path | Description |
|---|---|
| `POST /api/call` | Place a call. Body: `phone_number` (required), `tts_text` or `message` or `recording_file`, `caller_id`, `max_ring_time`, `max_retries`, `retry_delay`, `pre_message_delay`, `amd`, `leave_voicemail`, `tag`. Returns `call_id`, `queued`, and the resolved settings. |
| `GET /api/calls/{call_id}` | Status/result of one call (same fields as the events, plus `is_final`). |
| `GET /api/calls/active` | Calls that are queued, dialling, connected or retrying. |
| `POST /api/calls/{call_id}/hangup` | Cancel a queued call or hang up a live one. |
| `POST /api/broadcast` | Start a broadcast. Body: `name`, `phone_numbers` and/or `group_name`, `tts_text` or `recording_file`, `caller_id`, `concurrent_calls`, plus the per-call fields above. |
| `GET /api/broadcasts` | Recent broadcasts with counters. |
| `GET /api/status` | Summary used by the sensors: SIP registration, active/queued calls, last call, timing defaults, timezone. |
| `GET /api/settings/call` | AMD / voicemail toggles, default caller ID, `call_timing`, `max_concurrent_calls`. |
| `GET /health` | Liveness check (no auth); used by the Supervisor watchdog. |

Example:

```bash
curl -X POST http://homeassistant.local:8088/api/call \
  -H "Content-Type: application/json" \
  -d '{"phone_number": "+12125551234", "tts_text": "Hello", "max_retries": 0, "tag": "test"}'
```

---

## Troubleshooting

- **Calls stay "Queued"**: `max_concurrent_calls` calls are already active.
  Check the dashboard's active calls; a stuck call is closed automatically once
  its retry budget plus 2 minutes has passed.
- **`binary_sensor.phone_system_sip_registered` is off**: check `sip_trunk`
  credentials and the Log tab; use **Reload SIP** on the dashboard.
- **Integration services fail with 401**: `web_auth` is enabled — add
  `username`/`password` to the integration config.
- **Piper not used**: look for "Home Assistant TTS … failed, falling back" in the
  log; check `tts_entity` exists under Developer Tools → States.
- **Times look shifted**: check the "Timezone set to" line at the top of the
  log and the `timezone` option.
