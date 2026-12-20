"""Device-initiated connections interoperating with the official client."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aioesphomeapi import APIClient, ReconnectLogic
from aioesphomeapi.core import APIConnectionError
from aioesphomeapi.api_pb2 import (
    HelloRequest, HelloResponse, SubscribeVoiceAssistantRequest, VoiceAssistantEventResponse,
)
from aioesphomeapi.model import SerialProxyStatus, SwitchInfo, SwitchState
from aioesphomeapi.outgoing_connection import OutgoingConnectionServer
from noise.connection import NoiseConnection

from aioesphomeserver import (
    Device, NativeApiServer, OutgoingConnection, SwitchEntity, SerialProxy, VoiceAssistant,
    VoiceAssistantEventType, ZWaveProxy,
)
from aioesphomeserver.native_api_server import NativeApiConnection, NOISE_PROTOCOL_NAME
from aioesphomeserver.outgoing_connection import _OutgoingConnectionManager

KEY = bytes(range(32))
MAC = "02:00:00:00:60:54"


async def wait_for(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.001)


@contextmanager
def listener() -> Iterator[socket.socket]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        sock.setblocking(False)
        yield sock


@asynccontextmanager
async def running_api(
    device: Device, *, max_connections: int = 6
) -> AsyncIterator[tuple[NativeApiServer, asyncio.Task[None]]]:
    server = NativeApiServer(name="_api", host="127.0.0.1", port=0,
                             max_connections=max_connections)
    device.add_entity(server)
    task = asyncio.create_task(server.run())
    try:
        await asyncio.wait_for(server.wait_started(), 3)
        yield server, task
    finally:
        await server.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def inbound(server: NativeApiServer, *, target: bool = False) -> APIClient:
    assert server.bound_port is not None
    client = APIClient("127.0.0.1", server.bound_port,
                       noise_psk=server.attached_device.encryption_key,
                       outgoing_connection_target=target)
    await client.connect()
    return client


async def adopt(sock: socket.socket, device: Device, *, target: bool = True,
                wrong_key: bool = False) -> APIClient:
    client = APIClient("127.0.0.1", 6053,
                       noise_psk=("Hh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4="
                                  if wrong_key else device.encryption_key),
                       expected_name=device.name,
                       expected_mac=device.mac_address.replace(":", "").lower(),
                       outgoing_connection_target=target)
    client.start_connection_from_socket(sock)
    await client.finish_connection(login=True)
    return client


def test_official_outgoing_listener_and_reconnect_logic_support_existing_entities() -> None:
    async def run() -> None:
        # A bound, non-listening port makes the client's ordinary dial fail
        # locally, leaving the official reconnect logic available for adoption.
        with socket.socket() as unavailable:
            unavailable.bind(("127.0.0.1", 0))
            client = APIClient("127.0.0.1", unavailable.getsockname()[1],
                               noise_psk="AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
                               expected_mac=MAC.replace(":", ""), outgoing_connection_target=True)
            ready = asyncio.Event()

            async def on_connect() -> None:
                ready.set()

            async def on_disconnect(expected: bool) -> None:
                pass

            logic = ReconnectLogic(client=client, on_connect=on_connect,
                                   on_disconnect=on_disconnect, zeroconf_wake=False)
            receiver = OutgoingConnectionServer(host="127.0.0.1", port=0)
            unregister = receiver.register(MAC, logic)
            device = Device("reverse-api", mac_address=MAC, encryption_key=KEY,
                            outgoing_connection=OutgoingConnection(
                                host="127.0.0.1", port=receiver.port, delay=0))
            relay = SwitchEntity(name="Relay")
            device.add_entity(relay)
            try:
                await logic.start()
                async with running_api(device) as (server, _):
                    await asyncio.wait_for(ready.wait(), 3)
                    assert (await client.device_info()).api_outgoing_connection_supported
                    entities, _services = await client.list_entities_services()
                    info = next(entity for entity in entities if isinstance(entity, SwitchInfo))
                    states: list[object] = []
                    client.subscribe_states(states.append)
                    await wait_for(lambda: any(isinstance(s, SwitchState) for s in states))
                    client.switch_command(info.key, True)
                    await wait_for(lambda: any(isinstance(s, SwitchState) and s.state for s in states))
                    old_client = await inbound(server)
                    try:
                        assert (await old_client.device_info()).name == device.name
                        assert len(server._clients) == 2
                    finally:
                        await old_client.disconnect()
            finally:
                unregister()
                receiver.close()
                await logic.stop()
                await client.disconnect(force=True)

    asyncio.run(run())


def test_learns_only_flagged_target_and_dials_configured_port_after_disconnect() -> None:
    async def run() -> None:
        with listener() as sock:
            device = Device("learn-target", encryption_key=KEY,
                            outgoing_connection=OutgoingConnection(port=sock.getsockname()[1], delay=0.02))
            async with running_api(device) as (server, _):
                ordinary = await inbound(server)
                assert server.outgoing_host is None
                await ordinary.disconnect()
                target = await inbound(server, target=True)
                accept = asyncio.create_task(asyncio.get_running_loop().sock_accept(sock))
                try:
                    assert server.outgoing_host == "127.0.0.1"
                    await asyncio.sleep(0.06)
                    assert not accept.done()
                    await target.disconnect()
                    conn, _addr = await asyncio.wait_for(accept, 3)
                    adopted = await adopt(conn, device)
                    try:
                        assert (await adopted.device_info()).name == device.name
                        assert any(c.outgoing for c in server._clients)
                    finally:
                        await adopted.disconnect()
                finally:
                    accept.cancel()
                    await asyncio.gather(accept, return_exceptions=True)
                    await target.disconnect(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("at_limit", [False, True])
def test_unflagged_inbound_does_not_suppress_dialing_unless_at_limit(at_limit: bool) -> None:
    async def run() -> None:
        with listener() as sock, patch("aioesphomeserver.outgoing_connection.PRECONDITION_RETRY", 0.01):
            device = Device("unflagged", encryption_key=KEY,
                            outgoing_connection=OutgoingConnection(
                                host="127.0.0.1", port=sock.getsockname()[1], delay=0.03))
            async with running_api(device, max_connections=1 if at_limit else 6) as (server, _):
                ordinary = await inbound(server)
                accept = asyncio.create_task(asyncio.get_running_loop().sock_accept(sock))
                try:
                    if at_limit:
                        await asyncio.sleep(0.06)
                        assert not accept.done()
                        await ordinary.disconnect()
                    conn, _addr = await asyncio.wait_for(accept, 3)
                    # Older clients need not know about the new Hello flag.
                    client = await adopt(conn, device, target=False)
                    try:
                        assert (await client.device_info()).name == device.name
                        again = asyncio.create_task(asyncio.get_running_loop().sock_accept(sock))
                        try:
                            await asyncio.sleep(0.07)
                            assert not again.done()
                        finally:
                            again.cancel()
                            await asyncio.gather(again, return_exceptions=True)
                    finally:
                        await client.disconnect()
                finally:
                    accept.cancel()
                    await asyncio.gather(accept, return_exceptions=True)
                    await ordinary.disconnect(force=True)

    asyncio.run(run())


def test_wrong_key_is_rejected_and_device_retries_then_reconnects() -> None:
    async def run() -> None:
        with (listener() as sock,
              patch("aioesphomeserver.outgoing_connection.BACKOFF_MIN", 0.01),
              patch("aioesphomeserver.outgoing_connection.BACKOFF_MAX", 0.02)):
            device = Device("retry", encryption_key=KEY,
                            outgoing_connection=OutgoingConnection(
                                host="127.0.0.1", port=sock.getsockname()[1], delay=0.01))
            async with running_api(device) as (server, _):
                loop = asyncio.get_running_loop()
                conn, _ = await asyncio.wait_for(loop.sock_accept(sock), 3)
                with pytest.raises(APIConnectionError):
                    await adopt(conn, device, wrong_key=True)
                for _attempt in range(2):
                    conn, _ = await asyncio.wait_for(loop.sock_accept(sock), 3)
                    client = await adopt(conn, device)
                    try:
                        assert (await client.device_info()).name == device.name
                        assert len(server._clients) == 1
                    finally:
                        await client.disconnect()

    asyncio.run(run())


def test_inbound_target_cancels_pending_dial_without_stopping_server() -> None:
    async def run() -> None:
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def blocked(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            raise AssertionError("unreachable")

        device = Device("race", encryption_key=KEY,
                        outgoing_connection=OutgoingConnection(host="127.0.0.2", delay=0))
        with patch("aioesphomeserver.outgoing_connection.asyncio.open_connection", blocked):
            async with running_api(device) as (server, task):
                await asyncio.wait_for(started.wait(), 3)
                target = await inbound(server, target=True)
                try:
                    await asyncio.wait_for(cancelled.wait(), 3)
                    assert server.outgoing_host == "127.0.0.2"  # Explicit host wins.
                    assert not task.done()
                    assert (await target.device_info()).api_outgoing_connection_supported
                finally:
                    await target.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("cancel_run", [False, True])
@pytest.mark.parametrize("phase", ["waiting", "dialing", "handshake", "ready"])
def test_stop_releases_outgoing_resources(phase: str, cancel_run: bool) -> None:
    async def run() -> None:
        started = asyncio.Event()

        async def blocked(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        with listener() as sock:
            device = Device("stop", encryption_key=KEY,
                            outgoing_connection=OutgoingConnection(
                                host="127.0.0.1", port=sock.getsockname()[1],
                                delay=60 if phase == "waiting" else 0))
            async with running_api(device) as (server, task):
                outgoing_task = server._outgoing_task
                client = None
                conn = None
                try:
                    if phase == "dialing":
                        with patch("aioesphomeserver.outgoing_connection.asyncio.open_connection", blocked):
                            await asyncio.wait_for(started.wait(), 3)
                            if cancel_run:
                                task.cancel()
                                await asyncio.gather(task, return_exceptions=True)
                            else:
                                await asyncio.wait_for(server.stop(), 3)
                    else:
                        if phase in ("handshake", "ready"):
                            conn, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                            if phase == "ready":
                                client = await adopt(conn, device)
                            await wait_for(lambda: bool(server._clients))
                        if cancel_run:
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                        else:
                            await asyncio.wait_for(server.stop(), 3)
                    assert outgoing_task is not None and outgoing_task.done()
                    assert not server._clients and not server._client_tasks
                    assert server.server is None
                    assert server._outgoing_manager is not None
                    assert server._outgoing_manager._connect_task is None
                finally:
                    if client is not None:
                        await client.disconnect(force=True)
                    if conn is not None:
                        conn.close()

    asyncio.run(run())


def test_cancelled_dial_closes_writer_returned_at_cancellation_boundary() -> None:
    async def run() -> None:
        writer = Mock(spec=asyncio.StreamWriter)
        device = Device("cancel-boundary", encryption_key=KEY,
                        outgoing_connection=OutgoingConnection(host="127.0.0.1", delay=0))
        server = NativeApiServer(name="_api")
        device.add_entity(server)
        manager = _OutgoingConnectionManager(server, cast(OutgoingConnection, device.outgoing_connection))
        task = asyncio.create_task(manager.run())

        async def completed(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            asyncio.get_running_loop().call_soon(task.cancel)
            return asyncio.StreamReader(), writer

        with patch("aioesphomeserver.outgoing_connection.asyncio.open_connection", completed):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        writer.close.assert_called_once()

    asyncio.run(run())


def test_connection_stop_reaps_already_closing_transport() -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        transport = Mock(spec=asyncio.Transport)
        transport.is_closing.return_value = False
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        connection = NativeApiConnection(NativeApiServer(name="_api"), reader, writer)
        # A broadcast may initiate closing without waiting while start() is
        # still reading. Its final stop must reap the close error afterwards.
        await connection.stop(wait_closed=False)
        transport.is_closing.return_value = True
        protocol.connection_lost(ConnectionResetError("peer reset"))
        await connection.stop()
        # Reap the error before GC can finalize the future and protocol in a
        # different order on the free-threaded Windows interpreter.
        close_waiter = getattr(protocol, "_closed")
        assert not getattr(close_waiter, "_log_traceback")

    asyncio.run(run())


@pytest.mark.parametrize("winner", ["target", "last_slot", "key_removed"])
def test_inbound_state_is_rechecked_after_tcp_dial_completes(winner: str) -> None:
    async def run() -> None:
        connected, release = asyncio.Event(), asyncio.Event()
        original_open = asyncio.open_connection

        async def delayed(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            streams = await original_open(host, port)
            connected.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Simulate a connect completing at the same instant that an
                # incoming target cancels it; a writer still needs disposing.
                pass
            return streams

        with listener() as sock:
            device = Device("handoff-race", encryption_key=KEY,
                            outgoing_connection=OutgoingConnection(
                                host="127.0.0.1", port=sock.getsockname()[1], delay=0))
            with patch("aioesphomeserver.outgoing_connection.asyncio.open_connection", delayed):
                async with running_api(device, max_connections=1) as (server, _):
                    await asyncio.wait_for(connected.wait(), 3)
                    conn, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                    client = None
                    try:
                        if winner == "key_removed":
                            device.encryption_key_bytes = None
                        else:
                            client = await inbound(server, target=winner == "target")
                        release.set()
                        assert await asyncio.wait_for(asyncio.get_running_loop().sock_recv(conn, 1), 3) == b""
                        assert all(not c.outgoing for c in server._clients)
                    finally:
                        release.set()
                        conn.close()
                        if client is not None:
                            await client.disconnect(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("verified", [False, True])
def test_only_noise_verified_hello_can_learn_target(verified: bool) -> None:
    async def run() -> None:
        device = Device("verified", encryption_key=KEY, outgoing_connection=OutgoingConnection())
        server = NativeApiServer(name="_api")
        device.add_entity(server)
        manager = _OutgoingConnectionManager(server, cast(OutgoingConnection, device.outgoing_connection))
        server._outgoing_manager = manager
        writer = Mock(spec=asyncio.StreamWriter)
        writer.get_extra_info.return_value = ("fe80::1234", 50000, 0, 17)
        connection = NativeApiConnection(server, asyncio.StreamReader(), writer)
        if verified:
            connection._noise = NoiseConnection.from_name(NOISE_PROTOCOL_NAME)
        with patch.object(connection, "write_message", new_callable=AsyncMock) as write:
            await connection.handle_message(HelloRequest(outgoing_connection_target=True))
            assert write.await_args is not None
            assert isinstance(write.await_args.args[0], HelloResponse)
        assert connection.outgoing_connection_target is verified
        assert server.outgoing_host == ("fe80::1234%17" if verified else None)

    asyncio.run(run())


def test_outgoing_example_with_official_client() -> None:
    from examples.outgoing_connection import build_device

    async def run() -> None:
        with listener() as sock:
            device = build_device(KEY, "127.0.0.1", port=sock.getsockname()[1], delay=0)
            async with running_api(device):
                conn, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                client = await adopt(conn, device)
                try:
                    info = await client.device_info()
                    assert info.api_outgoing_connection_supported
                    entities, _ = await client.list_entities_services()
                    assert any(isinstance(entity, SwitchInfo) for entity in entities)
                finally:
                    await client.disconnect()

    asyncio.run(run())


def test_restart_retains_learned_target_and_does_not_close_new_listener() -> None:
    async def run() -> None:
        device = Device("restart", encryption_key=KEY, outgoing_connection=OutgoingConnection())
        async with running_api(device) as (server, _old_task):
            client = await inbound(server, target=True)
            await client.disconnect()
            old_listener = server.server
            restarted = asyncio.create_task(server.restart())
            try:
                await wait_for(lambda: server.server is not None and server.server is not old_listener
                               and server.bound_port is not None)
                assert server.outgoing_host == "127.0.0.1"
                client = await inbound(server)
                try:
                    assert (await client.device_info()).name == device.name
                    assert not restarted.done()
                finally:
                    await client.disconnect()
            finally:
                await server.stop()
                restarted.cancel()
                await asyncio.gather(restarted, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["refused", "timeout"])
def test_tcp_failures_retry_without_stopping_api(failure: str) -> None:
    async def run() -> None:
        original_open = asyncio.open_connection
        attempts = 0

        async def failing_once(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                if failure == "refused":
                    raise ConnectionRefusedError
                await asyncio.Event().wait()
            return await original_open(host, port)

        with (listener() as sock,
              patch("aioesphomeserver.outgoing_connection.CONNECT_TIMEOUT", 0.02),
              patch("aioesphomeserver.outgoing_connection.BACKOFF_MIN", 0.01),
              patch("aioesphomeserver.outgoing_connection.asyncio.open_connection", failing_once)):
            device = Device("tcp-retry", encryption_key=KEY, outgoing_connection=OutgoingConnection(
                host="127.0.0.1", port=sock.getsockname()[1], delay=0))
            async with running_api(device) as (_server, task):
                conn, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                client = await adopt(conn, device)
                try:
                    assert attempts == 2
                    assert not task.done()
                    assert (await client.device_info()).name == device.name
                finally:
                    await client.disconnect()

    asyncio.run(run())


def test_deep_sleep_device_dials_without_boot_delay() -> None:
    async def run() -> None:
        with listener() as sock:
            device = Device("deep-sleep", has_deep_sleep=True, encryption_key=KEY,
                            outgoing_connection=OutgoingConnection(
                                host="127.0.0.1", port=sock.getsockname()[1], delay=60))
            async with running_api(device):
                conn, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                client = await adopt(conn, device)
                try:
                    assert (await client.device_info()).has_deep_sleep
                finally:
                    await client.disconnect()

    asyncio.run(run())


def test_ipv6_outgoing_connection() -> None:
    async def run() -> None:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("::1", 0))
            except OSError:
                pytest.skip("IPv6 loopback is unavailable")
            sock.listen()
            sock.setblocking(False)
            device = Device("ipv6", encryption_key=KEY, outgoing_connection=OutgoingConnection(
                host="::1", port=sock.getsockname()[1], delay=0))
            async with running_api(device):
                conn, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                client = await adopt(conn, device)
                try:
                    assert (await client.device_info()).name == device.name
                finally:
                    await client.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("key", [None, bytes(32)])
def test_outgoing_requires_real_noise_key(key: bytes | None) -> None:
    with pytest.raises(ValueError, match="non-zero encryption_key"):
        Device("key", encryption_key=key, outgoing_connection=OutgoingConnection())


def test_legacy_boolean_and_default_capabilities() -> None:
    async def run() -> None:
        assert not (await Device("old").build_device_info_response()).api_outgoing_connection_supported
        device = Device("flag", encryption_key=KEY, api_outgoing_connection_supported=True)
        assert device.outgoing_connection == OutgoingConnection()
        assert (await device.build_device_info_response()).api_outgoing_connection_supported

    asyncio.run(run())


def test_new_ha_target_declaration_still_connects_to_inbound_only_device() -> None:
    async def run() -> None:
        device = Device("inbound-only", encryption_key=KEY)
        async with running_api(device) as (server, _):
            client = await inbound(server, target=True)
            try:
                assert not (await client.device_info()).api_outgoing_connection_supported
                assert not any(c.outgoing_connection_target for c in server._clients)
            finally:
                await client.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("config", [
    {"host": "homeassistant.local"}, {"port": 0}, {"port": 65536},
    {"delay": -1}, {"delay": float("inf")}, {"delay": float("nan")},
])
def test_invalid_outgoing_settings(config: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        OutgoingConnection(**config)  # type: ignore[arg-type]


@pytest.mark.parametrize("failure", ["cleanup_error", "cleanup_cancel", "dispatch_cancel", "close_error"])
def test_outgoing_session_failure_does_not_stop_listener_or_redial(failure: str) -> None:
    async def run() -> None:
        cleanup_reached = asyncio.Event()
        failed = asyncio.Event()

        async def cancelled_operation() -> None:
            child = asyncio.create_task(asyncio.sleep(0))
            child.cancel()
            await child

        class Voice(VoiceAssistant):
            async def on_client_subscription(self, subscribed: bool, flags: int) -> None:
                if not subscribed and failure.startswith("cleanup") and not failed.is_set():
                    failed.set()
                    if failure == "cleanup_cancel":
                        await cancelled_operation()
                    raise RuntimeError("backend cleanup failed")

            async def on_event(self, event_type: VoiceAssistantEventType, data: dict[str, str]) -> None:
                if failure == "dispatch_cancel" and not failed.is_set():
                    failed.set()
                    await cancelled_operation()

        class Serial(SerialProxy):
            async def on_api_client_disconnected(self, client: NativeApiConnection) -> None:
                cleanup_reached.set()
                await super().on_api_client_disconnected(client)

        with (listener() as sock,
              patch("aioesphomeserver.outgoing_connection.BACKOFF_MIN", 0.01)):
            voice = Voice()
            device = Device("session-failure", encryption_key=KEY, voice_assistant=voice,
                            serial_proxies=[Serial("serial")],
                            outgoing_connection=OutgoingConnection(
                                host="127.0.0.1", port=sock.getsockname()[1], delay=0.01))
            async with running_api(device) as (server, run_task):
                original_listener = server.server
                conn, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                client = await adopt(conn, device)
                try:
                    client._get_connection().send_message(SubscribeVoiceAssistantRequest(subscribe=True))
                    await voice.wait_until_subscribed(2)
                    owner = next(c for c in server._clients if c.outgoing)
                    if failure == "dispatch_cancel":
                        client._get_connection().send_message(VoiceAssistantEventResponse(event_type=1))
                    elif failure == "close_error":
                        original_close = owner._wait_writer_closed

                        async def close_error() -> None:
                            await original_close()
                            failed.set()
                            raise OSError("transport close failed")

                        owner._wait_writer_closed = close_error  # type: ignore[method-assign]
                        await client.disconnect(force=True)
                    else:
                        await client.disconnect(force=True)
                    await asyncio.wait_for(failed.wait(), 3)
                    await asyncio.wait_for(cleanup_reached.wait(), 1)
                    assert server.server is original_listener and not run_task.done()
                    # The inbound listener and the outgoing manager must both survive.
                    ordinary = await asyncio.wait_for(inbound(server), 3)
                    try:
                        assert (await ordinary.device_info()).name == device.name
                    finally:
                        await ordinary.disconnect()
                    again, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                    resumed = await adopt(again, device)
                    try:
                        assert (await resumed.device_info()).name == device.name
                        assert len(server._client_tasks) == 1
                    finally:
                        await resumed.disconnect()
                finally:
                    await client.disconnect(force=True)

    asyncio.run(run())



def test_cancelled_dial_consumes_transport_close_error() -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        transport = Mock(spec=asyncio.Transport)
        transport.is_closing.return_value = True
        transport.close.side_effect = lambda: protocol.connection_lost(ConnectionResetError("peer reset"))
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        device = Device("dial-close-error", encryption_key=KEY,
                        outgoing_connection=OutgoingConnection(host="127.0.0.1", delay=0))
        server = NativeApiServer(name="_api")
        device.add_entity(server)
        manager = _OutgoingConnectionManager(server, cast(OutgoingConnection, device.outgoing_connection))

        async def completed(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            loop.call_soon(task.cancel)
            return reader, writer

        with patch("aioesphomeserver.outgoing_connection.asyncio.open_connection", completed):
            task = asyncio.create_task(manager.run())
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        closed = getattr(protocol, "_closed")
        try:
            assert closed.done() and not getattr(closed, "_log_traceback")
        finally:
            # Consume the failure even when testing the unfixed implementation.
            if closed.done():
                closed.exception()

    asyncio.run(run())


@pytest.mark.parametrize("outgoing", [False, True], ids=["inbound", "outgoing"])
@pytest.mark.parametrize("action", ["stop", "cancel_run", "restart"])
def test_shutdown_during_backend_cleanup_releases_proxies(action: str, outgoing: bool) -> None:
    async def run() -> None:
        cleaning = asyncio.Event()
        cleanup_order: list[str] = []

        class Voice(VoiceAssistant):
            async def on_client_subscription(self, subscribed: bool, flags: int) -> None:
                if not subscribed:
                    cleaning.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cleanup_order.append("voice")

        class Serial(SerialProxy):
            opened = False

            async def on_subscribe(self) -> None:
                self.opened = True

            async def on_unsubscribe(self) -> None:
                self.opened = False
                cleanup_order.append("serial")

        class ZWave(ZWaveProxy):
            opened = False

            async def on_subscribe(self) -> None:
                self.opened = True

            async def on_unsubscribe(self) -> None:
                self.opened = False
                cleanup_order.append("zwave")

        with listener() as sock:
            voice, serial, zwave = Voice(), Serial("memory"), ZWave()
            config = OutgoingConnection(host="127.0.0.1", port=sock.getsockname()[1], delay=0)
            device = Device("cleanup-shutdown", encryption_key=KEY, voice_assistant=voice,
                            serial_proxies=[serial], zwave_proxy=zwave,
                            outgoing_connection=config if outgoing else None)
            async with running_api(device) as (server, run_task):
                async def connect() -> APIClient:
                    if outgoing:
                        conn, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(sock), 3)
                        return await adopt(conn, device)
                    return await inbound(server)

                async def subscribe_proxies(client: APIClient) -> None:
                    result = await client.serial_proxy_subscribe_await_response(0)
                    assert result is not None and result.status == SerialProxyStatus.OK
                    client.zwave_proxy_subscribe()
                    await wait_for(lambda: zwave.owner is not None)
                    assert serial.opened and zwave.opened

                client = await connect()
                restarted = None
                try:
                    client._get_connection().send_message(SubscribeVoiceAssistantRequest(subscribe=True))
                    await voice.wait_until_subscribed(2)
                    await subscribe_proxies(client)
                    session_task, = server._client_tasks
                    old_listener = server.server
                    await client.disconnect(force=True)
                    await asyncio.wait_for(cleaning.wait(), 3)

                    if action == "restart":
                        restarted = asyncio.create_task(server.restart())
                        await wait_for(lambda: server.server is not None and server.server is not old_listener
                                       and server.bound_port is not None)
                    elif action == "cancel_run":
                        run_task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await asyncio.wait_for(run_task, 3)
                    else:
                        await asyncio.wait_for(server.stop(), 3)

                    assert session_task.cancelled()
                    assert cleanup_order == ["voice", "serial", "zwave"]
                    assert serial.owner is None and not serial.opened
                    assert zwave.owner is None and not zwave.opened

                    if restarted is None:
                        restarted = asyncio.create_task(server.run())
                    await asyncio.wait_for(server.wait_started(), 3)
                    resumed = await connect()
                    try:
                        # The same server/device can reopen both proxies after
                        # shutdown; no stale owner may return PORT_IN_USE.
                        await subscribe_proxies(resumed)
                    finally:
                        await resumed.disconnect()
                finally:
                    await client.disconnect(force=True)
                    await server.stop()
                    if restarted is not None:
                        restarted.cancel()
                        await asyncio.gather(restarted, return_exceptions=True)

    asyncio.run(run())


def test_connection_cancel_preserves_original_error_through_backend_cancellation() -> None:
    class Voice(VoiceAssistant):
        async def on_client_subscription(self, subscribed: bool, flags: int) -> None:
            if not subscribed:
                child = asyncio.create_task(asyncio.sleep(0))
                child.cancel("backend cancellation")
                await child

    async def run() -> None:
        voice, serial = Voice(), SerialProxy("memory")
        device = Device("cancel-original", encryption_key=KEY,
                        voice_assistant=voice, serial_proxies=[serial])
        async with running_api(device) as (server, _):
            client = await inbound(server)
            try:
                client._get_connection().send_message(SubscribeVoiceAssistantRequest(subscribe=True))
                await voice.wait_until_subscribed(2)
                result = await client.serial_proxy_subscribe_await_response(0)
                assert result is not None and result.status == SerialProxyStatus.OK
                session_task, = server._client_tasks
                session_task.cancel("connection shutdown")
                with pytest.raises(asyncio.CancelledError) as cancelled:
                    await asyncio.wait_for(session_task, 3)
                assert cancelled.value.args == ("connection shutdown",)
                assert serial.owner is None
                assert not server._clients and not server._client_tasks
            finally:
                await client.disconnect(force=True)

    asyncio.run(run())
