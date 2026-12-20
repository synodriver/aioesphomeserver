"""Official-client interop for crash reports, wake word audio and USB metadata."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import cast

import pytest
from aioesphomeapi import APIClient
from aioesphomeapi.api_pb2 import (
    CrashReportCore, CrashReportResponse,
    SerialProxyIdentity, SubscribeVoiceAssistantRequest, UsbDeviceDescriptor,
    VoiceAssistantEventResponse, VoiceAssistantRequest, VoiceAssistantResponse,
)
from aioesphomeapi.model import (
    CrashReason, CrashReportFlag, SerialProxyIdentitySource, VoiceAssistantAudioSettings,
    VoiceAssistantEventType, VoiceAssistantFeature, VoiceAssistantWakeWordAudio,
)
from google.protobuf.message import Message

from aioesphomeserver import (
    CrashReportStore, Device, NativeApiServer, SerialProxy, VoiceAssistant,
    VoiceAssistantError,
)
from aioesphomeserver.native_api_server import NativeApiConnection


@asynccontextmanager
async def connected(device: Device) -> AsyncIterator[tuple[APIClient, NativeApiServer]]:
    server = NativeApiServer(name="_api", host="127.0.0.1", port=0)
    device.add_entity(server)
    task = asyncio.create_task(server.run())
    client = None
    try:
        await asyncio.wait_for(server.wait_started(), 3)
        assert server.bound_port is not None
        client = APIClient("127.0.0.1", server.bound_port, noise_psk=device.encryption_key, keepalive=60)
        await client.connect()
        yield client, server
    finally:
        if client is not None:
            await client.disconnect()
        await server.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def wait_for(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0)


def sample_report() -> CrashReportResponse:
    return CrashReportResponse(
        flags=int(CrashReportFlag.PRESENT | CrashReportFlag.BUILD_MATCHES
                  | CrashReportFlag.CAUSE | CrashReportFlag.FAULT_ADDRESS),
        reason=CrashReason.EXCEPTION, pc=0x40001234, cause=28, fault_address=0xDEADBEEF,
        build_time=1794000000, crashed_core=1,
        cores=[CrashReportCore(core=0, backtrace=[0x40000001, 0x40000002]),
               CrashReportCore(core=1, backtrace=[0x40001234, 0x40005678])],
    )


@pytest.mark.parametrize("encrypted", [False, True])
def test_crash_report_is_discovered_and_consumed_by_only_one_client(encrypted: bool) -> None:
    async def run() -> None:
        original = sample_report()
        store = CrashReportStore(original)
        original.pc = 0  # The caller cannot mutate the stored copy.
        device = Device("crash", crash_report=store, encryption_key=bytes(range(32)) if encrypted else None)
        async with connected(device) as (client, server):
            caps = await client.device_capabilities()
            assert caps.crash_report.flags == sample_report().flags
            assert server.bound_port is not None
            other = APIClient("127.0.0.1", server.bound_port, noise_psk=device.encryption_key)
            await other.connect()
            try:
                assert (await other.device_capabilities()).crash_report.flags & CrashReportFlag.PRESENT
                results = await asyncio.gather(client.crash_report(), other.crash_report())
                reports = [report for report in results if report.flags & CrashReportFlag.PRESENT]
                assert len(reports) == 1
                report = reports[0]
                assert report.reason == CrashReason.EXCEPTION
                assert (report.pc, report.cause, report.fault_address, report.build_time, report.crashed_core) == (
                    0x40001234, 28, 0xDEADBEEF, 1794000000, 1,
                )
                assert [(core.core, core.backtrace) for core in report.cores] == [
                    (0, [0x40000001, 0x40000002]), (1, [0x40001234, 0x40005678]),
                ]
                assert not store.flags
                assert not (await client.device_capabilities()).crash_report.flags
                empty = await client.crash_report()
                assert not empty.flags and not empty.cores
                store.set_report(sample_report())
                assert (await other.crash_report()).flags & CrashReportFlag.PRESENT
            finally:
                await other.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["failure", "cancel", "stopped", "replaced"])
def test_crash_report_send_does_not_lose_unsent_or_replaced_report(outcome: str) -> None:
    async def run() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        class Client:
            running = True

            async def write_message(self, message: Message) -> None:
                entered.set()
                await release.wait()
                if outcome == "failure":
                    raise BrokenPipeError()

        client = Client()
        store = CrashReportStore(sample_report())
        task = asyncio.create_task(store.send(cast(NativeApiConnection, client)))
        await asyncio.wait_for(entered.wait(), 2)
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if outcome == "stopped":
                client.running = False
            if outcome == "replaced":
                new = sample_report()
                new.pc = 123
                store.set_report(new)
            release.set()
            if outcome == "failure":
                with pytest.raises(BrokenPipeError):
                    await task
            else:
                await task
        assert store.flags & CrashReportFlag.PRESENT
        # Retry through a live official client, verifying the complete stored value.
        async with connected(Device("retry-crash", crash_report=store)) as (api_client, _):
            report = await api_client.crash_report()
            assert report.pc == (123 if outcome == "replaced" else 0x40001234)
            assert not store.flags

    asyncio.run(run())


def test_crash_store_without_report_returns_empty_response() -> None:
    async def run() -> None:
        async with connected(Device("no-crash", crash_report=CrashReportStore())) as (client, _):
            assert not (await client.device_capabilities()).crash_report.flags
            assert not (await client.crash_report()).flags

    asyncio.run(run())


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("multi_channel", [False, True])
def test_wake_word_audio_reaches_client_before_start_response(encrypted: bool, multi_channel: bool) -> None:
    async def run() -> None:
        voice = VoiceAssistant(wake_word_audio=True, multi_channel_audio=multi_channel)
        device = Device("wake-audio", voice_assistant=voice,
                        encryption_key=bytes(range(32)) if encrypted else None)
        async with connected(device) as (client, _):
            info = await client.device_info()
            caps = await client.device_capabilities()
            assert info.voice_assistant_feature_flags & VoiceAssistantFeature.WAKE_WORD_AUDIO
            assert caps.voice_assistant.feature_flags & VoiceAssistantFeature.WAKE_WORD_AUDIO
            received: list[tuple[bytes, bytes | None]] = []
            metadata: list[VoiceAssistantWakeWordAudio | None] = []
            release = asyncio.Event()
            ended = asyncio.Event()

            async def handle_start(
                conversation: str, flags: int, settings: VoiceAssistantAudioSettings,
                phrase: str | None, detection: VoiceAssistantWakeWordAudio | None,
            ) -> int:
                assert phrase == "Okay Nabu" and conversation == "test-conversation"
                metadata.append(detection)
                await release.wait()
                return 0

            async def handle_audio(data: bytes, data2: bytes | None) -> None:
                received.append((data, data2))

            async def handle_stop(abort: bool) -> None:
                ended.set()

            unsubscribe = client.subscribe_voice_assistant(
                handle_start=handle_start, handle_stop=handle_stop,
                handle_audio=handle_audio, wake_word_audio=True,
            )
            await voice.wait_until_subscribed(2)
            assert voice.is_wake_word_audio_requested
            detection = VoiceAssistantWakeWordAudio.from_dict({
                "wake_word_id": "okay_nabu", "audio_bytes": 4,
                "audio_bytes2": 8 if multi_channel else 0,
                "probability": 0.9, "probability_cutoff": 0.7,
            })
            start = asyncio.create_task(voice.start(
                conversation_id="test-conversation", wake_word_phrase="Okay Nabu", wake_word=detection,
            ))
            try:
                await voice.wait_until_streaming_audio(2)
                assert not start.done() and not voice.is_pipeline_active
                await voice.send_audio(b"wake", b"wake-ref" if multi_channel else None)
                await wait_for(lambda: bool(received) and bool(metadata))
                assert metadata[0] is not None
                assert metadata[0].wake_word_id == "okay_nabu"
                assert metadata[0].audio_bytes == 4 and metadata[0].audio_bytes2 == (8 if multi_channel else 0)
                assert metadata[0].probability == pytest.approx(0.9)
                assert metadata[0].probability_cutoff == pytest.approx(0.7)
                assert received == [(b"wake", b"wake-ref" if multi_channel else b"")]
                assert not start.done()  # Waiting for the verdict must not hold up audio.
                release.set()
                assert await asyncio.wait_for(start, 2) == 0
                await voice.send_audio(b"live", b"reference" if multi_channel else None)
                await voice.finish_audio()
                await asyncio.wait_for(ended.wait(), 2)
                assert not voice.is_streaming_audio and voice.is_pipeline_active
                unsubscribe()
                await wait_for(lambda: not voice.is_subscribed)
                assert not voice.is_wake_word_audio_requested
            finally:
                release.set()
                start.cancel()
                await asyncio.gather(start, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("backend_enabled,client_requested", [(True, False), (False, True)])
def test_wake_word_audio_falls_back_when_not_negotiated(backend_enabled: bool, client_requested: bool) -> None:
    async def run() -> None:
        voice = VoiceAssistant(wake_word_audio=backend_enabled)
        async with connected(Device("legacy-wake", voice_assistant=voice)) as (client, _):
            release = asyncio.Event()
            requests: list[VoiceAssistantRequest] = []
            conn = client._get_connection()
            remove = conn.add_message_callback(requests.append, (VoiceAssistantRequest,))

            async def handle_start(
                conversation: str, flags: int, settings: VoiceAssistantAudioSettings, phrase: str | None,
                detection: VoiceAssistantWakeWordAudio | None = None,
            ) -> int:
                assert detection is None
                await release.wait()
                return 0

            async def handle_audio(data: bytes, data2: bytes | None) -> None:
                raise AssertionError("buffered wake word audio must not be sent")

            async def handle_stop(abort: bool) -> None:
                pass

            unsubscribe = client.subscribe_voice_assistant(
                handle_start=handle_start, handle_stop=handle_stop,
                handle_audio=handle_audio, wake_word_audio=client_requested,
            )
            await voice.wait_until_subscribed(2)
            assert not voice.is_wake_word_audio_requested
            start = asyncio.create_task(voice.start(wake_word=VoiceAssistantWakeWordAudio.from_dict({
                "wake_word_id": "test", "audio_bytes": 4,
            })))
            try:
                await wait_for(lambda: bool(requests))
                assert not requests[0].wake_word_id and not requests[0].wake_word_audio_bytes
                assert not voice.is_streaming_audio
                release.set()
                assert await asyncio.wait_for(start, 2) == 0
            finally:
                unsubscribe()
                remove()
                release.set()
                start.cancel()
                await asyncio.gather(start, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("verdict", ["rejected", "error", "udp", "run_end", "disconnect", "timeout", "cancel", "stop"])
def test_wake_word_start_failure_stops_early_audio(verdict: str) -> None:
    async def run() -> None:
        events: list[VoiceAssistantEventType] = []

        class Voice(VoiceAssistant):
            async def on_event(self, event_type: VoiceAssistantEventType, data: dict[str, str]) -> None:
                events.append(event_type)

        voice = Voice(wake_word_audio=True)
        async with connected(Device("wake-verdict", voice_assistant=voice)) as (client, _):
            conn = client._get_connection()
            requests: list[VoiceAssistantRequest] = []
            conn.add_message_callback(requests.append, (VoiceAssistantRequest,))
            # Raw subscription avoids the official client's automatic start response.
            conn.send_message(SubscribeVoiceAssistantRequest(subscribe=True, flags=8))
            await voice.wait_until_subscribed(2)
            start = asyncio.create_task(voice.start(wake_word=VoiceAssistantWakeWordAudio.from_dict({
                "wake_word_id": "test", "audio_bytes": 4,
            }), timeout=0.05 if verdict == "timeout" else 3))
            await voice.wait_until_streaming_audio(2)
            if verdict in ("rejected", "run_end"):
                event = (VoiceAssistantEventType.VOICE_ASSISTANT_WAKE_WORD_REJECTED if verdict == "rejected"
                         else VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END)
                conn.send_message(VoiceAssistantEventResponse(event_type=event))
            elif verdict == "error":
                conn.send_message(VoiceAssistantResponse(error=True))
            elif verdict == "udp":
                conn.send_message(VoiceAssistantResponse(port=1234))
            elif verdict == "disconnect":
                await client.disconnect(force=True)
            elif verdict == "cancel":
                start.cancel()
            elif verdict == "stop":
                await voice.stop()
            with pytest.raises((VoiceAssistantError, asyncio.CancelledError, TimeoutError)):
                await start
            assert not voice.is_streaming_audio and not voice.is_pipeline_active
            assert voice._start_future is None
            if verdict == "rejected":
                assert events == [VoiceAssistantEventType.VOICE_ASSISTANT_WAKE_WORD_REJECTED]
            if verdict in ("timeout", "cancel", "stop"):
                await wait_for(lambda: len(requests) >= 2)
                assert requests[0].start and not requests[-1].start

    asyncio.run(run())


def test_finished_wake_word_audio_is_not_reopened_by_start_response() -> None:
    async def run() -> None:
        voice = VoiceAssistant(wake_word_audio=True)
        async with connected(Device("finished-wake", voice_assistant=voice)) as (client, _):
            conn = client._get_connection()
            conn.send_message(SubscribeVoiceAssistantRequest(subscribe=True, flags=8))
            await voice.wait_until_subscribed(2)
            start = asyncio.create_task(voice.start(wake_word=VoiceAssistantWakeWordAudio.from_dict({
                "wake_word_id": "test", "audio_bytes": 4,
            })))
            await voice.wait_until_streaming_audio(2)
            await voice.send_audio(b"wake")
            await voice.finish_audio()
            conn.send_message(VoiceAssistantResponse(port=0))
            assert await start == 0
            assert voice.is_pipeline_active and not voice.is_streaming_audio

    asyncio.run(run())


def test_crash_report_examples_work_with_official_client() -> None:
    from examples.crash_report import build_device
    from examples.check_device_setup_client import check

    async def run() -> None:
        device = build_device()
        assert device.crash_report is not None
        async with connected(device) as (client, server):
            assert server.bound_port is not None
            await check("127.0.0.1", server.bound_port, device.encryption_key or "")
            assert not device.crash_report.flags

    asyncio.run(run())


def test_wake_word_stream_example_sends_buffered_audio_before_live_audio() -> None:
    from examples.voice_assistant import ApplicationVoiceAssistant, stream_detected_wake_word

    async def run() -> None:
        voice = ApplicationVoiceAssistant()
        received: list[bytes] = []
        verified = asyncio.Event()

        async def chunks() -> AsyncIterator[bytes]:
            await asyncio.wait_for(verified.wait(), 2)
            yield b"live"

        async with connected(Device("wake-example", voice_assistant=voice)) as (client, _):
            async def handle_start(
                conversation: str, flags: int, settings: VoiceAssistantAudioSettings,
                phrase: str | None, detection: VoiceAssistantWakeWordAudio | None,
            ) -> int:
                assert detection is not None and detection.audio_bytes == 2048
                await wait_for(lambda: len(b"".join(received)) >= 2048)
                verified.set()
                return 0

            async def handle_audio(data: bytes, data2: bytes | None) -> None:
                received.append(data)

            async def handle_stop(abort: bool) -> None:
                pass

            unsubscribe = client.subscribe_voice_assistant(
                handle_start=handle_start, handle_audio=handle_audio,
                handle_stop=handle_stop, wake_word_audio=True,
            )
            await voice.wait_until_subscribed(2)
            await asyncio.wait_for(stream_detected_wake_word(voice, b"a" * 2048, chunks()), 3)
            await wait_for(lambda: len(received) == 3)
            assert received == [b"a" * 1024, b"a" * 1024, b"live"]
            unsubscribe()

    asyncio.run(run())


def test_usb_interface_description_is_preserved_by_identity_forwarding() -> None:
    async def run() -> None:
        proxy = SerialProxy("USB serial", identity=SerialProxyIdentity(
            source=SerialProxyIdentitySource.USB,
            usb=UsbDeviceDescriptor(interface_class=2, port_number=3, interface_description="UART bridge 接口"),
        ))
        async with connected(Device("usb-description", serial_proxies=[proxy])) as (client, _):
            identity = await client.serial_proxy_get_identity(0)
            assert identity.usb.interface_description == "UART bridge 接口"
            assert identity.usb.interface_class == 2 and identity.usb.port_number == 3

    asyncio.run(run())


@pytest.mark.parametrize("event_type", [
    VoiceAssistantEventType.VOICE_ASSISTANT_STT_END,
    VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END,
])
@pytest.mark.parametrize("during_write", [False, True])
def test_early_stt_end_is_not_reopened_by_request_drain_or_response(
    event_type: VoiceAssistantEventType, during_write: bool,
) -> None:
    async def run() -> None:
        voice = VoiceAssistant(wake_word_audio=True)
        entered, release = asyncio.Event(), asyncio.Event()

        class Client:
            async def write_message(self, message: Message) -> None:
                if isinstance(message, VoiceAssistantRequest) and message.start:
                    entered.set()
                    await release.wait()

        client = cast(NativeApiConnection, Client())
        await voice.handle_api_message(client, SubscribeVoiceAssistantRequest(subscribe=True, flags=8))
        start = asyncio.create_task(voice.start(wake_word=VoiceAssistantWakeWordAudio.from_dict({
            "wake_word_id": "test", "audio_bytes": 4,
        })))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if not during_write:
                release.set()
                await voice.wait_until_streaming_audio(2)
            await voice.handle_api_message(client, VoiceAssistantEventResponse(event_type=event_type))
            release.set()
            # Allow the request drain to complete before sending the response.
            await asyncio.sleep(0)
            assert not voice.is_streaming_audio
            await voice.handle_api_message(client, VoiceAssistantResponse(port=0))
            assert await start == 0
            assert voice.is_pipeline_active and not voice.is_streaming_audio
        finally:
            release.set()
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("verdict", ["rejected", "disconnect"])
def test_wake_word_example_exits_when_live_microphone_stalls(verdict: str) -> None:
    from examples.voice_assistant import stream_detected_wake_word

    async def run() -> None:
        voice = VoiceAssistant(wake_word_audio=True)
        reading, closed = asyncio.Event(), asyncio.Event()

        async def chunks() -> AsyncIterator[bytes]:
            try:
                reading.set()
                await asyncio.Event().wait()
                yield b"live"
            finally:
                closed.set()

        async with connected(Device("stalled-microphone", voice_assistant=voice)) as (client, _):
            client._get_connection().send_message(SubscribeVoiceAssistantRequest(subscribe=True, flags=8))
            await voice.wait_until_subscribed(2)
            task = asyncio.create_task(stream_detected_wake_word(voice, b"wake", chunks()))
            try:
                await asyncio.wait_for(reading.wait(), 2)
                if verdict == "rejected":
                    client.send_voice_assistant_event(
                        VoiceAssistantEventType.VOICE_ASSISTANT_WAKE_WORD_REJECTED, None,
                    )
                else:
                    await client.disconnect(force=True)
                await wait_for(task.done)
                with pytest.raises(VoiceAssistantError):
                    await task
                assert closed.is_set()
                assert voice._start_future is None and not voice.is_streaming_audio
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_wake_word_abort_does_not_hang_on_blocked_stop_write(cancel: bool) -> None:
    async def run() -> None:
        voice = VoiceAssistant(wake_word_audio=True)
        stopping = asyncio.Event()

        class Writer:
            closed = False

            def close(self) -> None:
                self.closed = True

        class Client:
            writer = Writer()

            async def write_message(self, message: Message) -> None:
                if isinstance(message, VoiceAssistantRequest) and not message.start:
                    stopping.set()
                    await asyncio.Event().wait()

        backend = Client()
        client = cast(NativeApiConnection, backend)
        await voice.handle_api_message(client, SubscribeVoiceAssistantRequest(subscribe=True, flags=8))
        start = asyncio.create_task(voice.start(wake_word=VoiceAssistantWakeWordAudio.from_dict({
            "wake_word_id": "test", "audio_bytes": 4,
        }), timeout=3 if cancel else 0.01))
        try:
            await voice.wait_until_streaming_audio(2)
            if cancel:
                start.cancel()
            await asyncio.wait_for(stopping.wait(), 2)
            await wait_for(start.done)
            with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
                await start
            assert backend.writer.closed
            assert voice._start_future is None and not voice.is_streaming_audio
        finally:
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)

    asyncio.run(run())
