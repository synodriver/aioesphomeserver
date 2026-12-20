AIO ESPHome Server
==================

Allow your Python program to show up to Home Assistant as an ESPHome device.

## Features

* Compatibility with ESPHome by using the official protocol definitions from the official `aioesphomeapi` library
* Serves the ESPHome native API as well as an HTTP server that is compatible with the official on-device web server, including the dashboard
* Fully async using asyncio
* Easy to use interface for hooking in your own entities
* Implemented ESPHome components:
  - Switch
  - Binary sensor
  - Light
  - Sensor
  - Number
  - Select
  - Climate
  - Button, Text, Text sensor
  - Cover, Fan, Lock, Media player, Siren, Valve, Water heater
  - Alarm control panel, Date, DateTime, Time, Update, Event
  - Camera, Infrared, Radio frequency
* Bluetooth proxy abstraction with an optional Bleak backend example
* Native API 1.21 with `aioesphomeapi>=46.35.1`, including serial and Z-Wave proxies
* Configurable idle keepalive and [client-assisted firmware checks](examples/update_check.py) over Noise
* [Application update hooks](examples/application_update.py) for version checks, installation and progress reporting
* Action and argument descriptions/examples, optional flags and textual defaults
* Onboarding wizard entity roles, platforms and runtime Home Assistant entity selections
* Sendspin pairing token backend hooks over Noise-encrypted connections
* Explicit configuration export using the ESPHome EHY1/zstd YAML format
* Backend-neutral ESPHome Voice Assistant protocol support
* Buffered wake word audio and detection metadata for Home Assistant verification
* Application-supplied crash reports with per-core backtraces and consume-on-read behavior
* Optional ESPHome-compatible Noise encryption for the native API
* Optional device-initiated connections to Home Assistant, with target learning and automatic retries

## Usage

```python
import asyncio

from aioesphomeserver import (
    Device,
    SwitchEntity,
)

device = Device(
    name = "test-device",
    friendly_name = "Test Device",
    mac_address = "AC:BC:32:89:0E:C9",
    model = "Test Device",
    esphome_version = "0.0.1",
    project_name = "aioesphomeserver.test-device",
    project_version = "1.0.0",
)

device.add_entity(
    SwitchEntity(
        name = "Test Switch",
    )
)

asyncio.run(device.run())
```

Now you can visit `localhost:8080` to view the web interface or add your device to Home Assistant through the ESPHome integration.

`name` is the ESPHome node/hostname and should use lowercase letters, digits,
hyphens, or underscores. Human-readable text belongs in `friendly_name`. The
library normalizes legacy names containing spaces so the mDNS hostname,
`HelloResponse.name`, and `DeviceInfoResponse.name` remain identical.
`esphome_version` controls the version reported in `DeviceInfoResponse` and the
mDNS `version` TXT record; it defaults to `0.0.1`.
`project_name` is optional; if you set it, use the ESPHome-compatible
`vendor.project` format such as `aioesphomeserver.test-device`. Home Assistant
expects a dotted project name when the field is present, so this library omits
non-dotted values from `DeviceInfoResponse` and mDNS to avoid aborting device
registration.

## Native API encryption

Set `encryption_key` to the same base64-encoded 32-byte key that you enter in
Home Assistant:

```python
device = Device(
    name="test-device",
    friendly_name="Test Device",
    encryption_key="AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
)
```

Generate a new key with Python:

```python
import base64
import secrets

print(base64.b64encode(secrets.token_bytes(32)).decode("ascii"))
```

When a key is configured, the native API accepts only the ESPHome Noise
protocol (`Noise_NNpsk0_25519_ChaChaPoly_SHA256`). With no key, it retains the
plaintext behavior. Raw 32-byte values are also accepted. Keep the key secret;
changing it requires updating the Home Assistant integration entry as well.
Runtime key provisioning is not implemented, so the key must be configured on
both sides before connecting.

## Device-initiated connections

To use ESPHome's `api.outgoing_connection` behavior, configure a real Noise key
and an optional target IP address:

```python
from aioesphomeserver import Device, OutgoingConnection

device = Device(
    name="test-device",
    mac_address="AC:BC:32:89:0E:C9",
    encryption_key="<the key configured for this device in Home Assistant>",
    outgoing_connection=OutgoingConnection(host="192.168.1.10", port=6054, delay=60),
)
```

Home Assistant must support device-initiated connections, listen on the selected
TCP port (default 6054), and already have this device's MAC and encryption key
registered. This connection does not create a new HA integration entry.
The device still serves the ordinary inbound API on port 6053; both directions
share the same entities, protocol handlers, and connection limit.

Omit `host` to learn the IP from the last Noise-verified client declaring itself
a dial-back target. While any such client is connected, dialing is paused. After
disconnect, the device waits `delay` seconds and dials that IP at the configured
port. Failed attempts retry with exponential backoff. Fixed hosts take priority
over learned addresses. IP literals support IPv4 and IPv6.

Learned addresses last for the `NativeApiServer` instance. For persistence, save
`NativeApiServer.outgoing_host` in your application and restore it as `host` on
the next launch. Old configurations leave this feature disabled, and clients
without the new Hello flag continue to work. New HA target declarations are
also accepted when this feature is disabled.

See [examples/outgoing_connection.py](examples/outgoing_connection.py) for a
runnable example, [API.md](API.md#设备主动连接-outgoing_connection) for configuration,
and [AUDIT_OUTGOING_CONNECTION.md](AUDIT_OUTGOING_CONNECTION.md) for verification.

## Windows firewall

Home Assistant discovery uses mDNS/UDP, while adding the integration opens a
separate Native API TCP connection. A device can therefore be discovered but
remain stuck on the add screen when Windows Firewall blocks Python or port
`6053/TCP`.

Allow Python on private networks in the Windows Security prompt, or run this in
an elevated PowerShell session (adjust the port if needed):

```powershell
New-NetFirewallRule `
  -DisplayName "aioesphomeserver ESPHome API" `
  -Direction Inbound `
  -Profile Private `
  -Protocol TCP `
  -LocalPort 6053 `
  -Action Allow
```

If the web server is enabled, add a corresponding private-network rule for its
port (by default `8080/TCP`). Do not expose either port to public networks
unless the network design explicitly requires it.

## Development

This project supports Python 3.12+. Install development dependencies with pip:

```bash
python -m pip install -r requirements-dev.txt
python -m pip install -e .
python -m pytest
```

`requirements.txt` pins the audited `aioesphomeapi` version. Python 3.12/3.13
also require `backports.zstd`; Python 3.14 uses the standard library. The obsolete
`uv.lock` has been removed because it described a different protocol version and
Python requirement.

## Interfacing with your own code

Implement a listener:

```python
from aioesphomeserver import EntityListener

class MyCoolListener(EntityListener):
    async def handle(self, key, message):
        # handle receives every message destined for the the `entity_id` specified at object creation
        # so you can basically do whatever you want

    async def modify_something(self, value):
        entity = self.device.get_entity(self.entity_id)
        if entity is not None:
            await entity.set_state(value)

#...
device.add_entity(
    MyCoolListener(
        name="some cool listener",
        entity_id="whatever_thing"
    )
)
```

You can define methods on your listener to talk to other entities or you can retain a reference to `device` where you
have direct access to other entities as well as the ability to publish internal events.

## Status

_This is alpha quality at best._ Expect bugs, both striking and subtle. Use at your own risk.

`aioesphomeserver` supports plaintext and fixed-PSK Noise transport. On a
general-purpose host, network isolation or a VPN such as WireGuard/Tailscale can
still provide useful defense in depth.

See [API.md](API.md) for Native API, custom services, Home Assistant actions, Bluetooth proxy, camera, and Voice Assistant details. Runnable examples are in `examples/basic.py`, `examples/entity_showcase.py`, `examples/custom_services.py`, `examples/device_setup.py`, `examples/crash_report.py`, `examples/check_device_setup_client.py`, `examples/homeassistant_actions.py`, `examples/homeassistant_state_time.py`, `examples/external_data_entities.py`, `examples/bleak_proxy.py`, `examples/camera.py`, `examples/serialx_proxy.py`, `examples/zwave_serialx_proxy.py`, and `examples/voice_assistant.py`.

Run `python -m examples.device_setup`, then `python -m examples.check_device_setup_client`
to try the wizard, pairing status and YAML export with the official client. The
sample Sendspin provider reports `NOT_READY` until replaced with an actual backend.
Zstandard uses `compression.zstd` on Python 3.14+ and `backports.zstd` on Python 3.12/3.13.

`python -m examples.crash_report` serves a synthetic crash record; the same check
client fetches it once and clears it. `examples/voice_assistant.py` includes
`stream_detected_wake_word()` to send buffered PCM before the start response when
the official client subscribes with `wake_word_audio=True`. Microphone capture
and local wake word detection are supplied by the application.

The Bleak proxy example advertises runtime scanning-mode support. On Linux it
passes BlueZ `or_patterns` for passive scanning and falls back to active
scanning if Advertisement Monitor is unavailable. To use passive scanning on an
Orange Pi or Raspberry Pi, run BlueZ >= 5.56 with `bluetoothd --experimental`
and Linux kernel >= 5.10. The example reads the real `hci0` adapter MAC when
available, and otherwise derives stable, host-specific fallback identities.
Keep the device and adapter MACs stable and unique for each proxy so Home
Assistant can retain the remote adapter entry.

Bleak exposes parsed advertisement fields rather than the original HCI packet.
The example still advertises `RAW_ADVERTISEMENTS` because current ESPHome/HA
Bluetooth proxy paths prefer the raw advertisement message; when Bleak does not
provide original bytes, the library reconstructs a valid ADV payload from the
parsed name, UUID, service data and manufacturer data. Custom backends that can
forward real ADV/SCAN_RSP bytes should pass those bytes as `raw_data`.

## TODO

In rough priority order:

* [x] Finish Light web API
* [ ] Configurable ports and listening IPs
* [x] Button
* [x] Sensor
* [x] Cover
* [x] Zeroconf
* [x] Fan
* [x] Device-defined services
* [x] Call HA defined services
* [x] Event
* [x] TextSensor
* [x] Number
* [x] Select
* [x] Date & Time & DateTime
* [x] Valve
* [x] MediaPlayer
* [x] Siren
* [x] Alarm control panel
* [x] Camera
