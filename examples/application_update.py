"""Run with python -m examples.application_update.

Simulate an application update in memory using the official client on loopback.
No firmware, package installation or external network access is involved.
"""

from __future__ import annotations

import asyncio

from aioesphomeapi import APIClient
from aioesphomeapi.model import EntityState, UpdateCommand, UpdateState

from aioesphomeserver import Device, NativeApiServer, UpdateEntity
from examples.device_setup import NOISE_KEY


class ApplicationUpdate(UpdateEntity):
    """Replace the local release and simulated work with your application's backend."""

    available_version = "1.1.0"

    async def on_check(self) -> None:
        await self.publish_update(
            latest_version=self.available_version,
            title="Python application",
            release_summary="Adds a daily usage report.",
        )

    async def on_install(self) -> None:
        # Select and verify the release using the application's trusted source.
        target = self.available_version
        if self.current_version == target:
            await self.on_check()
            return
        await self.publish_progress()  # Preparing, percentage unknown.
        for percent in (0, 25, 50, 75, 100):
            await asyncio.sleep(0.1)
            await self.publish_progress(percent)
        # Only report the new version after the backend confirms success.
        await self.publish_update(current_version=target, latest_version=target)


async def main() -> None:
    device = Device("application-demo", encryption_key=NOISE_KEY)
    update = ApplicationUpdate("Application", missing_state=True)
    update.current_version = "1.0.0"
    device.add_entity(update)
    api = NativeApiServer(name="_api", host="127.0.0.1", port=0)
    device.add_entity(api)
    server = asyncio.create_task(api.run())
    client = None
    try:
        await asyncio.wait_for(api.wait_started(), 5)
        assert api.bound_port is not None and update.key is not None
        client = APIClient("127.0.0.1", api.bound_port, noise_psk=NOISE_KEY)
        await client.connect()
        states: asyncio.Queue[EntityState] = asyncio.Queue()
        client.subscribe_states(states.put_nowait)
        client.update_command(update.key, UpdateCommand.CHECK)
        install_requested = False
        async with asyncio.timeout(5):
            while True:
                state = await states.get()
                if not isinstance(state, UpdateState) or state.missing_state:
                    continue
                if state.in_progress:
                    print(f"Installing {state.progress:.0f}%" if state.has_progress else "Preparing")
                elif state.current_version == state.latest_version:
                    print("Installed", state.current_version)
                    break
                elif install_requested:
                    raise RuntimeError("Installation finished without applying the update")
                else:
                    print(state.title, state.current_version, "->", state.latest_version)
                    print(state.release_summary)
                    install_requested = True
                    client.update_command(update.key, UpdateCommand.INSTALL)
    finally:
        if client is not None:
            await client.disconnect()
        await api.stop()
        server.cancel()
        await asyncio.gather(server, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
