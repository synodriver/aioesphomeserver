"""Connect this device to Home Assistant's outgoing-connection listener.

PowerShell:
    $env:ESPHOME_API_KEY = '<the key already configured in Home Assistant>'
    $env:ESPHOME_OUTGOING_HOST = '192.168.1.10'
    python -m examples.outgoing_connection

Home Assistant must support this feature and already know the device's MAC and
key. It listens on TCP 6054 by default. Without ESPHOME_OUTGOING_HOST, an inbound
key-verified HA connection must first declare itself a dial-back target. That
address is remembered for this server instance; supply a fixed host to survive
process restarts. The ordinary inbound API remains available on TCP 6053.
"""

from __future__ import annotations

import asyncio
import os

from aioesphomeserver import Device, OutgoingConnection, SwitchEntity


def build_device(
    encryption_key: str | bytes, host: str | None = None, *,
    port: int = 6054, delay: float = 60.0,
) -> Device:
    device = Device(
        name="python-outgoing-device", friendly_name="Python Outgoing Device",
        mac_address="02:00:00:00:10:54", model="Python host",
        project_name="aioesphomeserver.outgoing", project_version="1.0.0",
        encryption_key=encryption_key,
        outgoing_connection=OutgoingConnection(host=host, port=port, delay=delay),
    )
    device.add_entity(SwitchEntity(name="Relay"))
    return device


async def main() -> None:
    encryption_key = os.environ.get("ESPHOME_API_KEY")
    if not encryption_key:
        raise SystemExit("Set ESPHOME_API_KEY to the device's existing Home Assistant key")
    device = build_device(
        encryption_key, os.environ.get("ESPHOME_OUTGOING_HOST") or None,
        port=int(os.environ.get("ESPHOME_OUTGOING_PORT", "6054")),
        delay=float(os.environ.get("ESPHOME_OUTGOING_DELAY", "60")),
    )
    await device.run(api_port=6053, web_port=None)


if __name__ == "__main__":
    asyncio.run(main())
