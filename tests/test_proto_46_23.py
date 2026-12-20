"""Interop and lifecycle checks for the 46.6.0 -> 46.23.0 protocol changes."""

from __future__ import annotations

import asyncio
import logging
import random
import string
import struct
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager

import pytest
from aioesphomeapi import APIClient, APIVersion
from aioesphomeapi.api_pb2 import (
    CoverCommandRequest, DeviceWizardRequest, DeviceWizardResponse, ExecuteServiceRequest,
    GetYamlRequest, GetYamlResponse, PingRequest, PingResponse, SerialProxyIdentity,
    UsbDeviceDescriptor, WizardInputSetRequest, InfraredRFTransmitRawTimingsRequest,
    InfraredRFTransmitCompleteResponse, SendspinPairingTokenRequest,
)
from aioesphomeapi.core import TimeoutAPIError
from aioesphomeapi.model import (
    CoverInfo, CoverOperation, DeviceRelation, MediaPlayerInfo,
    SendspinFeature, SendspinPairingTokenResponse, SendspinPairingTokenStatus,
    SerialProxyIdentitySource,
)

from aioesphomeserver import (
    CoverEntity, Device, NativeApiServer, OnboardingWizard, SendspinProvider, SerialProxy,
    ServiceArgument, StoredYaml, WizardPage, SwitchEntity, InfraredEntity,
)
from aioesphomeserver.native_api_server import NativeApiConnection, MAX_PENDING_SETUP_REQUESTS
from examples.device_setup import CALENDARS_KEY, NOISE_KEY, build_device
from examples.check_device_setup_client import check as check_setup_client
from examples.entity_showcase import DemoCover, build_device as build_showcase

if sys.version_info >= (3, 14):
    from compression.zstd import decompress
else:
    from backports.zstd import decompress


@asynccontextmanager
async def connected(device: Device) -> AsyncIterator[tuple[APIClient, NativeApiServer]]:
    api = NativeApiServer(name="_api", port=0, host="127.0.0.1")
    device.add_entity(api)
    task = asyncio.create_task(api.run())
    client = None
    try:
        await asyncio.wait_for(api.wait_started(), 3)
        assert api.bound_port is not None
        client = APIClient(
            "127.0.0.1", api.bound_port, noise_psk=device.encryption_key, keepalive=60,
        )
        await client.connect()
        yield client, api
    finally:
        if client is not None:
            await client.disconnect()
        await api.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def wait_for(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0)


async def ping(client: APIClient) -> None:
    await client._get_connection().send_message_await_response(PingRequest(), PingResponse, 2)


async def get_yaml(client: APIClient) -> list[GetYamlResponse]:
    messages = await client._get_connection().send_messages_await_response_complex(
        (GetYamlRequest(),), None,
        lambda message: isinstance(message, GetYamlResponse) and message.done,
        (GetYamlResponse,), 3,
    )
    return [message for message in messages if isinstance(message, GetYamlResponse)]


def unpack_yaml(chunks: list[GetYamlResponse]) -> dict[str, bytes]:
    assert chunks and chunks[-1].done
    assert all(not chunk.done for chunk in chunks[:-1])
    assert all(chunk.total_size == 0 for chunk in chunks[1:])
    compressed = b"".join(chunk.data for chunk in chunks)
    assert chunks[0].total_size == len(compressed)
    data = decompress(compressed)
    assert data[:4] == b"EHY1"
    count, = struct.unpack_from("<I", data, 4)
    offset = 8
    files = {}
    for _ in range(count):
        path_length, = struct.unpack_from("<H", data, offset)
        offset += 2
        path = data[offset:offset + path_length].decode("utf-8")
        offset += path_length
        length, = struct.unpack_from("<I", data, offset)
        offset += 4
        files[path] = data[offset:offset + length]
        offset += length
    assert offset == len(data)
    return files


def test_official_client_reads_setup_example_and_sends_wizard_inputs() -> None:
    async def run() -> None:
        device = build_device()
        assert device.wizard is not None
        async with connected(device) as (client, api):
            assert client.api_version == APIVersion(1, 21)
            caps = await client.device_capabilities()
            assert caps.wizard.configured and caps.store_yaml.supported
            assert caps.sendspin.feature_flags == SendspinFeature.PAIRING_TOKEN
            wizard = await client.device_wizard()
            page = wizard.pages[0]
            assert page.entities[0].key == device.entities[0].key
            assert page.entities[0].role == "demo.relay"
            assert page.entities[0].platform == "switch"
            assert page.inputs[0].entity_filters[0].domain == ["calendar"]
            assert page.inputs[0].multiple and page.inputs[0].max_length == 1023
            client.wizard_input_set(CALENDARS_KEY, ["calendar.a", "calendar.b"])
            await ping(client)
            assert device.wizard.selections[CALENDARS_KEY] == ("calendar.a", "calendar.b")
            result = await client.sendspin_pairing_token()
            assert result.status == SendspinPairingTokenStatus.NOT_READY and not result.token
            chunks = await get_yaml(client)
            assert await client.get_yaml() == b"".join(chunk.data for chunk in chunks)
            files = unpack_yaml(chunks)
            assert files["device.yaml"] == b"esphome:\n  name: device-setup-example\n"

            # A reconnect can fetch the wizard and resend the stored choices.
            await client.disconnect()
            await client.connect()
            client.wizard_input_set(CALENDARS_KEY, "calendar.c")
            await ping(client)
            assert device.wizard.selections[CALENDARS_KEY] == ("calendar.c",)
            assert await client.device_wizard() == wizard
            assert api.bound_port is not None
            await check_setup_client("127.0.0.1", api.bound_port, NOISE_KEY)

    asyncio.run(run())


def test_wizard_validates_normalized_utf8_inputs_and_unknown_keys() -> None:
    class RecordingWizard(OnboardingWizard):
        changes: list[tuple[int, tuple[str, ...]]]

        async def on_input(self, key: int, entity_ids: tuple[str, ...]) -> None:
            self.changes.append((key, entity_ids))

    async def run() -> None:
        wizard = RecordingWizard([WizardPage.from_dict({
            "title": "[%key:component::demo::name%]",
            "entities": [{"key": 123, "device_id": 7, "description": "Test control"}],
            "inputs": [{"key": 1, "entity_filters": [{
                "integration": "esphome", "domain": ["sensor"],
                "device_class": ["temperature"], "supported_features": ["1"],
            }]}, {"key": 2, "multiple": True, "max_length": 17}],
        })])
        wizard.changes = []
        async with connected(Device("wizard", wizard=wizard)) as (client, _):
            page = (await client.device_wizard()).pages[0]
            assert page.title.startswith("[%key:")
            assert page.entities[0].device_id == 7 and page.entities[0].description == "Test control"
            filters = page.inputs[0].entity_filters[0]
            assert filters.integration == "esphome" and filters.device_class == ["temperature"]
            assert filters.supported_features == ["1"]
            conn = client._get_connection()
            # Normalized size is exactly 17 even though the wire value is longer.
            conn.send_message(WizardInputSetRequest(key=2, entity_id=" sensor.a , sensor.b "))
            client.wizard_input_set(1, "sensor.good")
            await ping(client)
            assert wizard.selections == {1: ("sensor.good",), 2: ("sensor.a", "sensor.b")}
            for key, value in (
                (999, "sensor.unknown"), (1, ""), (1, "invalid"),
                (1, "sensor.a,sensor.b"), (1, "sensor." + "温" * 83),
                (2, "sensor.a,,sensor.b"), (2, "sensor.a,invalid"),
                (2, "sensor.aa,sensor.bb"), (2, "sensor.a,"),
                (2, "sensor." + "a" * 4090),
            ):
                conn.send_message(WizardInputSetRequest(key=key, entity_id=value))
            client.wizard_input_set(1, "sensor.good")  # Unchanged selections are idempotent.
            await ping(client)
            assert len(wizard.changes) == 2
            assert wizard.selections[1] == ("sensor.good",)

    asyncio.run(run())


class TokenProvider(SendspinProvider):
    status = SendspinPairingTokenStatus.OK
    fail = False
    calls = 0

    async def on_pairing_token(self) -> SendspinPairingTokenResponse:
        self.calls += 1
        if self.fail:
            raise RuntimeError("secret-pairing-token")
        return SendspinPairingTokenResponse.from_dict({
            "status": self.status, "token": "secret-pairing-token",
        })


def test_sendspin_requires_actual_noise_and_keeps_token_out_of_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        provider = TokenProvider(client_id="A" * 43)
        async with connected(Device("plaintext", sendspin=provider)) as (client, _):
            result = await client.sendspin_pairing_token()
            assert result.status == SendspinPairingTokenStatus.ENCRYPTION_REQUIRED
            assert not result.token and provider.calls == 0
        async with connected(Device(
            "encrypted", encryption_key=NOISE_KEY, sendspin=provider,
        )) as (client, _):
            assert (await client.device_capabilities()).sendspin.client_id == "A" * 43
            for status in SendspinPairingTokenStatus:
                provider.status = status
                result = await client.sendspin_pairing_token()
                assert result.status == status
                assert result.token == (
                    "secret-pairing-token" if status == SendspinPairingTokenStatus.OK else ""
                )
                assert "secret-pairing-token" not in repr(result)
            provider.fail = True
            result = await client.sendspin_pairing_token()
            assert result.status == SendspinPairingTokenStatus.FAILED and not result.token
            await ping(client)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())
    assert "secret-pairing-token" not in caplog.text


def test_yaml_stream_is_independent_per_connection_and_cancelled_on_disconnect() -> None:
    class PausedYaml(StoredYaml):
        def __init__(self) -> None:
            super().__init__({"main.yaml": "# 配置\n", "packages/test.yaml": b"sensor: []\n"},
                             allow_unencrypted=True, chunk_size=7)
            self.release = asyncio.Event()
            self.calls = 0
            self.cancelled = asyncio.Event()

        async def send(self, client: NativeApiConnection) -> None:
            self.calls += 1
            try:
                await self.release.wait()
                await super().send(client)
            except asyncio.CancelledError:
                self.cancelled.set()
                raise

    async def run() -> None:
        stored = PausedYaml()
        async with connected(Device("yaml", stored_yaml=stored)) as (client, api):
            owner = next(iter(api._clients))
            task = asyncio.create_task(get_yaml(client))
            await wait_for(lambda: stored.calls == 1)
            client._get_connection().send_message(GetYamlRequest())
            await ping(client)
            assert stored.calls == 1
            assert api.bound_port is not None
            other = APIClient("127.0.0.1", api.bound_port, keepalive=60)
            await other.connect()
            try:
                other_task = asyncio.create_task(get_yaml(other))
                await wait_for(lambda: stored.calls == 2)
                stored.release.set()
                chunks, other_chunks = await asyncio.gather(task, other_task)
                assert len(chunks) > 1
                assert unpack_yaml(chunks) == unpack_yaml(other_chunks) == {
                    "main.yaml": "# 配置\n".encode(), "packages/test.yaml": b"sensor: []\n",
                }
            finally:
                await other.disconnect()
            await wait_for(lambda: owner._yaml_task is None)
            stored.release.clear()
            client._get_connection().send_message(GetYamlRequest())
            await wait_for(lambda: stored.calls == 3)
            pending = owner._yaml_task
            assert pending is not None
            await client.disconnect()
            await asyncio.wait_for(stored.cancelled.wait(), 2)
            assert pending.cancelled()
            await wait_for(lambda: owner._yaml_task is None)

    asyncio.run(run())


def test_new_discovery_fields_cover_commands_and_optional_service_arguments() -> None:
    async def run() -> None:
        device, entities = build_showcase()
        cover = entities["cover"]
        assert isinstance(cover, DemoCover) and cover.key is not None
        proxy = SerialProxy("USB UART", identity=SerialProxyIdentity(
            source=SerialProxyIdentitySource.USB,
            usb=UsbDeviceDescriptor(interface_class=2, port_number=3),
        ))
        device.serial_proxies.append(proxy)
        values = []

        async def set_value(value: float) -> None:
            values.append(value)

        service = device.add_service("set_value", set_value, arguments={
            "value": ServiceArgument(float, "A ratio", "0.6", True, "0.6"),
        })
        async with connected(device) as (client, _):
            info, discovered, services = await client.device_info_and_list_entities()
            assert info.devices[0].relation == DeviceRelation.CHILD
            cover_info = next(item for item in discovered if isinstance(item, CoverInfo))
            assert cover_info.supports_stop_tilt and cover_info.supports_toggle
            media = next(item for item in discovered if isinstance(item, MediaPlayerInfo))
            assert media.supported_formats[0].bitrate == 192
            identity = await client.serial_proxy_get_identity(0)
            assert identity.usb.interface_class == 2 and identity.usb.port_number == 3
            assert services[0].args[0].optional and services[0].args[0].default_value == "0.6"
            assert services[0].args[0].description == "A ratio"
            with pytest.raises(KeyError):
                await client.execute_service(services[0], {})
            client._get_connection().send_message(ExecuteServiceRequest(key=service.key))
            await ping(client)
            assert not values  # optional/default are advisory; wire args remain positional.
            await client.execute_service(services[0], {"value": 0.25})
            await wait_for(lambda: bool(values))
            assert values == [0.25]
            client.cover_command(cover.key, toggle=True)
            await ping(client)
            assert cover.position == 0
            client.cover_command(cover.key, toggle=True)
            await ping(client)
            assert cover.position == 1
            cover.current_operation = CoverOperation.IS_CLOSING
            client.cover_command(cover.key, toggle=True)
            await ping(client)
            assert cover.current_operation == CoverOperation.IDLE and cover.position == 1
            # Tilt stop reaches the dedicated backend hook without changing position.
            stopped = asyncio.Event()

            async def stop_tilt() -> None:
                stopped.set()

            cover.on_stop_tilt = stop_tilt  # type: ignore[method-assign]
            cover.tilt = 0.4
            client.cover_command(cover.key, stop_tilt=True)
            await asyncio.wait_for(stopped.wait(), 2)
            assert cover.tilt == 0.4 and cover.position == 1

    asyncio.run(run())


def test_unconfigured_wizard_is_not_advertised_or_answered() -> None:
    async def run() -> None:
        async with connected(Device("no-capabilities")) as (client, _):
            caps = await client.device_capabilities()
            assert not caps.wizard.configured and not caps.store_yaml.supported
            assert caps.sendspin.feature_flags == 0
            with pytest.raises(TimeoutAPIError):
                await client._get_connection().send_message_await_response(
                    DeviceWizardRequest(), DeviceWizardResponse, 0.05,
                )
            await ping(client)

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/absolute.yaml", "C:/file.yaml", "../secret", "a/../b", "\\server", ""])
def test_yaml_rejects_non_relative_paths(path: str) -> None:
    with pytest.raises(ValueError):
        StoredYaml({path: "sample"})


def test_yaml_requires_encryption_unless_explicitly_allowed() -> None:
    with pytest.raises(ValueError, match="encryption_key"):
        Device("yaml", stored_yaml=StoredYaml({"test.yaml": "test"}))
    Device("yaml", stored_yaml=StoredYaml({"test.yaml": "test"}, allow_unencrypted=True))


def test_cover_unsupported_stop_tilt_does_not_suppress_valid_tilt() -> None:
    async def run() -> None:
        cover = CoverEntity(name="Tilt", supports_tilt=True, position=0.5)
        Device("tilt-test").add_entity(cover)
        await cover.on_command(CoverCommandRequest(
            stop_tilt=True, has_tilt=True, tilt=0.75, toggle=True,
        ))
        assert cover.tilt == 0.75 and cover.position == 0.5
        cover.supports_stop_tilt = True
        await cover.on_command(CoverCommandRequest(stop_tilt=True, has_tilt=True, tilt=0.1))
        assert cover.tilt == 0.75
        # A stop takes precedence over simultaneous position/tilt/toggle requests.
        cover.supports_toggle = True
        await cover.on_command(CoverCommandRequest(
            stop=True, has_position=True, position=1, has_tilt=True, tilt=0, toggle=True,
        ))
        assert cover.position == 0.5 and cover.tilt == 0.75

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_wizard_failed_or_cancelled_selection_can_be_retried(cancel: bool) -> None:
    async def run() -> None:
        started = asyncio.Event()

        class Wizard(OnboardingWizard):
            calls = 0

            async def on_input(self, key: int, entity_ids: tuple[str, ...]) -> None:
                self.calls += 1
                if self.calls == 1:
                    started.set()
                    if cancel:
                        await asyncio.Event().wait()
                    raise RuntimeError("backend failed")

        wizard = Wizard([WizardPage.from_dict({"inputs": [{"key": 1}]})])
        request = WizardInputSetRequest(key=1, entity_id="sensor.test")
        task = asyncio.create_task(wizard.handle_input(request))
        await asyncio.wait_for(started.wait(), 2)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
            await task
        assert not wizard.selections
        await wizard.handle_input(request)
        await wizard.handle_input(request)
        assert wizard.calls == 2 and wizard.selections == {1: ("sensor.test",)}

    asyncio.run(run())


def test_wizard_concurrent_selections_are_applied_in_order() -> None:
    async def run() -> None:
        started, release, second_requested = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls: list[tuple[str, ...]] = []

        class Wizard(OnboardingWizard):
            async def on_input(self, key: int, entity_ids: tuple[str, ...]) -> None:
                calls.append(entity_ids)
                if len(calls) == 1:
                    started.set()
                    await release.wait()

        wizard = Wizard([WizardPage.from_dict({"inputs": [{"key": 1}]})])
        first = asyncio.create_task(wizard.handle_input(
            WizardInputSetRequest(key=1, entity_id="sensor.first")))
        await asyncio.wait_for(started.wait(), 2)

        async def apply_second() -> None:
            second_requested.set()
            await wizard.handle_input(WizardInputSetRequest(key=1, entity_id="sensor.second"))

        second = asyncio.create_task(apply_second())
        await asyncio.wait_for(second_requested.wait(), 2)
        assert calls == [("sensor.first",)] and not wizard.selections
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        assert calls == [("sensor.first",), ("sensor.second",)]
        assert wizard.selections == {1: ("sensor.second",)}

    asyncio.run(run())


def test_slow_wizard_preserves_input_and_ha_subscription_order_without_blocking_ping() -> None:
    async def run() -> None:
        started, release = asyncio.Event(), asyncio.Event()
        calls: list[tuple[str, ...]] = []
        subscriptions: list[str] = []
        applied_when_subscribed: list[dict[int, tuple[str, ...]]] = []

        class Wizard(OnboardingWizard):
            async def on_input(self, key: int, entity_ids: tuple[str, ...]) -> None:
                calls.append(entity_ids)
                if len(calls) == 1:
                    started.set()
                    await release.wait()
                await device.subscribe_homeassistant_state(entity_ids[0])

        wizard = Wizard([WizardPage.from_dict({"inputs": [{"key": 1}]})])
        device = Device("ordered-setup", encryption_key=NOISE_KEY, wizard=wizard)
        async with connected(device) as (client, api):
            client.wizard_input_set(1, "sensor.first")
            await asyncio.wait_for(started.wait(), 2)
            client.wizard_input_set(1, "sensor.second")

            def on_subscription(entity: str, attribute: str | None) -> None:
                subscriptions.append(entity)
                applied_when_subscribed.append(dict(wizard.selections))

            client.subscribe_home_assistant_states(on_subscription, on_subscription)
            await ping(client)
            assert calls == [("sensor.first",)] and not subscriptions
            assert not next(iter(api._clients)).subscribe_to_homeassistant_states
            release.set()
            await wait_for(lambda: len(subscriptions) == 2)
            assert calls == [("sensor.first",), ("sensor.second",)]
            assert subscriptions == ["sensor.first", "sensor.second"]
            assert applied_when_subscribed == [{1: ("sensor.second",)}] * 2

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["wizard", "sendspin"])
@pytest.mark.parametrize("overflow", [False, True])
def test_slow_setup_ping_and_disconnect_cleanup(kind: str, overflow: bool) -> None:
    async def run() -> None:
        started, cancelled = asyncio.Event(), asyncio.Event()
        calls = 0

        async def block() -> None:
            nonlocal calls
            calls += 1
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        class Wizard(OnboardingWizard):
            async def on_input(self, key: int, entity_ids: tuple[str, ...]) -> None:
                await block()

        class Provider(SendspinProvider):
            async def on_pairing_token(self) -> SendspinPairingTokenResponse:
                await block()
                return await super().on_pairing_token()

        wizard = Wizard([WizardPage.from_dict({"inputs": [{"key": 1}]})])
        async with connected(Device(
            "cancel-setup", encryption_key=NOISE_KEY, wizard=wizard, sendspin=Provider(),
        )) as (client, api):
            owner = next(iter(api._clients))
            message = (WizardInputSetRequest(key=1, entity_id="sensor.test")
                       if kind == "wizard" else SendspinPairingTokenRequest())
            client._get_connection().send_message(message)
            await asyncio.wait_for(started.wait(), 2)
            await ping(client)
            worker = owner._setup_task
            assert worker is not None
            # Pending requests must never run after the connection is closed.
            for _ in range(MAX_PENDING_SETUP_REQUESTS + 1 if overflow else 2):
                client._get_connection().send_message(message)
            if not overflow:
                await ping(client)
                await client.disconnect(force=True)
            await asyncio.wait_for(cancelled.wait(), 2)
            await wait_for(lambda: owner._setup_task is None and not owner._setup_queue)
            assert worker.done() and calls == 1 and not wizard.selections

    asyncio.run(run())


def test_setup_hook_can_close_its_own_connection() -> None:
    async def run() -> None:
        finished = asyncio.Event()

        class Wizard(OnboardingWizard):
            async def on_input(self, key: int, entity_ids: tuple[str, ...]) -> None:
                await owner.stop(wait_closed=False)
                finished.set()

        wizard = Wizard([WizardPage.from_dict({"inputs": [{"key": 1}]})])
        async with connected(Device("self-stop", wizard=wizard)) as (client, api):
            owner = next(iter(api._clients))
            client.wizard_input_set(1, "sensor.test")
            await asyncio.wait_for(finished.wait(), 2)
            assert not owner.running and not owner._setup_queue

    asyncio.run(run())


def test_wizard_noise_size_boundary_is_rejected_before_serving() -> None:
    from tools.review_46_23 import large_wizard

    # Exercise a real near-limit protobuf response with both official transports.
    result = asyncio.run(large_wizard())
    assert 65500 <= result["accepted_response_bytes"] <= 65515
    assert result["plaintext_received"] and result["noise_result"] == "OK"
    rng = random.Random(0)
    title = "".join(rng.choices(string.ascii_letters + string.digits, k=100000))
    with pytest.raises(ValueError, match="Noise frame limit"):
        OnboardingWizard([WizardPage.from_dict({"title": title[:87477]})])


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("custom_keys", [False, True])
def test_commands_require_matching_device_id(encrypted: bool, custom_keys: bool) -> None:
    async def run() -> None:
        class Infrared(InfraredEntity):
            calls = 0

            async def on_command(self, carrier_frequency: int, repeat_count: int,
                                 timings: Sequence[int], modulation: int) -> None:
                self.calls += 1

        device = Device("routing", encryption_key=NOISE_KEY if encrypted else None)
        switch = SwitchEntity(name="child-switch", device_id=7)
        infrared = Infrared(name="child-ir", device_id=7)
        device.add_entity(switch)
        device.add_entity(infrared)
        if custom_keys:
            switch.set_key(12345)
            infrared.set_key(54321)
        assert switch.key is not None and infrared.key is not None
        async with connected(device) as (client, _):
            discovered, _ = await client.list_entities_services()
            assert {entity.key for entity in discovered} == {switch.key, infrared.key}
            for device_id in (0, 999, 7):
                client.switch_command(switch.key, True, device_id=device_id)
                await ping(client)
                assert await switch.get_state() is (device_id == 7)
                response = await client._get_connection().send_message_await_response(
                    InfraredRFTransmitRawTimingsRequest(
                        key=infrared.key, device_id=device_id, timings=[100, -100],
                    ), InfraredRFTransmitCompleteResponse, 2,
                )
                assert response.success is (device_id == 7)
                assert response.device_id == device_id and response.key == infrared.key
            assert infrared.calls == 1

    asyncio.run(run())


@pytest.mark.parametrize("kind,encrypted", [
    ("wizard", False), ("wizard", True), ("sendspin", True),
])
def test_cancelled_backend_closes_connection_and_discards_pending_setup(
    encrypted: bool, kind: str,
) -> None:
    async def run() -> None:
        started = asyncio.Event()
        backend_task: asyncio.Task[bool] | None = None
        calls = 0

        async def backend() -> None:
            nonlocal backend_task, calls
            calls += 1
            if calls == 1:
                backend_task = asyncio.create_task(asyncio.Event().wait())
                started.set()
                await backend_task

        class Wizard(OnboardingWizard):
            async def on_input(self, key: int, entity_ids: tuple[str, ...]) -> None:
                await backend()

        class Provider(SendspinProvider):
            async def on_pairing_token(self) -> SendspinPairingTokenResponse:
                await backend()
                return await super().on_pairing_token()

        wizard = Wizard([WizardPage.from_dict({"inputs": [{"key": 1}]})])
        async with connected(Device(
            "cancelled-backend", encryption_key=NOISE_KEY if encrypted else None,
            wizard=wizard, sendspin=Provider(),
        )) as (client, api):
            owner = next(iter(api._clients))
            request = (WizardInputSetRequest(key=1, entity_id="sensor.test")
                       if kind == "wizard" else SendspinPairingTokenRequest())
            client._get_connection().send_message(request)
            await asyncio.wait_for(started.wait(), 2)
            worker = owner._setup_task
            assert worker is not None and backend_task is not None
            client._get_connection().send_message(request)
            client.subscribe_home_assistant_states(lambda *_: None, lambda *_: None)
            await ping(client)
            assert len(owner._setup_queue) == 2
            # Cancel the awaited child, not the connection or worker itself.
            backend_task.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            assert worker.cancelled()
            await wait_for(lambda: owner not in api._clients)
            assert not owner.running and owner.writer.is_closing()
            assert not owner._setup_queue and owner._setup_task is None
            assert not owner.subscribe_to_homeassistant_states
            assert calls == 1 and not wizard.selections
            # The wizard lock is released; resending on a new connection works.
            await client.disconnect(force=True)
            await client.connect()
            client._get_connection().send_message(request)
            await wait_for(lambda: calls == 2)
            await ping(client)
            if kind == "wizard":
                assert wizard.selections == {1: ("sensor.test",)}

    asyncio.run(run())


def test_entity_lookup_tracks_current_keys_instead_of_positions() -> None:
    device = Device("lookup")
    first, second = SwitchEntity(name="first"), SwitchEntity(name="second")
    device.add_entity(first)
    device.add_entity(second)
    first.set_key(12345)
    second.set_key(1)
    assert device.get_entity_by_key(12345) is first
    assert device.get_entity_by_key(1) is second
    assert device.get_entity_by_key(2) is None
    assert device.get_entity_by_key(54321) is None
    first.set_key(54321)
    assert device.get_entity_by_key(12345) is None
    assert device.get_entity_by_key(54321) is first


@pytest.mark.parametrize("supports_tilt,requested,expected", [
    (False, 0.8, 0.4), (True, -0.5, 0.0), (True, 2.0, 1.0),
])
def test_cover_tilt_requires_trait_and_clamps_range(
    supports_tilt: bool, requested: float, expected: float,
) -> None:
    async def run() -> None:
        cover = CoverEntity(name="tilt", supports_tilt=supports_tilt, tilt=0.4)
        Device("tilt").add_entity(cover)
        await cover.on_command(CoverCommandRequest(has_tilt=True, tilt=requested))
        assert cover.tilt == expected

    asyncio.run(run())
