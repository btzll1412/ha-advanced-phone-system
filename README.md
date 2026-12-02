# Advanced Phone System for Home Assistant

A VoIP phone system add-on for Home Assistant, built on Asterisk. Make phone
calls and broadcasts from automations, detect voicemail, schedule calls, and get
the result of every call back as a Home Assistant event.

📖 **Full documentation:** [DOCS.md](DOCS.md) (also on the add-on's
*Documentation* tab) · 📝 [Changelog](CHANGELOG.md)

## Features

- **Calls from automations**: text-to-speech or recordings, with sensor values in the message
- **Call results in Home Assistant**: `phone_system_call_ended` tells you if a call was answered, went to voicemail, or wasn't reached
- **Voicemail detection (AMD)**: leave the message after the beep, or hang up; set per call
- **Broadcasts**: call a contact group or a list, with a summary event when the last call has finished
- **Retries & queueing**: one set of timing defaults, plus a system-wide limit on concurrent calls
- **Sensors**: active calls, last call result, SIP trunk registered
- **Scheduled calls**: one-off or repeating, in your Home Assistant timezone
- **Callback playback**: recipients can call back to hear the message again
- **Internal extensions**: SIP phones and paging speakers on your network
- **Web dashboard** on port 8088, with optional login
- **SIP security**: fail2ban auto-blocking
- Works with Flowroute, Twilio, VoIP.ms, Vonage, Bandwidth or any SIP provider
- **TTS engines**: Google, Piper, or any Home Assistant TTS entity

## Requirements

- Home Assistant OS or Supervised (the add-on needs the Supervisor)
- A SIP trunk and phone number from a provider

## Installation

### 1. Add the repository

1. **Settings → Add-ons → Add-on Store**
2. **⋮** (top right) → **Repositories**
3. Add `https://github.com/btzll1412/ha-advanced-phone-system` → **Add** → **Close**

### 2. Install and configure the add-on

1. Refresh the store, open **Advanced Phone System**, click **Install**.
2. On the **Configuration** tab fill in `sip_trunk` (every option has a
   description there; see [DOCS.md](DOCS.md#configuration-options)):

   ```yaml
   sip_trunk:
     enabled: true
     provider: flowroute
     host: us-east-nj.sip.flowroute.com
     port: 5060
     username: "YOUR_TECH_PREFIX"
     password: "YOUR_SIP_PASSWORD"
     caller_number: "+12125550000"
   ```

3. **Start** the add-on and watch the **Log** tab for
   `Advanced Phone System is READY!`
4. Open the dashboard at `http://homeassistant.local:8088`.

### 3. Install the integration (services, events → sensors)

The integration lives in this repository under
`custom_components/advanced_phone_system`. Copy that folder into your Home
Assistant `config/custom_components/` folder — for example from the
**Terminal & SSH** add-on:

```bash
cd /tmp && rm -rf phone-src && git clone --depth 1 https://github.com/btzll1412/ha-advanced-phone-system phone-src && mkdir -p /config/custom_components && rm -rf /config/custom_components/advanced_phone_system && cp -r phone-src/custom_components/advanced_phone_system /config/custom_components/ && rm -rf phone-src
```

(Or copy the folder over Samba / the File editor.)

Then add to `configuration.yaml`:

```yaml
advanced_phone_system:
  host: localhost
  port: 8088
  # only if web_auth is enabled in the add-on:
  # username: admin
  # password: !secret phone_system_password
```

and restart Home Assistant. You should now have the
`advanced_phone_system.*` actions and three entities:
`sensor.phone_system_active_calls`, `sensor.phone_system_last_call` and
`binary_sensor.phone_system_sip_registered`.

> When updating the add-on, copy the integration folder again — 1.2.0 added
> `sensor.py` and `binary_sensor.py`.

### 4. Make a test call

**Developer Tools → Actions**:

```yaml
action: advanced_phone_system.make_call
data:
  phone_number: "+12125551234"   # your phone
  tts_text: "Hello! This is a test call from Home Assistant."
```

## Quick examples

**Call with a sensor value, no retries, hang up on voicemail:**

```yaml
action: advanced_phone_system.call_with_sensor
data:
  phone_number: "+12125551234"
  message: "Freezer alarm. It is {{ states('sensor.freezer_temperature') }} degrees."
  max_retries: 0
  amd: true
  leave_voicemail: false
  tag: freezer
```

**React to the result:**

```yaml
triggers:
  - trigger: event
    event_type: phone_system_call_ended
    event_data:
      tag: freezer
conditions:
  - "{{ trigger.event.data.result != 'answered' }}"
actions:
  - action: notify.mobile_app_phone
    data:
      message: "Freezer call was not answered ({{ trigger.event.data.result }})"
```

**Broadcast to a group:**

```yaml
action: advanced_phone_system.create_broadcast
data:
  name: Storm warning
  group_name: Family
  tts_text: "Severe storm warning for our area tonight."
```

More examples — escalation chains, waiting for a call's result in a script,
alerting when the phone line drops — are in
[DOCS.md](DOCS.md#automation-examples).

## Key settings

| Option | Default | What it does |
|---|---|---|
| `call_timing` | 45 s ring, 2 retries, 60 s apart, 1 s delay | Timing for every call; can be overridden per call |
| `max_concurrent_calls` | 5 | Calls in progress at once; extra calls queue |
| `tts_engine` / `tts_entity` | Google | `piper` or `home_assistant` to use a Home Assistant TTS voice |
| `tts_cache_days` | 7 | How long unused generated speech is kept |
| `recordings_path` | `/data/recordings` | Under `/data`, `/share` or `/media` |
| `timezone` | *(empty)* | Empty = Home Assistant's timezone |
| `web_auth` | off | Login for the dashboard and API |

See [DOCS.md](DOCS.md) for all options, events, the REST API and
troubleshooting.

## Support

Open an issue on
[GitHub](https://github.com/btzll1412/ha-advanced-phone-system/issues). Please
include the add-on log (set `log_level: debug` first).
