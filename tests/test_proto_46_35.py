"""Native API 1.21, using the official client and a loopback manifest."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from aioesphomeapi import APIClient
from aioesphomeapi.api_pb2 import (
    HelloRequest, HelloResponse, PingRequest, PingResponse, UpdateCheckRequest,
    UpdateCheckResultRequest, UpdateCommandRequest,
)
from aioesphomeapi.model import ClientFeature, EntityState, UpdateCommand, UpdateState
from aiohttp import web
from aiohttp.test_utils import TestServer
from google.protobuf.message import Message

from aioesphomeserver import (
    Device, NativeApiServer, OnboardingWizard, SwitchEntity, UpdateEntity, WizardPage,
)
from aioesphomeserver.native_api_server import (
    MAX_PENDING_MESSAGES, NativeApiConnection, PROTO_TO_MESSAGE_TYPE,
)
from examples.device_setup import NOISE_KEY
from examples.update_check import manifest


@asynccontextmanager
async def serving(device: Device) -> AsyncIterator[tuple[NativeApiServer, int]]:
    api = NativeApiServer(name="_api", host="127.0.0.1", port=0)
    device.add_entity(api)
    task = asyncio.create_task(api.run())
    try:
        await asyncio.wait_for(api.wait_started(), 3)
        assert api.bound_port is not None
        yield api, api.bound_port
    finally:
        await api.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_update_commands_target_only_one_subdevice_with_shared_key() -> None:
    async def run() -> None:
        calls: list[tuple[int, int]] = []

        class Update(UpdateEntity):
            async def handle(self, key: str, message: object) -> None:
                if isinstance(message, UpdateCommandRequest):
                    dispatched.append(self.device_id)
                await super().handle(key, message)

            async def on_command(self, value: int) -> None:
                calls.append((self.device_id, value))

        dispatched: list[int] = []
        device = Device("shared-key", encryption_key=NOISE_KEY)
        other_platform = SwitchEntity("Relay", device_id=7)
        device.add_entity(other_platform)
        other_platform.set_key(12345)
        first = Update("First", device_id=7)
        second = Update("Second", device_id=8)
        for item in (first, second):
            device.add_entity(item)
            item.set_key(12345)
        async with serving(device) as (api, port):
            client = APIClient("127.0.0.1", port, noise_psk=NOISE_KEY)
            await client.connect()
            try:
                for command in (UpdateCommand.INSTALL, UpdateCommand.CHECK):
                    for target in (7, 8, 0, 9):
                        before = len(calls)
                        client.update_command(12345, command, device_id=target)
                        await client.device_info()
                        async with asyncio.timeout(2):
                            while api._update_commands:
                                await asyncio.sleep(0)
                        assert calls[before:] == ([(target, command)] if target in (7, 8) else [])
            finally:
                await client.disconnect()
        assert calls == [(7, UpdateCommand.INSTALL), (8, UpdateCommand.INSTALL),
                         (7, UpdateCommand.CHECK), (8, UpdateCommand.CHECK)]
        assert dispatched == [7, 8, 7, 8]
        await second.handle("client_request", UpdateCommandRequest(
            key=12345, device_id=7, command=UpdateCommand.INSTALL,
        ))
        assert len(calls) == 4

    asyncio.run(run())


@pytest.mark.parametrize("psk", [None, NOISE_KEY], ids=["plaintext", "noise"])
def test_keepalive_continues_during_ordered_entity_commands(psk: str | None) -> None:
    async def run() -> None:
        started, release, ping = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls: list[bool] = []

        class SlowSwitch(SwitchEntity):
            async def on_command(self, value: bool) -> None:
                calls.append(value)
                started.set()
                await release.wait()

        device = Device("slow-callback", encryption_key=psk)
        switch = SlowSwitch("Relay")
        device.add_entity(switch)
        assert switch.key is not None
        async with serving(device) as (api, port):
            client = APIClient("127.0.0.1", port, noise_psk=psk)
            await client.connect()
            try:
                conn = next(iter(api._clients))
                wire = client._get_connection()
                wire.add_message_callback(lambda _: ping.set(), (PingRequest,))
                client.switch_command(switch.key, True)
                await asyncio.wait_for(started.wait(), 2)
                assert conn._keepalive_timer is not None
                conn._keepalive_timer.cancel()
                conn._last_rx = asyncio.get_running_loop().time() - 1
                conn._check_idle(0.15)
                await asyncio.wait_for(ping.wait(), 2)
                await asyncio.sleep(0.35)  # Beyond the 225 ms pong deadline.
                assert not conn.writer.is_closing()
                client.switch_command(switch.key, False)
                await wire.send_message_await_response(PingRequest(), PingResponse, 2)
                assert calls == [True]
                release.set()
                await client.device_info()
                assert calls == [True, False]
            finally:
                release.set()
                await client.disconnect(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("overflow", [False, True])
def test_pending_commands_are_bounded_and_cancelled_on_disconnect(overflow: bool) -> None:
    async def run() -> None:
        started, cancelled = asyncio.Event(), asyncio.Event()
        calls: list[bool] = []

        class SlowSwitch(SwitchEntity):
            async def on_command(self, value: bool) -> None:
                calls.append(value)
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

        device = Device("pending")
        switch = SlowSwitch("Relay")
        device.add_entity(switch)
        assert switch.key is not None
        async with serving(device) as (api, port):
            client = APIClient("127.0.0.1", port)
            await client.connect()
            try:
                conn = next(iter(api._clients))
                client.switch_command(switch.key, True)
                await asyncio.wait_for(started.wait(), 2)
                for _ in range(MAX_PENDING_MESSAGES):
                    client.switch_command(switch.key, False)
                await client._get_connection().send_message_await_response(PingRequest(), PingResponse, 2)
                assert len(conn._pending_messages) == MAX_PENDING_MESSAGES
                if overflow:
                    client.switch_command(switch.key, False)
                else:
                    await client.disconnect()
                await asyncio.wait_for(cancelled.wait(), 2)
                async with asyncio.timeout(2):
                    while conn in api._clients:
                        await asyncio.sleep(0)
                assert calls == [True]
                assert not conn._pending_messages and conn._dispatch_task is None
            finally:
                await client.disconnect(force=True)

    asyncio.run(run())


def test_oversized_noise_check_calls_fallback_once() -> None:
    async def run() -> None:
        class Update(UpdateEntity):
            failures = 0

            async def on_update_check_failed(self) -> None:
                self.failures += 1

        device = Device("large-url", encryption_key=NOISE_KEY)
        update = Update("App", manifest_url="https://example.org/" + "界" * 22000,
                        chip_family="ESP32")
        device.add_entity(update)
        async with serving(device) as (api, port):
            client = APIClient("127.0.0.1", port, noise_psk=NOISE_KEY)
            await client.connect()
            try:
                conn = next(iter(api._clients))
                assert conn.can_check_updates
                update.request_update_check()
                await asyncio.wait_for(api._update_tasks[update], 2)
                assert update.failures == 1 and not conn._update_checks
                assert (await client.device_info()).name == device.name
            finally:
                await client.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("want_summary", [False, True])
def test_official_client_checks_manifest_and_receives_state(want_summary: bool) -> None:
    async def run() -> None:
        app = web.Application()
        app.router.add_get("/stable/manifest.json", manifest)
        async with TestServer(app, host="127.0.0.1") as http:
            device = Device("checks", encryption_key=NOISE_KEY, keepalive_interval=120)
            update = UpdateEntity(
                "Firmware", device_id=17, missing_state=True, want_summary=want_summary,
                manifest_url=str(http.make_url("/stable/manifest.json")), chip_family="ESP32",
            )
            update.current_version = "1"
            device.add_entity(update)
            assert update.key is not None
            async with serving(device) as (api, port):
                client = APIClient("127.0.0.1", port, noise_psk=NOISE_KEY)
                await client.connect()
                try:
                    conn = next(iter(api._clients))
                    assert conn.client_features & ClientFeature.UPDATE_CHECKS
                    assert conn.can_check_updates
                    states: asyncio.Queue[EntityState] = asyncio.Queue()
                    client.subscribe_states(states.put_nowait)
                    initial = await asyncio.wait_for(states.get(), 3)
                    assert isinstance(initial, UpdateState) and initial.missing_state
                    client.update_command(update.key, UpdateCommand.CHECK, device_id=17)
                    state = await asyncio.wait_for(states.get(), 5)
                    assert isinstance(state, UpdateState) and not state.missing_state
                    assert (state.device_id, state.key) == (17, update.key)
                    assert (state.current_version, state.latest_version) == ("1", "2.0.0")
                    assert state.title == "Demo firmware"
                    assert state.release_url == "https://example.org/releases/2"
                    assert update.firmware_url == str(http.make_url("/stable/firmware.bin"))
                    # The official checker can fill notes from its own cache.
                    assert state.release_summary == "Adds a temperature sensor."
                    assert update.release_summary == (state.release_summary if want_summary else "")
                    assert not conn._update_checks
                    update.chip_family = "ESP8266"  # No matching build, empty answer.
                    update.request_update_check()
                    retained = await asyncio.wait_for(states.get(), 5)
                    assert isinstance(retained, UpdateState) and retained.latest_version == "2.0.0"
                finally:
                    await client.disconnect()

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)


def test_check_rejects_spoofed_replaced_and_duplicate_answers() -> None:
    async def run() -> None:
        device = Device("checks", encryption_key=NOISE_KEY)
        update = UpdateEntity(
            "Firmware", device_id=7, manifest_url="https://example.org/stable/list.json",
            chip_family="ESP32", want_summary=False,
        )
        device.add_entity(update)
        async with serving(device) as (api, port):
            client = APIClient("127.0.0.1", port, noise_psk=NOISE_KEY)
            other = APIClient("127.0.0.1", port, noise_psk=NOISE_KEY)
            await client.connect()
            conn = next(iter(api._clients))
            requests: asyncio.Queue[UpdateCheckRequest] = asyncio.Queue()

            async def intercept(message: Message | None) -> None:
                assert isinstance(message, UpdateCheckRequest)
                requests.put_nowait(message)

            try:
                with patch.object(conn, "write_message", intercept):
                    update.request_update_check()
                    old = await asyncio.wait_for(requests.get(), 2)
                    update.request_update_check()
                    new = await asyncio.wait_for(requests.get(), 2)
                    assert old.request_id != new.request_id and not new.want_summary
                    await other.connect()
                    answer = UpdateCheckResultRequest(
                        key=new.key, device_id=7, request_id=new.request_id, latest_version="2",
                        release_summary="unsolicited", firmware_path="/fw.bin",
                    )
                    peer = next(c for c in api._clients if c is not conn)
                    await peer.handle_message(answer)
                    for field, wrong in (("request_id", old.request_id), ("device_id", 0), ("key", 0)):
                        invalid = UpdateCheckResultRequest()
                        invalid.CopyFrom(answer)
                        setattr(invalid, field, wrong)
                        await conn.handle_message(invalid)
                    assert not conn._update_checks[new.request_id][1].done()
                    await conn.handle_message(answer)
                    await asyncio.wait_for(api._update_tasks[update], 2)
                    assert update.latest_version == "2" and not update.release_summary
                    assert update.firmware_url == "https://example.org/fw.bin"
                    answer.latest_version = "3"
                    await conn.handle_message(answer)
                    assert update.latest_version == "2"
            finally:
                await other.disconnect()
                await client.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("key", [None, bytes(32), NOISE_KEY])
def test_check_requires_verified_noise_and_advertised_feature(key: str | bytes | None) -> None:
    async def run() -> None:
        device = Device("checks", encryption_key=key)
        update = UpdateEntity("FW", manifest_url="https://example.org/list.json", chip_family="ESP32")
        device.add_entity(update)
        async with serving(device) as (api, port):
            client = APIClient("127.0.0.1", port, noise_psk=device.encryption_key)
            await client.connect()
            try:
                conn = next(iter(api._clients))
                if key == NOISE_KEY:
                    conn.client_features = 2  # Unknown bit only.
                assert not conn.can_check_updates
                with patch.object(conn, "write_message") as write:
                    update.request_update_check()
                    await asyncio.wait_for(api._update_tasks[update], 2)
                    write.assert_not_called()
            finally:
                await client.disconnect()

    asyncio.run(run())


def test_check_timeout_and_disconnect_release_pending_request() -> None:
    async def run() -> None:
        device = Device("checks", encryption_key=NOISE_KEY)
        update = UpdateEntity("FW", manifest_url="https://example.org/list.json", chip_family="ESP32")
        device.add_entity(update)
        async with serving(device) as (api, port):
            client = APIClient("127.0.0.1", port, noise_psk=NOISE_KEY)
            await client.connect()
            conn = next(iter(api._clients))
            with patch.object(conn, "write_message"):
                with patch("aioesphomeserver.native_api_server.UPDATE_CHECK_TIMEOUT", 0.01):
                    update.request_update_check()
                    await asyncio.wait_for(api._update_tasks[update], 2)
                assert not conn._update_checks
                update.request_update_check()
                task = api._update_tasks[update]
                await asyncio.sleep(0)
                assert conn._update_checks
            await client.disconnect()
            await asyncio.wait_for(task, 2)
            assert not conn._update_checks and not api._update_tasks

    asyncio.run(run())


def test_retry_uses_new_request_id_and_drops_answer_after_channel_change() -> None:
    async def run() -> None:
        device = Device("checks", encryption_key=NOISE_KEY)
        update = UpdateEntity("FW", manifest_url="https://example.org/list.json", chip_family="ESP32")
        device.add_entity(update)
        async with serving(device) as (api, port):
            clients = [APIClient("127.0.0.1", port, noise_psk=NOISE_KEY) for _ in range(2)]
            attempts: list[tuple[NativeApiConnection, int]] = []

            async def answer(conn: NativeApiConnection, message: Message | None) -> None:
                assert isinstance(message, UpdateCheckRequest)
                attempts.append((conn, message.request_id))
                if len(attempts) == 2:
                    update.manifest_url = "https://example.org/beta.json"
                await conn.handle_message(UpdateCheckResultRequest(
                    key=message.key, device_id=message.device_id, request_id=message.request_id,
                    latest_version="" if len(attempts) == 1 else "stale",
                ))

            try:
                for client in clients:
                    await client.connect()
                with patch.object(NativeApiConnection, "write_message", answer):
                    update.request_update_check()
                    await asyncio.wait_for(api._update_tasks[update], 2)
                assert len(attempts) == 2
                assert attempts[0][0] is not attempts[1][0] and attempts[0][1] != attempts[1][1]
                assert not update.latest_version
            finally:
                for client in clients:
                    await client.disconnect()

    asyncio.run(run())


def test_keepalive_ping_does_not_discard_partial_frames_and_silent_peer_expires() -> None:
    async def run() -> None:
        async with serving(Device("idle", keepalive_interval=3600)) as (api, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                wire = NativeApiConnection(api, reader, writer)
                await wire.write_message(HelloRequest(api_version_major=1, api_version_minor=19))
                hello = await wire.read_next_message()
                assert isinstance(hello, HelloResponse) and hello.keepalive_interval == 3600
                conn = next(iter(api._clients))
                assert conn.client_api_version == (1, 19) and not conn.client_features
                assert conn._keepalive_timer is not None
                conn._keepalive_timer.cancel()
                writer.write(b"\x00")  # First byte of the client's PingRequest.
                await writer.drain()
                await asyncio.sleep(0)
                conn._last_rx = asyncio.get_running_loop().time() - 3601
                conn._check_idle(3600)
                assert isinstance(await wire.read_next_message(), PingRequest)
                assert 298 < conn._keepalive_timer.when() - asyncio.get_running_loop().time() <= 300
                writer.write(bytes((0, PROTO_TO_MESSAGE_TYPE[PingRequest])))
                assert isinstance(await wire.read_next_message(), PingResponse)
                assert conn._keepalive_timer.when() - asyncio.get_running_loop().time() > 3500
                conn._keepalive_timer.cancel()
                conn._check_idle(0.05)
                assert isinstance(await wire.read_next_message(), PingRequest)
                try:
                    assert await reader.read(1) == b""
                except ConnectionResetError:
                    pass  # A transport abort may reset the socket on Windows.
            finally:
                writer.close()

    async def bounded() -> None:
        async with asyncio.timeout(4):
            await run()

    asyncio.run(bounded())


def test_config_and_wizard_validation() -> None:
    for value in (59, 3601):
        with pytest.raises(ValueError, match="keepalive_interval"):
            Device("idle", keepalive_interval=value)
    for url in ("", "file:///demo", "http://"):
        with pytest.raises(ValueError, match="manifest_url"):
            UpdateEntity("FW", manifest_url=url, chip_family="ESP32")

    def page(role: str, platform: str = "switch") -> WizardPage:
        return WizardPage.from_dict({"entities": [{"key": 1, "role": role, "platform": platform}]})

    OnboardingWizard([page("demo.power"), page("demo.power")])
    for role in ("Bad.role", "bare", "x." + "a" * 62):
        with pytest.raises(ValueError, match="role"):
            OnboardingWizard([page(role)])
    with pytest.raises(ValueError, match="role"):
        OnboardingWizard([page("demo.power"), page("demo.power", "sensor")])
