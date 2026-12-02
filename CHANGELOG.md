# Changelog

## 1.2.0

### New
- **Call events for automations**: `phone_system_call_started`,
  `phone_system_call_retrying` and `phone_system_call_ended` (with `result`:
  answered / voicemail / no_answer / busy / failed / cancelled, the AMD verdict,
  attempts, duration and your own `tag`).
- **Per-call voicemail settings**: `amd` and `leave_voicemail` on the call and
  broadcast services and the REST API override the dashboard toggles per call.
- **Per-call timing and tags** on all call/broadcast services: `max_ring_time`,
  `max_retries`, `retry_delay`, `pre_message_delay`, `tag`.
- **Services return a response** (`call_id` / `broadcast_id`) for use with
  `response_variable`, and raise an error when a call is rejected.
- **Sensors**: `sensor.phone_system_active_calls`,
  `sensor.phone_system_last_call`, `binary_sensor.phone_system_sip_registered`.
- **TTS cache cleanup** with the new `tts_cache_days` option (default 7 days).
- **Home Assistant TTS / Piper**: `tts_engine: piper` now works, plus
  `home_assistant` for any TTS entity (`tts_entity` option).
- New REST endpoints `GET /api/status` and `GET /api/calls/{call_id}`.
- The integration supports `username`/`password` (HTTP Basic auth) when
  `web_auth` is enabled, and a `scan_interval` for the sensors.
- Supervisor watchdog restarts the add-on if the API stops answering.
- Add-on Configuration tab shows a description for every option, and the add-on
  has a Documentation tab (DOCS.md).

### Changed
- **One `call_timing` setting for every call.** Ring time, retries, retry delay
  and pre-message delay used to differ by entry point (e.g. 60 s vs 300 s between
  retries, 2 vs 3 retries). Dashboard, API, services, broadcasts and scheduled
  calls now share the `call_timing` defaults; the dashboard forms are pre-filled
  from them.
- **`max_concurrent_calls` is enforced** across all calls and broadcasts; extra
  calls are queued. A broadcast's `concurrent_calls` now limits calls actually
  in progress (before, it only limited how fast calls were queued).
- **`phone_system_broadcast_completed`** fires when the last call has finished
  (before: when the last call had been *started*) and now includes a breakdown.
- **Timezone**: empty `timezone` now means Home Assistant's timezone. All
  timestamps are stored in that one timezone; existing UTC timestamps are
  converted once on upgrade. The schedule pickers pre-fill local time (before:
  UTC).
- `recordings_path`, `log_level` and `contact_groups` options now take effect
  (they were ignored before). `/share` and `/media` are mapped for
  `recordings_path`.
- Calls are matched to their call records by call ID (CDR account code) instead
  of by phone number and time, so results are correct with many simultaneous
  calls; per-account CDR files are no longer written.
- The stale-call sweep uses each call's own retry budget instead of a fixed
  2 minutes, so calls waiting to retry are no longer ended early.

### Fixed
- Scheduled calls failed with web login enabled (they called the API over HTTP
  without credentials).
- Hanging up a call from the dashboard could hang up a *different* call when
  several were active.
- The SIP password was printed in the add-on log.
- Home Assistant event posting no longer blocks the API.

### Upgrade notes
- If you never changed `timezone`, it is still `America/New_York` from the old
  default. Clear it to follow Home Assistant's timezone.
- Copy the updated `custom_components/advanced_phone_system` folder (it has new
  `sensor.py` and `binary_sensor.py` files) and restart Home Assistant.
- Automations that relied on `phone_system_broadcast_completed` firing as soon
  as dialling finished will now see it later, when all calls are done.

## 1.1.1
- Voicemail detection works behind NAT (silent audio while listening, RTP
  keepalive), waits for the beep before leaving the message, and no longer
  mistakes a longer "hello" for voicemail.
- New **Leave message on voicemail** call setting.
