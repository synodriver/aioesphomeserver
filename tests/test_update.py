"""Application update hooks and Native API command handling."""

from __future__ import annotations

import asyncio

import pytest
from aioesphomeapi import APIClient
from aioesphomeapi.api_pb2 import PingRequest, PingResponse, UpdateCommandRequest
from aioesphomeapi.model import UpdateCommand

from aioesphomeserver import Device, NativeApiServer, UpdateEntity
from examples.application_update import main as run_example
from examples.device_setup import NOISE_KEY


def test_application_update_example(capsys: pytest.CaptureFixture[str]) -> None:
    asyncio.run(run_example())
    lines = capsys.readouterr().out.splitlines()
    assert lines[-9:] == [
        "Python application 1.0.0 -> 1.1.0", "Adds a daily usage report.", "Preparing",
        "Installing 0%", "Installing 25%", "Installing 50%", "Installing 75%",
        "Installing 100%", "Installed 1.1.0",
    ]


def test_legacy_command_override_and_default_install_preserve_state() -> None:
    calls: list[int] = []

    class LegacyUpdate(UpdateEntity):
        async def on_command(self, value: int) -> None:
            calls.append(value)
            await super().on_command(value)

    async def run() -> None:
        entity = LegacyUpdate("App")
        Device("legacy").add_entity(entity)
        await entity.publish_update(current_version="1", latest_version="2", title="App")
        before = await entity.build_state_response()
        for command in (UpdateCommand.CHECK, UpdateCommand.INSTALL):
            await entity.handle("client_request", UpdateCommandRequest(key=entity.key, command=command))
        assert calls == [UpdateCommand.CHECK, UpdateCommand.INSTALL]
        assert await entity.build_state_response() == before

    asyncio.run(run())


def test_publish_and_failed_install_do_not_claim_success() -> None:
    class FailingUpdate(UpdateEntity):
        async def on_install(self) -> None:
            await self.publish_progress(100)
            raise RuntimeError("verification failed")

    async def run() -> None:
        entity = FailingUpdate("App", missing_state=True)
        Device("failure").add_entity(entity)
        await entity.publish_update(current_version="1", latest_version="2", release_summary="news")
        assert not entity.missing_state
        await entity.publish_progress(33.5)
        for invalid in (-1, 101, float("nan"), float("inf")):
            with pytest.raises(ValueError, match="progress"):
                await entity.publish_progress(invalid)
        assert entity.progress == 33.5 and entity.has_progress and entity.in_progress
        await entity.publish_update(release_summary="")
        assert not entity.release_summary
        with pytest.raises(RuntimeError, match="verification failed"):
            await entity.on_command(UpdateCommand.INSTALL)
        state = await entity.build_state_response()
        assert not state.in_progress and not state.has_progress and state.progress == 0
        assert (state.current_version, state.latest_version) == ("1", "2")

    asyncio.run(run())


def test_install_allows_ping_survives_disconnect_and_is_cancelled_by_server_stop() -> None:
    async def run() -> None:
        started, cancelled = asyncio.Event(), asyncio.Event()
        commands: list[int] = []

        class SlowUpdate(UpdateEntity):
            async def on_command(self, value: int) -> None:
                commands.append(value)
                await super().on_command(value)

            async def on_install(self) -> None:
                await self.publish_progress()
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

        device = Device("slow", encryption_key=NOISE_KEY)
        update = SlowUpdate("App", device_id=7)
        update.current_version = "1"
        device.add_entity(update)
        api = NativeApiServer(name="_api", host="127.0.0.1", port=0)
        device.add_entity(api)
        task = asyncio.create_task(api.run())
        clients: list[APIClient] = []
        try:
            await asyncio.wait_for(api.wait_started(), 3)
            assert api.bound_port is not None and update.key is not None
            for _ in range(2):
                client = APIClient("127.0.0.1", api.bound_port, noise_psk=NOISE_KEY)
                await client.connect()
                clients.append(client)
            first, second = clients
            first.update_command(update.key, UpdateCommand.INSTALL, device_id=7)
            await asyncio.wait_for(started.wait(), 3)
            await first._get_connection().send_message_await_response(PingRequest(), PingResponse, 2)
            await first.disconnect()
            second.update_command(update.key, UpdateCommand.INSTALL, device_id=7)
            second.update_command(update.key, UpdateCommand.CHECK, device_id=7)
            await second._get_connection().send_message_await_response(PingRequest(), PingResponse, 2)
            assert commands == [UpdateCommand.INSTALL]
            assert update.in_progress and not update.has_progress and not cancelled.is_set()
        finally:
            for client in clients:
                await client.disconnect()
            await api.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert cancelled.is_set() and not update.in_progress
        assert update.current_version == "1" and not api._update_commands

    asyncio.run(run())
