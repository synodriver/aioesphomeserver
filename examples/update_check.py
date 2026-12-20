"""Run a complete local update check with python -m examples.update_check.

Only the official API client reads the demo manifest. No firmware is downloaded.
"""

from __future__ import annotations

import asyncio

from aioesphomeapi import APIClient
from aioesphomeapi.model import EntityState, UpdateCommand, UpdateState
from aiohttp import web
from aiohttp.test_utils import TestServer

from aioesphomeserver import Device, NativeApiServer, UpdateEntity
from examples.device_setup import NOISE_KEY


async def manifest(request: web.Request) -> web.Response:
    return web.json_response({
        "name": "Demo firmware",
        "version": "2.0.0",
        "builds": [{
            "chipFamily": "ESP32",
            "ota": {
                "path": "firmware.bin",
                "md5": "0" * 32,  # Placeholder for this metadata-only example.
                "release_url": "https://example.org/releases/2",
                "summary": "Adds a temperature sensor.",
            },
        }],
    })


async def main() -> None:
    app = web.Application()
    app.router.add_get("/stable/manifest.json", manifest)
    async with TestServer(app, host="127.0.0.1") as http:
        device = Device("update-demo", encryption_key=NOISE_KEY, keepalive_interval=120)
        update = UpdateEntity(
            "Firmware", manifest_url=str(http.make_url("/stable/manifest.json")),
            chip_family="ESP32", want_summary=True, missing_state=True,
        )
        update.current_version = "1.0.0"
        device.add_entity(update)
        api = NativeApiServer(name="_api", host="127.0.0.1", port=0)
        device.add_entity(api)
        task = asyncio.create_task(api.run())
        client = None
        try:
            await asyncio.wait_for(api.wait_started(), 5)
            assert api.bound_port is not None and update.key is not None
            client = APIClient("127.0.0.1", api.bound_port, noise_psk=NOISE_KEY)
            await client.connect()
            received = asyncio.Event()

            def show(state: EntityState) -> None:
                if isinstance(state, UpdateState) and not state.missing_state:
                    print(state.title, state.current_version, "->", state.latest_version)
                    print(state.release_summary, state.release_url)
                    received.set()

            client.subscribe_states(show)
            client.update_command(update.key, UpdateCommand.CHECK)
            # The device can also initiate a check with update.request_update_check().
            await asyncio.wait_for(received.wait(), 5)
            print("Firmware URL (display only):", update.firmware_url)
        finally:
            if client is not None:
                await client.disconnect()
            await api.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    # Optional aiodns versions on Windows require a selector for the client.
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
