from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from aioesphomeapi.api_pb2 import AuthenticationRequest  # type: ignore
from aioesphomeapi.api_pb2 import AuthenticationResponse  # type: ignore
from aioesphomeapi.api_pb2 import DeviceInfoRequest  # type: ignore
from aioesphomeapi.api_pb2 import CrashReportRequest
from aioesphomeapi.api_pb2 import DeviceWizardRequest, WizardInputSetRequest
from aioesphomeapi.api_pb2 import SendspinPairingTokenRequest, SendspinPairingTokenResponse
from aioesphomeapi.api_pb2 import GetYamlRequest
from aioesphomeapi.api_pb2 import DisconnectRequest  # type: ignore
from aioesphomeapi.api_pb2 import DisconnectResponse  # type: ignore
from aioesphomeapi.api_pb2 import GetTimeRequest  # type: ignore
from aioesphomeapi.api_pb2 import GetTimeResponse  # type: ignore
from aioesphomeapi.api_pb2 import HelloRequest  # type: ignore
from aioesphomeapi.api_pb2 import HelloResponse  # type: ignore
from aioesphomeapi.api_pb2 import InfraredRFTransmitCompleteResponse  # type: ignore
from aioesphomeapi.api_pb2 import InfraredRFTransmitRawTimingsRequest  # type: ignore
from aioesphomeapi.api_pb2 import HomeassistantActionRequest  # type: ignore
from aioesphomeapi.api_pb2 import HomeassistantActionResponse  # type: ignore
from aioesphomeapi.api_pb2 import HomeAssistantStateResponse  # type: ignore
from aioesphomeapi.api_pb2 import SubscribeHomeAssistantStateResponse  # type: ignore
from aioesphomeapi.api_pb2 import NoiseEncryptionSetKeyRequest  # type: ignore
from aioesphomeapi.api_pb2 import NoiseEncryptionSetKeyResponse  # type: ignore
from aioesphomeapi.api_pb2 import ListEntitiesDoneResponse  # type: ignore
from aioesphomeapi.api_pb2 import ExecuteServiceRequest  # type: ignore
from aioesphomeapi.api_pb2 import ListEntitiesRequest  # type: ignore
from aioesphomeapi.api_pb2 import PingRequest  # type: ignore
from aioesphomeapi.api_pb2 import PingResponse  # type: ignore
from aioesphomeapi.api_pb2 import SubscribeHomeassistantServicesRequest  # type: ignore
from aioesphomeapi.api_pb2 import SubscribeHomeAssistantStatesRequest  # type: ignore
from aioesphomeapi.api_pb2 import SubscribeLogsRequest  # type: ignore
from aioesphomeapi.api_pb2 import SubscribeLogsResponse  # type: ignore
from aioesphomeapi.api_pb2 import SubscribeStatesRequest  # type: ignore
from aioesphomeapi.api_pb2 import UpdateCheckRequest, UpdateCheckResultRequest, UpdateCommandRequest
from aioesphomeapi.api_pb2 import SubscribeSerialProxyIdentityRequest  # type: ignore
from aioesphomeapi.api_pb2 import SerialProxyConfigureRequest  # type: ignore
from aioesphomeapi.api_pb2 import SerialProxyGetModemPinsRequest  # type: ignore
from aioesphomeapi.api_pb2 import SerialProxyGetModemPinsResponse  # type: ignore
from aioesphomeapi.api_pb2 import SerialProxyRequest  # type: ignore
from aioesphomeapi.api_pb2 import SerialProxyRequestResponse  # type: ignore
from aioesphomeapi.api_pb2 import SerialProxySetModeRequest  # type: ignore
from aioesphomeapi.api_pb2 import SerialProxySetModemPinsRequest  # type: ignore
from aioesphomeapi.api_pb2 import SerialProxyWriteRequest  # type: ignore
from aioesphomeapi.api_pb2 import ZWaveProxyFrame  # type: ignore
from aioesphomeapi.api_pb2 import ZWaveProxyRequest  # type: ignore
from aioesphomeapi.model import (
    ClientFeature, SerialProxyRequestType, SerialProxyStatus, SendspinFeature,
    SendspinPairingTokenStatus, UpdateCommand,
)
from aioesphomeapi.core import MESSAGE_TYPE_TO_PROTO
from noise.connection import NoiseConnection
from noise.exceptions import NoiseInvalidMessage

from aioesphomeserver.basic_entity import BasicEntity
from aioesphomeserver.device_capabilities import DeviceCapabilitiesRequest
from aioesphomeserver.outgoing_connection import _OutgoingConnectionManager
from aioesphomeserver.update import UpdateEntity

if TYPE_CHECKING:
    from asyncio import StreamReader, StreamWriter

    from google.protobuf.message import Message

    from aioesphomeserver.device import Device

API_VERSION_MAJOR = 1
API_VERSION_MINOR = 21
# ESPHome's native API uses a uint16 length on the wire.  Keep the plaintext
# path aligned with the Noise path and the official Python client.
MAX_MESSAGE_SIZE = 65535
MAX_NOISE_FRAME_SIZE = 65535
MAX_NOISE_PAYLOAD_SIZE = MAX_NOISE_FRAME_SIZE - 4 - 16  # type/length and authentication tag
NOISE_HANDSHAKE_TIMEOUT = 10
CLIENT_HELLO_TIMEOUT = 60
UPDATE_CHECK_TIMEOUT = 60.0
HOMEASSISTANT_ACTION_TIMEOUT = 30.0
DEFAULT_MAX_CONNECTIONS = 6
MAX_PENDING_SETUP_REQUESTS = 64
MAX_PENDING_MESSAGES = 64
NOISE_PROTOCOL_NAME = b"Noise_NNpsk0_25519_ChaChaPoly_SHA256"
NOISE_PROLOGUE = b"NoiseAPIInit"
PROTO_TO_MESSAGE_TYPE = {
    proto: type_id for type_id, proto in MESSAGE_TYPE_TO_PROTO.items()
}

logger = logging.getLogger(__name__)


class NativeApiProtocolError(Exception):
    """Raised when a client sends an invalid native API frame."""


def _varuint_to_bytes(value: int) -> bytes:
    """Encode a non-negative integer using protobuf varuint encoding."""
    if value < 0:
        raise ValueError("varuint cannot encode a negative value")

    result = bytearray()
    while value > 0x7F:
        result.append((value & 0x7F) | 0x80)
        value >>= 7
    result.append(value)
    return bytes(result)


class NativeApiConnection:
    """One plaintext or Noise-encrypted ESPHome native API connection."""

    def __init__(
        self,
        server: "NativeApiServer",
        reader: "StreamReader",
        writer: "StreamWriter",
        *,
        outgoing: bool = False,
    ) -> None:
        self.server = server
        self.reader = reader
        self.writer = writer
        self.subscribe_to_logs = False
        self.log_level = 0
        self.client_info = ""
        self.client_api_version = (0, 0)
        self.client_features = 0
        self.disconnect_reason = 0
        self._last_rx = 0.0
        self._keepalive_timer: asyncio.TimerHandle | None = None
        self._ping_task: asyncio.Task[None] | None = None
        self._update_checks: dict[
            int, tuple[UpdateCheckRequest, asyncio.Future[UpdateCheckResultRequest | None]]
        ] = {}
        self.outgoing = outgoing
        self.outgoing_connection_target = False
        self.hello_received = False
        self.subscribe_to_states = False
        self.subscribe_to_homeassistant_services = False
        self.subscribe_to_homeassistant_states = False
        self.running = True
        self._write_lock = asyncio.Lock()
        self._noise: NoiseConnection | None = None
        self._service_tasks: set[asyncio.Task[None]] = set()
        self._yaml_task: asyncio.Task[None] | None = None
        self._setup_task: asyncio.Task[None] | None = None
        self._setup_queue: deque[Message] = deque()
        self._dispatch_task: asyncio.Task[None] | None = None
        self._pending_messages: deque[Message] = deque()

    async def _dispatch_messages(self) -> None:
        """Run business callbacks in wire order while the reader services keepalive."""
        while self.running and self._pending_messages and not self.writer.is_closing():
            await self.handle_message(self._pending_messages.popleft())

    async def _dispatch_or_queue(self, message: Message) -> None:
        # Control messages and replies to outstanding requests must not wait for
        # a backend that might itself be awaiting the reply.
        if type(message) in (
            PingRequest, PingResponse, DisconnectRequest,
            HomeassistantActionResponse, UpdateCheckResultRequest,
        ):
            await self.handle_message(message)
            return
        if len(self._pending_messages) >= MAX_PENDING_MESSAGES:
            raise NativeApiProtocolError("too many pending native API messages")
        self._pending_messages.append(message)
        if self._dispatch_task is None or self._dispatch_task.done():
            self._dispatch_task = asyncio.create_task(self._dispatch_messages())
            self._dispatch_task.add_done_callback(self._worker_finished)
        # A buffered read may complete synchronously. Give the worker a turn
        # so a burst of small, fast commands cannot starve it and fill the queue.
        await asyncio.sleep(0)

    def queue_setup_request(self, message: Message) -> None:
        """Order backend setup and dependent subscriptions without blocking Ping."""
        if len(self._setup_queue) >= MAX_PENDING_SETUP_REQUESTS:
            raise NativeApiProtocolError("too many pending setup requests")
        self._setup_queue.append(message)
        if self._setup_task is None or self._setup_task.done():
            self._setup_task = asyncio.create_task(self._run_setup_requests())
            self._setup_task.add_done_callback(self._worker_finished)

    async def _run_setup_requests(self) -> None:
        while self.running and self._setup_queue:
            await self.server.handle_client_request(self, self._setup_queue.popleft())

    def _worker_finished(self, task: asyncio.Task[None]) -> None:
        if self._setup_task is task:
            self._setup_task = None
        if self._dispatch_task is task:
            self._dispatch_task = None
        # stop() marks the connection stopped before cancelling the worker.
        # Cancellation while still running can come from an awaited backend
        # task. Close so pending requests cannot silently stall or be skipped.
        failed = self.running if task.cancelled() else task.exception() is not None
        if failed:
            # Backend errors may contain credentials; only report the failure.
            logger.debug("Native API request worker failed")
            self.writer.close()

    async def start(self) -> None:
        try:
            device = self.server.attached_device
            if device.encryption_key_bytes is not None:
                async with asyncio.timeout(NOISE_HANDSHAKE_TIMEOUT):
                    await self._perform_noise_handshake(
                        device.encryption_key_bytes
                    )
            async with asyncio.timeout(CLIENT_HELLO_TIMEOUT):
                while self.running:
                    message = await self.read_next_message()
                    if message is None:
                        continue
                    if type(message) is not HelloRequest:
                        raise NativeApiProtocolError("expected native API HelloRequest")
                    await self.handle_message(message)
                    break
            loop = asyncio.get_running_loop()
            self._last_rx = loop.time()
            interval = device.keepalive_interval
            self._keepalive_timer = loop.call_later(interval, self._check_idle, interval)
            while self.running:
                message = await self.read_next_message()
                if message is not None:
                    self._last_rx = loop.time()
                    if self._ping_task is not None and self._keepalive_timer is not None:
                        self._keepalive_timer.cancel()
                        self._keepalive_timer = loop.call_later(interval, self._check_idle, interval)
                        if self._ping_task.done():
                            self._ping_task = None
                    await self._dispatch_or_queue(message)
        except (
            asyncio.IncompleteReadError,
            ConnectionResetError,
            BrokenPipeError,
            NoiseInvalidMessage,
            NativeApiProtocolError,
            TimeoutError,
        ):
            logger.debug("Native API client disconnected")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Native API connection failed")
        finally:
            await self.stop()

    def _check_idle(self, interval: float) -> None:
        """Probe idle peers without interrupting a partially read frame."""
        if not self.running:
            return
        loop = asyncio.get_running_loop()
        deadline = self._last_rx + interval
        now = loop.time()
        if now < deadline:
            self._keepalive_timer = loop.call_at(deadline, self._check_idle, interval)
            return
        if self._ping_task is None or self._ping_task.done():
            self._ping_task = asyncio.create_task(self._send_ping())
        self._keepalive_timer = loop.call_later(
            min(1.5 * interval, 300.0), self.writer.transport.abort
        )

    async def _send_ping(self) -> None:
        try:
            await self.write_message(PingRequest())
        except OSError:
            self.writer.transport.abort()

    @property
    def can_check_updates(self) -> bool:
        return bool(
            self.running and self.hello_received
            and self.client_features & ClientFeature.UPDATE_CHECKS
            and self._noise is not None
            and self.server.attached_device.encryption_key_bytes not in (None, bytes(32))
        )

    async def ask_update_check(self, request: UpdateCheckRequest) -> UpdateCheckResultRequest | None:
        """Scope replies to the connection that received the request."""
        # Size includes the encoded UTF-8 fields and the final request ID. Reject
        # before registering a waiter so the usual retry/fallback path runs.
        if not self.can_check_updates or request.ByteSize() > MAX_NOISE_PAYLOAD_SIZE:
            return None
        future: asyncio.Future[UpdateCheckResultRequest | None] = (
            asyncio.get_running_loop().create_future()
        )
        self._update_checks[request.request_id] = (request, future)
        try:
            async with asyncio.timeout(UPDATE_CHECK_TIMEOUT):
                await self.write_message(request)
                return await future
        except OSError:  # Includes timeout. The server can try another client.
            return None
        finally:
            self._update_checks.pop(request.request_id, None)

    async def handle_message(self, message: "Message") -> None:
        await self.server.log(type(message).__name__)

        if type(message) is HelloRequest:
            self.client_info = message.client_info
            self.client_api_version = (message.api_version_major, message.api_version_minor)
            self.client_features = message.client_features
            interval = self.server.attached_device.keepalive_interval
            if message.outgoing_connection_target:
                manager = self.server._outgoing_manager
                if (manager is not None and self._noise is not None
                    and self.server.attached_device.encryption_key_bytes not in (None, bytes(32))
                    and not self.outgoing_connection_target):
                    self.outgoing_connection_target = True
                    manager.on_target_client(self)
            await self.write_message(
                HelloResponse(
                    api_version_major=API_VERSION_MAJOR,
                    api_version_minor=API_VERSION_MINOR,
                    server_info="aioesphomeserver",
                    name=self.server.attached_device.name,
                    keepalive_interval=interval if interval != 60 else 0,
                )
            )
            self.hello_received = True
        elif type(message) is AuthenticationRequest:
            await self.write_message(AuthenticationResponse(invalid_password=False))
        elif type(message) is DisconnectRequest:
            self.disconnect_reason = message.reason
            await self.write_message(DisconnectResponse())
            self.running = False
        elif type(message) is SubscribeLogsRequest:
            self.log_level = message.level
            self.subscribe_to_logs = message.level > 0
            if message.dump_config:
                await self.server.attached_device.dump_config(self)
        elif type(message) is NoiseEncryptionSetKeyRequest:
            await self.server.handle_noise_key_request(self, message)
        elif type(message) is PingRequest:
            await self.write_message(PingResponse())
        elif type(message) is PingResponse:
            return  # Receipt already advanced the idle timer.
        elif type(message) is UpdateCheckResultRequest:
            pending = self._update_checks.get(message.request_id)
            if pending is not None and self.can_check_updates:
                request, future = pending
                if (not future.done() and request.key == message.key
                    and request.device_id == message.device_id):
                    future.set_result(message)
        elif type(message) is GetTimeResponse:
            await self.server.attached_device.handle_time_response(message)
        elif type(message) is SubscribeStatesRequest:
            self.subscribe_to_states = True
            await self.server.send_all_states(self)
        elif type(message) is ExecuteServiceRequest:
            task = asyncio.create_task(self.server.execute_service(self, message))
            self._service_tasks.add(task)
            task.add_done_callback(self._service_tasks.discard)
        elif type(message) is HomeassistantActionResponse:
            self.server.handle_homeassistant_action_response(self, message)
        elif type(message) is HomeAssistantStateResponse:
            await self.server.handle_homeassistant_state_response(message)
        else:
            await self.server.handle_client_request(self, message)

    async def log(self, level: int, message: str) -> None:
        if not self.subscribe_to_logs or level > self.log_level:
            return
        await self.write_message(
            SubscribeLogsResponse(level=level, message=message.encode("utf-8"))
        )

    async def read_next_message(self) -> "Message | None":
        if self._noise is not None:
            return await self._read_noise_message()

        preamble = await self._read_varuint()
        if preamble != 0:
            raise NativeApiProtocolError(f"unsupported native API preamble: {preamble}")

        length = await self._read_varuint()
        if length > MAX_MESSAGE_SIZE:
            raise NativeApiProtocolError(
                f"native API message is too large: {length} bytes"
            )
        message_type = await self._read_varuint()
        payload = await self.reader.readexactly(length)

        message_class = MESSAGE_TYPE_TO_PROTO.get(message_type)
        if message_class is None:
            logger.warning("Ignoring unknown native API message type %s", message_type)
            return None

        message = message_class()
        message.ParseFromString(payload)
        return message

    async def write_message(self, message: "Message | None") -> None:
        if message is None or not self.running:
            return

        message_type = PROTO_TO_MESSAGE_TYPE.get(type(message))
        if message_type is None:
            raise ValueError(
                f"unknown native API protobuf type: {type(message).__name__}"
            )

        payload = message.SerializeToString()
        async with self._write_lock:
            if not self.running:
                return
            if self._noise is None:
                if len(payload) > MAX_MESSAGE_SIZE:
                    raise NativeApiProtocolError(
                        f"native API message is too large: {len(payload)} bytes"
                    )
                frame = b"".join(
                    (
                        b"\0",
                        _varuint_to_bytes(len(payload)),
                        _varuint_to_bytes(message_type),
                        payload,
                    )
                )
            else:
                if len(payload) > MAX_NOISE_PAYLOAD_SIZE:
                    raise ValueError(
                        f"native API message is too large for Noise: {len(payload)} bytes"
                    )
                plaintext = b"".join(
                    (
                        message_type.to_bytes(2, "big"),
                        len(payload).to_bytes(2, "big"),
                        payload,
                    )
                )
                encrypted = self._noise.encrypt(plaintext)
                frame = b"\x01" + len(encrypted).to_bytes(2, "big") + encrypted
            self.writer.write(frame)
            await self.writer.drain()

    async def _perform_noise_handshake(self, psk: bytes) -> None:
        if self.outgoing:
            await self._write_noise_server_hello()
        client_hello = await self._read_noise_frame()
        prologue = NOISE_PROLOGUE + len(client_hello).to_bytes(2, "big") + client_hello

        if not self.outgoing:
            await self._write_noise_server_hello()

        noise = NoiseConnection.from_name(NOISE_PROTOCOL_NAME)
        noise.set_as_responder()
        noise.set_psks(psk)
        noise.set_prologue(prologue)
        noise.start_handshake()

        handshake = await self._read_noise_frame()
        if not handshake or handshake[0] != 0:
            await self._write_noise_rejection("Bad handshake error byte")
            raise NativeApiProtocolError("invalid Noise handshake frame")
        try:
            noise.read_message(handshake[1:])
            response = noise.write_message()
        except Exception as err:
            await self._write_noise_rejection("Handshake MAC failure")
            raise NativeApiProtocolError("Noise handshake failed") from err

        await self._write_noise_frame(b"\0" + response)
        self._noise = noise

    async def _write_noise_server_hello(self) -> None:
        device = self.server.attached_device
        await self._write_noise_frame(b"".join((
            b"\x01", device.name.encode("utf-8"), b"\0",
            device.mac_address.replace(":", "").lower().encode("ascii"), b"\0",
        )))

    async def _read_noise_message(self) -> "Message | None":
        assert self._noise is not None
        decrypted = self._noise.decrypt(await self._read_noise_frame())
        if len(decrypted) < 4:
            raise NativeApiProtocolError("decrypted native API message is too short")
        message_type = int.from_bytes(decrypted[:2], "big")
        payload_length = int.from_bytes(decrypted[2:4], "big")
        payload = decrypted[4:]
        if payload_length != len(payload):
            raise NativeApiProtocolError(
                "decrypted native API message has an invalid length"
            )

        message_class = MESSAGE_TYPE_TO_PROTO.get(message_type)
        if message_class is None:
            logger.warning("Ignoring unknown native API message type %s", message_type)
            return None
        message = message_class()
        message.ParseFromString(payload)
        return message

    async def _read_noise_frame(self) -> bytes:
        header = await self.reader.readexactly(3)
        if header[0] != 1:
            await self._write_noise_rejection("Bad indicator byte")
            raise NativeApiProtocolError(f"unsupported Noise indicator: {header[0]}")
        length = int.from_bytes(header[1:3], "big")
        if length > MAX_NOISE_FRAME_SIZE:
            raise NativeApiProtocolError(f"Noise frame is too large: {length} bytes")
        return await self.reader.readexactly(length)

    async def _write_noise_frame(self, payload: bytes) -> None:
        if len(payload) > MAX_NOISE_FRAME_SIZE:
            raise ValueError(f"Noise frame is too large: {len(payload)} bytes")
        self.writer.write(b"\x01" + len(payload).to_bytes(2, "big") + payload)
        await self.writer.drain()

    async def _write_noise_rejection(self, reason: str) -> None:
        await self._write_noise_frame(b"\x01" + reason.encode("ascii"))

    async def _read_varuint(self) -> int:
        result = 0
        for bit_position in range(0, 28, 7):
            value = (await self.reader.readexactly(1))[0]
            result |= (value & 0x7F) << bit_position
            if not value & 0x80:
                return result
        raise NativeApiProtocolError("invalid native API varuint")

    async def stop(self, *, wait_closed: bool = True) -> None:
        if self._keepalive_timer is not None:
            self._keepalive_timer.cancel()
            self._keepalive_timer = None
        for _, future in self._update_checks.values():
            if not future.done():
                future.set_result(None)
        self._update_checks.clear()
        if not self.running and self.writer.is_closing():
            if wait_closed:
                await self._wait_writer_closed()
            return
        self.running = False
        self._pending_messages.clear()
        if self._dispatch_task is not None:
            if self._dispatch_task is not asyncio.current_task() and not self._dispatch_task.done():
                self._dispatch_task.cancel()
                await asyncio.gather(self._dispatch_task, return_exceptions=True)
            self._dispatch_task = None
        if self._ping_task is not None and not self._ping_task.done():
            self._ping_task.cancel()
            await asyncio.gather(self._ping_task, return_exceptions=True)
            self._ping_task = None
        if self._setup_task is not None:
            if self._setup_task is not asyncio.current_task():
                self._setup_task.cancel()
                await asyncio.gather(self._setup_task, return_exceptions=True)
            self._setup_task = None
        self._setup_queue.clear()
        if self._yaml_task is not None:
            self._yaml_task.cancel()
            await asyncio.gather(self._yaml_task, return_exceptions=True)
            self._yaml_task = None
        if self._service_tasks:
            for task in self._service_tasks:
                task.cancel()
            await asyncio.gather(
                *(task for task in tuple(self._service_tasks) if not task.done()),
                return_exceptions=True,
            )
            self._service_tasks.clear()
        if not self.writer.is_closing():
            self.writer.close()
        if wait_closed:
            await self._wait_writer_closed()

    async def _wait_writer_closed(self) -> None:
        try:
            await self.writer.wait_closed()
        except (ConnectionResetError, BrokenPipeError):
            pass


class NativeApiServer(BasicEntity):
    """ESPHome native API server with optional Noise encryption."""

    def __init__(
        self,
        *args: Any,
        port: int = 6053,
        host: str = "0.0.0.0",
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.port = port
        self.host = host
        if max_connections < 1:
            raise ValueError("max_connections must be positive")
        self.max_connections = max_connections
        self.bound_port: int | None = None
        self._clients: set[NativeApiConnection] = set()
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._update_tasks: dict[UpdateEntity, asyncio.Task[None]] = {}
        self._update_commands: dict[UpdateEntity, asyncio.Task[None]] = {}
        self._update_request_id = 0
        self._next_homeassistant_call_id = 1
        self._homeassistant_action_futures: dict[
            int, asyncio.Future[HomeassistantActionResponse]
        ] = {}
        self._homeassistant_action_clients: dict[
            int, set[NativeApiConnection]
        ] = {}
        self._homeassistant_state_clients: set[NativeApiConnection] = set()
        self._homeassistant_state_subscriptions: dict[tuple[str, str], bool] = {}
        self.server: asyncio.Server | None = None
        self._started = asyncio.Event()
        self._outgoing_manager: _OutgoingConnectionManager | None = None
        self._outgoing_task: asyncio.Task[None] | None = None

    @property
    def outgoing_host(self) -> str | None:
        """The configured or last key-verified dial-back IP, including IPv6 scope."""
        if self._outgoing_manager is not None:
            return self._outgoing_manager.host
        config = self.attached_device.outgoing_connection
        return config.host if config is not None else None

    @property
    def attached_device(self) -> Device:
        if self.device is None:
            raise RuntimeError("Native API server is not attached to a device")
        return self.device

    async def run(self) -> None:
        config = self.attached_device.outgoing_connection
        if config is not None and self._outgoing_manager is None:
            self._outgoing_manager = _OutgoingConnectionManager(self, config)
        listener = await asyncio.start_server(
            self.handle_client, self.host, self.port
        )
        self.server = listener
        sockets: Any = listener.sockets or []
        self.bound_port = sockets[0].getsockname()[1] if sockets else self.port
        self._started.set()
        try:
            await self.attached_device.log(
                2, "api", f"Starting on {self.host}:{self.bound_port}"
            )
            async with listener, asyncio.TaskGroup() as group:
                if self._outgoing_manager is not None:
                    self._outgoing_task = group.create_task(self._outgoing_manager.run())
                await listener.serve_forever()
        finally:
            # An older run may finish after restart() opened a new listener.
            if self.server is listener:
                await self.stop()

    async def wait_started(self) -> None:
        """Wait until the TCP listener has successfully bound its port."""
        await self._started.wait()

    async def log(self, message: str) -> None:
        await self.handle("log", (3, message))

    async def _broadcast_message(
        self, clients: Iterable[NativeApiConnection], message: Message
    ) -> None:
        active_clients = tuple(client for client in clients if client.running)
        results = await asyncio.gather(
            *(client.write_message(message) for client in active_clients),
            return_exceptions=True,
        )
        # Keep cleanup in the caller: stop() may cancel a service task that is
        # awaiting this broadcast, so workers must not await that task.
        for client, result in zip(active_clients, results):
            if isinstance(result, (ConnectionError, OSError)):
                await client.stop(wait_closed=False)
            elif isinstance(result, BaseException):
                raise result

    async def handle_client(
        self, reader: "StreamReader", writer: "StreamWriter"
    ) -> None:
        await self._handle_connection(reader, writer)

    async def _handle_connection(
        self, reader: "StreamReader", writer: "StreamWriter", *, outgoing: bool = False
    ) -> NativeApiConnection | None:
        if len(self._clients) >= self.max_connections:
            logger.warning("Rejecting native API client: connection limit reached")
            writer.close()
            await writer.wait_closed()
            return None
        connection = NativeApiConnection(self, reader, writer, outgoing=outgoing)
        self._clients.add(connection)
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        cancel_error: asyncio.CancelledError | None = None
        try:
            await connection.start()
        except asyncio.CancelledError as err:
            cancel_error = err
        finally:
            self._remove_homeassistant_action_client(connection)
            self._homeassistant_state_clients.discard(connection)
            self._clients.discard(connection)
            if self._outgoing_manager is not None:
                self._outgoing_manager.on_client_removed(connection)
            device = self.attached_device
            try:
                for backend in (
                    device.bluetooth_proxy, device.voice_assistant,
                    *device.serial_proxies, device.zwave_proxy,
                ):
                    if backend is None:
                        continue
                    try:
                        await backend.on_api_client_disconnected(connection)
                    except asyncio.CancelledError as err:
                        if task is not None and task.cancelling():
                            # Finish the remaining backends before propagating
                            # shutdown cancellation; they may still own ports.
                            if cancel_error is None:
                                cancel_error = err
                        else:
                            logger.warning("Native API backend cleanup was cancelled")
                    except Exception:
                        # A failed backend must not skip the remaining cleanup
                        # or terminate the outgoing manager's shared task.
                        logger.warning("Native API backend cleanup failed")
            finally:
                if task is not None:
                    self._client_tasks.discard(task)
            if cancel_error is not None:
                raise cancel_error
        return connection

    def _start_update_command(self, entity: UpdateEntity, message: UpdateCommandRequest) -> None:
        """Keep slow application hooks off the reader and serialize them across clients."""
        active = self._update_commands.get(entity)
        if not self._started.is_set() or (active is not None and not active.done()):
            return

        async def run() -> None:
            try:
                check = self._update_tasks.get(entity)
                if message.command == UpdateCommand.INSTALL and check is not None:
                    check.cancel()
                    await asyncio.gather(check, return_exceptions=True)
                if await entity.can_handle("client_request", message):
                    await entity.handle("client_request", message)
            except Exception:
                logger.exception("Update command failed for entity %s", entity.name)
            finally:
                self._update_commands.pop(entity, None)

        self._update_commands[entity] = asyncio.create_task(run())

    def request_update_check(self, entity: UpdateEntity) -> None:
        """Keep only the latest check, leaving the reader free to receive its reply."""
        command = self._update_commands.get(entity)
        if (not self._started.is_set() or entity.in_progress
            or (command is not None and command is not asyncio.current_task() and not command.done())):
            return
        previous = self._update_tasks.get(entity)
        if previous is not None:
            previous.cancel()
        request = UpdateCheckRequest(
            key=entity.key, device_id=entity.device_id, manifest_url=entity.manifest_url,
            chip_family=entity.chip_family, want_summary=entity.want_summary,
        )
        task = asyncio.create_task(self._check_update(entity, request))
        self._update_tasks[entity] = task

        def finished(done: asyncio.Task[None]) -> None:
            if self._update_tasks.get(entity) is done:
                del self._update_tasks[entity]
            if not done.cancelled() and done.exception() is not None:
                logger.warning("Update check failed for entity %s", entity.key)

        task.add_done_callback(finished)

    async def _check_update(self, entity: UpdateEntity, request: UpdateCheckRequest) -> None:
        if not entity.matches_update_check(request):
            return
        for client in tuple(self._clients):
            self._update_request_id = self._update_request_id % 0xFFFFFFFF + 1
            request.request_id = self._update_request_id
            reply = await client.ask_update_check(request)
            if not entity.matches_update_check(request):
                return
            if reply is not None and reply.latest_version:
                await entity.apply_update_check(request, reply)
                return
        await entity.on_update_check_failed()

    async def handle_client_request(
        self, client: NativeApiConnection, message: "Message"
    ) -> None:
        if asyncio.current_task() is not client._setup_task and (
            type(message) in (WizardInputSetRequest, SendspinPairingTokenRequest, CrashReportRequest)
            or (type(message) is SubscribeHomeAssistantStatesRequest
                and client._setup_task is not None and not client._setup_task.done())
        ):
            client.queue_setup_request(message)
            return
        if type(message) is SubscribeHomeassistantServicesRequest:
            client.subscribe_to_homeassistant_services = True
            return
        if type(message) is SubscribeHomeAssistantStatesRequest:
            client.subscribe_to_homeassistant_states = True
            self._homeassistant_state_clients.add(client)
            for (entity_id, attribute), once in tuple(
                self._homeassistant_state_subscriptions.items()
            ):
                await client.write_message(SubscribeHomeAssistantStateResponse(
                    entity_id=entity_id, attribute=attribute, once=once
                ))
            return
        if type(message) is ListEntitiesRequest:
            await self.handle_list_entities(client)
            return
        if type(message) is DeviceInfoRequest:
            await client.write_message(
                await self.attached_device.build_device_info_response()
            )
            return
        if type(message) is DeviceCapabilitiesRequest:
            await client.write_message(
                await self.attached_device.build_device_capabilities_response()
            )
            return

        if type(message) is CrashReportRequest:
            if (crash_report := self.attached_device.crash_report) is not None:
                await crash_report.send(client)
            return
        if type(message) is DeviceWizardRequest:
            if (wizard := self.attached_device.wizard) is not None:
                await client.write_message(wizard.response())
            return
        if type(message) is WizardInputSetRequest:
            if (wizard := self.attached_device.wizard) is not None:
                try:
                    await wizard.handle_input(message)
                except Exception:
                    logger.exception("Wizard input handler failed for key %s", message.key)
            return
        if type(message) is SendspinPairingTokenRequest:
            provider = self.attached_device.sendspin
            if provider is None or not provider.feature_flags & SendspinFeature.PAIRING_TOKEN:
                return
            status = SendspinPairingTokenStatus.ENCRYPTION_REQUIRED
            token = ""
            if client._noise is not None and self.attached_device.encryption_key_bytes is not None:
                try:
                    result = await provider.on_pairing_token()
                    status = result.status or SendspinPairingTokenStatus.NOT_READY
                    if status == SendspinPairingTokenStatus.OK:
                        token = result.token
                except Exception:
                    # Backend exceptions may contain the token; do not log their text.
                    logger.error("Sendspin pairing token backend failed")
                    status = SendspinPairingTokenStatus.FAILED
            await client.write_message(SendspinPairingTokenResponse(status=status, token=token))
            return
        if type(message) is GetYamlRequest:
            stored_yaml = self.attached_device.stored_yaml
            if stored_yaml is not None and (
                stored_yaml.allow_unencrypted or (
                    client._noise is not None
                    and self.attached_device.encryption_key_bytes is not None
                )
            ) and (client._yaml_task is None or client._yaml_task.done()):
                client._yaml_task = asyncio.create_task(stored_yaml.send(client))
                client._yaml_task.add_done_callback(
                    lambda task: self._yaml_transfer_done(client, task)
                )
            return

        if type(message) is SubscribeSerialProxyIdentityRequest:
            for proxy in self.attached_device.serial_proxies:
                proxy._identity_clients.add(client)
                if proxy.identity is not None:
                    proxy.identity.instance = proxy.instance
                    await client.write_message(proxy.identity)
            return

        if type(message) in (
            SerialProxyRequest,
            SerialProxyConfigureRequest,
            SerialProxyWriteRequest,
            SerialProxySetModemPinsRequest,
            SerialProxyGetModemPinsRequest,
            SerialProxySetModeRequest,
        ):
            proxies = self.attached_device.serial_proxies
            if message.instance >= len(proxies):
                if type(message) is SerialProxyGetModemPinsRequest:
                    await client.write_message(SerialProxyGetModemPinsResponse(
                        instance=message.instance, status=SerialProxyStatus.INVALID_ARGUMENT
                    ))
                elif type(message) is not SerialProxyWriteRequest:
                    kind = (
                        message.type if type(message) is SerialProxyRequest else {
                            SerialProxyConfigureRequest: SerialProxyRequestType.CONFIGURE,
                            SerialProxySetModemPinsRequest: SerialProxyRequestType.SET_MODEM_PINS,
                            SerialProxySetModeRequest: SerialProxyRequestType.SET_MODE,
                        }[type(message)]
                    )
                    await client.write_message(SerialProxyRequestResponse(
                        instance=message.instance, type=kind,
                        status=SerialProxyStatus.INVALID_ARGUMENT,
                    ))
                return
            await proxies[message.instance].handle_message(client, message)
            return

        zwave_proxy = self.attached_device.zwave_proxy
        if zwave_proxy is not None and type(message) in (ZWaveProxyFrame, ZWaveProxyRequest):
            await zwave_proxy.handle_message(client, message)
            return

        if type(message) is InfraredRFTransmitRawTimingsRequest:
            from aioesphomeserver.infrared import InfraredEntity

            success = False
            entity = self.attached_device.get_entity_by_key(message.key)
            if isinstance(entity, InfraredEntity) and entity.device_id == message.device_id:
                try:
                    await entity.on_command(
                        message.carrier_frequency, message.repeat_count,
                        tuple(message.timings), message.modulation,
                    )
                    success = True
                except Exception:
                    logger.exception("Infrared/RF transmit failed")
            await client.write_message(InfraredRFTransmitCompleteResponse(
                device_id=message.device_id, key=message.key, success=success,
            ))
            return

        bluetooth_proxy = self.attached_device.bluetooth_proxy
        if bluetooth_proxy is not None and await bluetooth_proxy.handle_api_message(
            client, message
        ):
            return
        voice_assistant = self.attached_device.voice_assistant
        if voice_assistant is not None and await voice_assistant.handle_api_message(
            client, message
        ):
            return
        if type(message) is UpdateCommandRequest:
            # A key can be reused by another platform or sub-device. Never broadcast INSTALL.
            for update in self.attached_device.entities:
                if isinstance(update, UpdateEntity) and update.matches_command(message):
                    self._start_update_command(update, message)
                    break
            return
        fields = message.DESCRIPTOR.fields_by_name
        if "key" in fields and "device_id" in fields:
            entity = self.attached_device.get_entity_by_key(message.key)
            if entity is None or entity.device_id != message.device_id:
                return
        await self.attached_device.publish(self, "client_request", message)

    @staticmethod
    def _yaml_transfer_done(client: NativeApiConnection, task: asyncio.Task[None]) -> None:
        if client._yaml_task is task:
            client._yaml_task = None
        if not task.cancelled() and task.exception() is not None:
            logger.debug("Stored YAML transfer failed")

    async def send_homeassistant_action(
        self,
        service: str,
        *,
        data: Mapping[str, str] | None = None,
        data_template: Mapping[str, str] | None = None,
        variables: Mapping[str, str] | None = None,
        is_event: bool = False,
        wait_for_response: bool = False,
        response_template: str | None = None,
        timeout: float = HOMEASSISTANT_ACTION_TIMEOUT,
    ) -> HomeassistantActionResponse | None:
        """Send a Home Assistant service call or event to subscribed clients."""
        if not service:
            raise ValueError("Home Assistant service name cannot be empty")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if response_template is not None and not wait_for_response:
            raise ValueError("response_template requires wait_for_response=True")
        for values in (data, data_template, variables):
            if values is not None and not isinstance(values, Mapping):
                raise TypeError("Home Assistant action maps must be mappings")
            for key, value in (values or {}).items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise TypeError(
                        "Home Assistant action maps require string keys and values"
                    )

        subscribers = tuple(
            client
            for client in self._clients
            if client.subscribe_to_homeassistant_services and client.running
        )
        if not subscribers:
            if wait_for_response:
                raise RuntimeError(
                    "Home Assistant has not subscribed to service calls"
                )
            logger.warning(
                "Dropping Home Assistant %s %r: no subscribed client",
                "event" if is_event else "service call",
                service,
            )
            return None

        request = HomeassistantActionRequest(
            service=service,
            is_event=is_event,
            wants_response=wait_for_response,
            response_template=response_template or "",
        )
        for field, values in (
            (request.data, data),
            (request.data_template, data_template),
            (request.variables, variables),
        ):
            for key, value in (values or {}).items():
                entry = field.add()
                entry.key = key
                entry.value = value

        future: asyncio.Future[HomeassistantActionResponse] | None = None
        if wait_for_response:
            call_id = self._next_homeassistant_call_id
            self._next_homeassistant_call_id = (
                self._next_homeassistant_call_id + 1
            ) & 0xFFFFFFFF
            if self._next_homeassistant_call_id == 0:
                self._next_homeassistant_call_id = 1
            request.call_id = call_id
            future = asyncio.get_running_loop().create_future()
            self._homeassistant_action_futures[call_id] = future
            self._homeassistant_action_clients[call_id] = set(subscribers)

        try:
            async def send_to_client(client: NativeApiConnection) -> bool:
                try:
                    await client.write_message(request)
                except (ConnectionError, OSError, NativeApiProtocolError) as err:
                    logger.debug(
                        "Home Assistant action %r could not be sent to a client: %s",
                        service,
                        err,
                    )
                    self._remove_homeassistant_action_client(client)
                    return False
                return True

            send_results = await asyncio.gather(
                *(send_to_client(client) for client in subscribers),
                return_exceptions=True,
            )
            for result in send_results:
                if isinstance(result, BaseException):
                    raise result
            sent = sum(result is True for result in send_results)
            if sent == 0:
                if future is not None:
                    raise RuntimeError(
                        "Home Assistant action could not be sent to any subscriber"
                    )
                return None
            if future is None:
                return None
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(
                f"Home Assistant action {service!r} timed out after {timeout:g}s"
            ) from None
        finally:
            if future is not None:
                self._homeassistant_action_futures.pop(request.call_id, None)
                self._homeassistant_action_clients.pop(request.call_id, None)
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    future.exception()

    async def send_homeassistant_state_subscription(
        self, entity_id: str, attribute: str = "", once: bool = False
    ) -> None:
        """Ask Home Assistant to track a state or attribute for the device."""
        if not entity_id:
            raise ValueError("Home Assistant entity_id cannot be empty")
        subscription = (entity_id, attribute)
        if self._homeassistant_state_subscriptions.get(subscription) == once:
            return
        self._homeassistant_state_subscriptions[subscription] = once
        request = SubscribeHomeAssistantStateResponse(
            entity_id=entity_id, attribute=attribute, once=once
        )
        await self._broadcast_message(self._homeassistant_state_clients, request)

    async def request_time(self) -> None:
        """Ask connected clients for their clock and timezone."""
        await self._broadcast_message(self._clients, GetTimeRequest())

    async def handle_homeassistant_state_response(
        self, response: HomeAssistantStateResponse
    ) -> None:
        subscription = (response.entity_id, response.attribute)
        once = self._homeassistant_state_subscriptions.get(subscription)
        if once is None:
            return
        if once:
            self._homeassistant_state_subscriptions.pop(subscription, None)
        await self.attached_device.handle_homeassistant_state(response)

    async def handle_noise_key_request(
        self, client: NativeApiConnection, request: NoiseEncryptionSetKeyRequest
    ) -> None:
        await client.write_message(NoiseEncryptionSetKeyResponse(success=False))

    def handle_homeassistant_action_response(
        self, client: NativeApiConnection, response: HomeassistantActionResponse
    ) -> None:
        if client not in self._homeassistant_action_clients.get(response.call_id, ()):
            return
        future = self._homeassistant_action_futures.get(response.call_id)
        if future is not None and not future.done():
            future.set_result(response)

    def _remove_homeassistant_action_client(self, client: NativeApiConnection) -> None:
        """Remove a disconnected client from pending Home Assistant calls."""
        for call_id, clients in tuple(self._homeassistant_action_clients.items()):
            clients.discard(client)
            if clients:
                continue
            future = self._homeassistant_action_futures.get(call_id)
            if future is not None and not future.done():
                future.set_exception(
                    RuntimeError("all Home Assistant action subscribers disconnected")
                )

    def _fail_homeassistant_actions(self, reason: str) -> None:
        for future in tuple(self._homeassistant_action_futures.values()):
            if not future.done():
                future.set_exception(RuntimeError(reason))

    async def handle_list_entities(self, client: NativeApiConnection) -> None:
        for entity in self.attached_device.entities:
            message = await entity.build_list_entities_response()
            if message is not None:
                await client.write_message(message)
        for service in self.attached_device.services:
            await client.write_message(service.list_entities_response())
        await client.write_message(ListEntitiesDoneResponse())

    async def execute_service(
        self, client: NativeApiConnection, message: ExecuteServiceRequest
    ) -> None:
        for service in self.attached_device.services:
            if message.key == service.key:
                await service.execute(message, client)
                return
        logger.warning("Ignoring unknown user service key %s", message.key)

    async def send_all_states(self, client: NativeApiConnection) -> None:
        for entity in self.attached_device.entities:
            message = await entity.build_state_response()
            if message is not None:
                await client.write_message(message)

    async def handle(self, key: str, message: Any) -> None:
        if key == "state_change":
            await self._broadcast_message(
                (client for client in self._clients if client.subscribe_to_states),
                message,
            )
        elif key == "log":
            level, text = message
            await self._broadcast_message(
                (
                    client for client in self._clients
                    if client.subscribe_to_logs and level <= client.log_level
                ),
                SubscribeLogsResponse(level=level, message=text.encode("utf-8")),
            )

    async def stop(self) -> None:
        self._fail_homeassistant_actions("Native API server stopped")
        outgoing_task = self._outgoing_task
        self._outgoing_task = None
        if outgoing_task is not None and outgoing_task is not asyncio.current_task():
            outgoing_task.cancel()
            await asyncio.gather(outgoing_task, return_exceptions=True)
        if self.server is not None:
            self.server.close()
            self.server = None
        self.bound_port = None
        self._started.clear()
        updates = [
            task for task in (*self._update_tasks.values(), *self._update_commands.values())
            if task is not asyncio.current_task()
        ]
        for update in updates:
            update.cancel()
        if updates:
            await asyncio.gather(*updates, return_exceptions=True)
        self._update_commands.clear()
        clients = tuple(self._clients)
        tasks = tuple(
            task
            for task in self._client_tasks
            if task is not asyncio.current_task()
        )
        if clients:
            await asyncio.gather(
                *(client.stop(wait_closed=False) for client in clients),
                return_exceptions=True,
            )
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._clients.clear()
        self._client_tasks.clear()

    async def restart(self) -> None:
        await self.stop()
        await self.run()
