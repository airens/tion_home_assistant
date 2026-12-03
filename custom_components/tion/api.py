"""Client for the TION cloud API (API v4, gRPC-web + NATS).

The mobile app talks to two endpoints:

* ``https://api-v4.magicair.tion.ru:5000`` - gRPC-web (protobuf over POST).
* ``wss://hwgate-v4.magicair.tion.ru:445`` - NATS over WebSocket, used for
  live device state and for control commands.

Both speak protobuf described by ``proto/tion.desc`` which was reconstructed
from the application bundle.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import struct
import string
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import aiohttp
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

from .const import (
    BREEZER_MODELS,
    DP_ON_OFF,
    DP_STATE_FLAGS,
    STATE_FLAG_CONNECTED,
)

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://api-v4.magicair.tion.ru:5000"
NATS_URLS = (
    "wss://hwgate-v4.magicair.tion.ru:445",
    "wss://api-v4.magicair.tion.ru:445",
)
NATS_SUBPROTOCOL = "maprot"
REQUEST_TIMEOUT = 20

ACCOUNT_SERVICE = "api.v1.user.account.AccountService"
LOCATION_SERVICE = "api.v1.scheme.location.LocationServiceReader"

# Confirmation code kinds, see api.v1.user.account.ConfirmationCodeType.
CONFIRMATION_LOGIN = 5

_DESC_PATH = os.path.join(os.path.dirname(__file__), "proto", "tion.desc")


def _load_pool() -> descriptor_pool.DescriptorPool:
    """Load the bundled FileDescriptorSet into a private pool."""
    with open(_DESC_PATH, "rb") as fh:
        fds = descriptor_pb2.FileDescriptorSet()
        fds.ParseFromString(fh.read())

    pool = descriptor_pool.DescriptorPool()
    pending = list(fds.file)
    while pending:
        progressed = False
        for fd in list(pending):
            try:
                pool.Add(fd)
                pending.remove(fd)
                progressed = True
            except Exception:  # noqa: BLE001 - dependency order is unknown
                continue
        if not progressed:
            raise RuntimeError("unable to load protobuf descriptors")
    return pool


_POOL = _load_pool()


def _msg(name: str):
    """Return a protobuf message class by fully qualified name."""
    return message_factory.GetMessageClass(_POOL.FindMessageTypeByName(name))


class TionError(Exception):
    """Base error for the TION API."""


class TionAuthError(TionError):
    """Raised when the session cannot be renewed."""


@dataclass
class Tokens:
    """Access and refresh tokens."""

    access_token: str
    refresh_token: str
    renew_session_token: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "renew_session_token": self.renew_session_token,
        }


@dataclass
class Device:
    """A TION device as reported by the cloud."""

    vid: str
    name: str
    model: int
    online: bool
    room_id: str = ""
    is_gate: bool = False
    dp: dict[int, Any] = field(default_factory=dict)

    @property
    def is_breezer(self) -> bool:
        return self.model in BREEZER_MODELS

    def value(self, dp_id: int, default: Any = None) -> Any:
        return self.dp.get(dp_id, default)

    @property
    def connected(self) -> bool:
        flags = self.dp.get(DP_STATE_FLAGS)
        if flags is None:
            return self.online
        return bool(flags & STATE_FLAG_CONNECTED) or self.online

    @property
    def is_on(self) -> bool:
        return bool(self.dp.get(DP_ON_OFF, False))


@dataclass
class Location:
    """A location (home) with its devices and NATS token."""

    sid: str
    name: str
    devices: dict[str, Device] = field(default_factory=dict)
    ws_token: str = ""


@dataclass
class Structure:
    """Result of GetFullStructureLocations."""

    locations: dict[str, Location] = field(default_factory=dict)

    @property
    def devices(self) -> dict[str, Device]:
        result: dict[str, Device] = {}
        for location in self.locations.values():
            result.update(location.devices)
        return result


def _frame(payload: bytes) -> bytes:
    return b"\x00" + struct.pack(">I", len(payload)) + payload


def _unframe(body: bytes) -> tuple[bytes, str]:
    """Split a gRPC-web body into the message and the trailer block."""
    index = 0
    message = b""
    trailers = b""
    while index + 5 <= len(body):
        flag = body[index]
        (length,) = struct.unpack(">I", body[index + 1 : index + 5])
        chunk = body[index + 5 : index + 5 + length]
        index += 5 + length
        if flag & 0x80:
            trailers += chunk
        else:
            message += chunk
    return message, trailers.decode("latin-1", "replace")


def _grpc_status(headers: dict[str, str], trailers: str) -> tuple[str | None, str | None]:
    status = headers.get("grpc-status")
    message = headers.get("grpc-message")
    for line in trailers.split("\r\n"):
        if line.startswith("grpc-status:"):
            status = line.split(":", 1)[1].strip()
        elif line.startswith("grpc-message:"):
            message = line.split(":", 1)[1].strip()
    return status, message


def _error_from(response) -> str | None:
    """Return the error message of a response with a oneof ``result``."""
    if response.WhichOneof("result") != "err":
        return None
    error = response.err
    return error.message or f"error code {error.code}"


def _random_challenge(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _sha256(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


async def rpc(
    session: aiohttp.ClientSession,
    service: str,
    method: str,
    message,
    *,
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
):
    """Call a gRPC-web method and return the parsed response message."""
    headers = {
        "Content-Type": "application/grpc-web+proto",
        "Accept": "application/grpc-web+proto",
        "X-Grpc-Web": "1",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)

    url = f"{BASE_URL}/{service}/{method}"
    payload = _frame(message.SerializeToString())
    async with session.post(url, data=payload, headers=headers, timeout=REQUEST_TIMEOUT) as resp:
        body = await resp.read()
        response_headers = {k.lower(): v for k, v in resp.headers.items()}

    data, trailers = _unframe(body)
    status, grpc_message = _grpc_status(response_headers, trailers)
    if status not in (None, "0"):
        raise TionError(f"{method}: {grpc_message or status}")
    return data, trailers


async def call(
    session: aiohttp.ClientSession,
    service: str,
    method: str,
    request,
    response_class,
    *,
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
):
    """Call a gRPC-web method and parse the response with ``response_class``."""
    data, _ = await rpc(session, service, method, request, token=token, extra_headers=extra_headers)
    response = response_class()
    response.ParseFromString(data)
    return response


def _decode_tokens(token_message) -> Tokens:
    return Tokens(
        access_token=token_message.accesstoken,
        refresh_token=token_message.refreshtoken,
        renew_session_token=getattr(token_message, "renewsessiontoken", "") or "",
    )


async def login_get_confirmation_code(
    session: aiohttp.ClientSession, email: str, password: str, captcha_token: str
) -> tuple[Any, str]:
    """Start a login: ask the backend to email a confirmation code.

    Returns the ``EmailToken`` message and the local challenge string that has
    to be echoed on the next step.
    """
    challenge = _random_challenge()
    request = _msg("api.v1.user.account.GetConfirmationCodeRequest")()
    request.country = 0
    request.email.value = email
    request.password.value = password
    request.captchaToken = captcha_token
    request.emailChallengeCode = _sha256(challenge)
    request.confirmationCodeType = CONFIRMATION_LOGIN

    response = await call(
        session,
        ACCOUNT_SERVICE,
        "GetConfirmationCode",
        request,
        _msg("api.v1.user.account.GetConfirmationCodeResponse"),
    )
    error = _error_from(response)
    if error:
        raise TionAuthError(error)
    return response.emailToken, challenge


async def login_check_confirmation_code(
    session: aiohttp.ClientSession, email_token, challenge: str, code: str
):
    """Exchange the emailed code for a login token."""
    password_challenge = _random_challenge()
    request = _msg("api.v1.user.account.CheckConfirmationCodeRequest")()
    request.confirmationCode = int(code)
    request.emailToken.CopyFrom(email_token)
    request.emailVirificationCode = challenge
    request.passwordChallengeCode = _sha256(password_challenge)
    request.confirmationCodeType = CONFIRMATION_LOGIN

    response = await call(
        session,
        ACCOUNT_SERVICE,
        "CheckConfirmationCode",
        request,
        _msg("api.v1.user.account.CheckConfirmationCodeResponse"),
    )
    error = _error_from(response)
    if error:
        raise TionAuthError(error)
    return response.loginToken, password_challenge


async def login_get_token(session: aiohttp.ClientSession, login_token, password_challenge: str) -> Tokens:
    """Exchange a login token for access and refresh tokens."""
    request = _msg("api.v1.user.account.GetTokenRequest")()
    request.loginToken.CopyFrom(login_token)
    request.passwordVirificationCode = password_challenge

    response = await call(
        session,
        ACCOUNT_SERVICE,
        "GetToken",
        request,
        _msg("api.v1.user.account.GetTokenResponse"),
    )
    error = _error_from(response)
    if error:
        raise TionAuthError(error)
    return _decode_tokens(response.token)


async def refresh_tokens(session: aiohttp.ClientSession, refresh_token: str) -> Tokens:
    """Renew the session. Does not need a captcha."""
    request = _msg("api.v1.user.account.RefreshTokenRequest")()
    request.refreshtoken = refresh_token
    response = await call(
        session,
        ACCOUNT_SERVICE,
        "RefreshToken",
        request,
        _msg("api.v1.user.account.RefreshTokenResponse"),
    )
    error = _error_from(response)
    if error:
        raise TionAuthError(error)
    return _decode_tokens(response.token)


class TionApi:
    """High level client used by the integration."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        tokens: Tokens,
        *,
        on_tokens: Callable[[Tokens], None] | None = None,
    ) -> None:
        self.session = session
        self.tokens = tokens
        self.on_tokens = on_tokens
        self._refresh_lock = asyncio.Lock()
        self._access_expires_at = 0.0
        self._decode_access_expiry()

    def _decode_access_expiry(self) -> None:
        self._access_expires_at = 0.0
        parts = self.tokens.access_token.split(".")
        if len(parts) < 2:
            return
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        try:
            claims = json.loads(base64.urlsafe_b64decode(payload))
        except Exception:  # noqa: BLE001 - token may not be a JWT
            return
        self._access_expires_at = float(claims.get("exp", 0))

    @property
    def access_token(self) -> str:
        return self.tokens.access_token

    async def ensure_token(self, skew: int = 120) -> None:
        """Refresh the access token when it is about to expire."""
        if not self._access_expires_at:
            return
        if time.time() < self._access_expires_at - skew:
            return
        async with self._refresh_lock:
            if time.time() < self._access_expires_at - skew:
                return
            tokens = await refresh_tokens(self.session, self.tokens.refresh_token)
            self.tokens = tokens
            self._decode_access_expiry()
            if self.on_tokens:
                self.on_tokens(tokens)

    async def get_structure(self) -> Structure:
        """Read locations, rooms and devices."""
        await self.ensure_token()
        empty = _msg("google.protobuf.Empty")()
        response = await call(
            self.session,
            LOCATION_SERVICE,
            "GetFullStructureLocations",
            empty,
            _msg("api.v1.scheme.location.GetFullStructureLocationsResponse"),
            token=self.access_token,
        )
        error = _error_from(response)
        if error:
            raise TionError(f"GetFullStructureLocations: {error}")

        structure = Structure()
        payload = response.success
        for raw_location in payload.fullstructurelocations:
            location = Location(
                sid=raw_location.sid.value,
                name=raw_location.name.value,
                ws_token=payload.wstoken,
            )
            for raw_device in raw_location.devices:
                device = Device(
                    vid=raw_device.id.value,
                    name=raw_device.name.value,
                    model=raw_device.model.value,
                    online=raw_device.isonline,
                    room_id=raw_device.roomid.value if raw_device.HasField("roomid") else "",
                    is_gate=raw_device.isgate,
                )
                location.devices[device.vid] = device
            structure.locations[location.sid] = location
        return structure

    async def set_dp(self, location: Location, device: Device, dp_id: int, value: Any) -> None:
        """Send a DP update to a device."""
        nats = await self.nats(location)
        request = _msg("iot.device.messaging.DPUpdateRequest")()
        request.command_id = int(time.time() * 1000) & 0xFFFFFFFF
        request.command_timestamp = int(time.time())
        dp = request.commands.add()
        dp.dp_id = dp_id
        if isinstance(value, bool):
            dp.bool_value = value
        elif isinstance(value, int):
            dp.int_value = value
        elif isinstance(value, float):
            dp.float_value = value
        elif isinstance(value, bytes):
            dp.raw_value = value
        else:
            dp.string_value = str(value)
        await nats.publish(f"hw.rx.{location.sid}.dpu.{device.vid}", request.SerializeToString())

    async def nats(self, location: Location) -> "NatsConnection":
        if not hasattr(self, "_nats_connections"):
            self._nats_connections: dict[str, NatsConnection] = {}
        connection = self._nats_connections.get(location.sid)
        if connection and not connection.closed and connection.ws_token == location.ws_token:
            return connection
        if connection is not None:
            await connection.close()
        await self.ensure_token()
        connection = NatsConnection(self.session, self.access_token, location.ws_token, location.sid)
        await connection.connect()
        self._nats_connections[location.sid] = connection
        return connection

    async def close(self) -> None:
        for connection in getattr(self, "_nats_connections", {}).values():
            await connection.close()


class NatsConnection:
    """Minimal NATS-over-WebSocket client for the hardware topics."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        access_token: str,
        ws_token: str,
        location_sid: str,
    ) -> None:
        self.session = session
        self.access_token = access_token
        self.ws_token = ws_token
        self.location_sid = location_sid
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task | None = None
        self._sid = 0
        self._callbacks: list[Callable[[str, bytes], None]] = []

    @property
    def closed(self) -> bool:
        return self._ws is None or self._ws.closed

    async def connect(self) -> None:
        last_error: Exception | None = None
        for url in NATS_URLS:
            try:
                ws = await self.session.ws_connect(
                    url,
                    protocols=(NATS_SUBPROTOCOL,),
                    heartbeat=30,
                    timeout=REQUEST_TIMEOUT,
                )
                self._ws = ws
                break
            except Exception as err:  # noqa: BLE001 - try the next endpoint
                last_error = err
                _LOGGER.debug("NATS connect to %s failed: %s", url, err)
        if self._ws is None:
            raise TionError(f"cannot connect to NATS: {last_error}")

        info = await self._ws.receive()
        if info.type != aiohttp.WSMsgType.BINARY:
            raise TionError("unexpected NATS greeting")

        connect = {
            "verbose": False,
            "pedantic": False,
            "protocol": 1,
            "headers": True,
            "no_responders": True,
            "user": "mapphomeassistant",
            "auth_token": f"{self.access_token}:{self.ws_token}",
            "lang": "python",
            "version": "1.0",
            "name": "mappV1.1.1225",
        }
        await self._send(b"CONNECT " + json.dumps(connect, separators=(",", ":")).encode() + b"\r\n")
        await self._send(b"PING\r\n")
        self._reader = asyncio.create_task(self._read_loop())

    async def _send(self, data: bytes) -> None:
        if self._ws is None:
            raise TionError("NATS is not connected")
        await self._ws.send_bytes(data)

    async def subscribe(self, subject: str) -> None:
        self._sid += 1
        await self._send(f"SUB {subject} {self._sid}\r\n".encode())

    async def publish(self, subject: str, payload: bytes) -> None:
        await self._send(f"PUB {subject} {len(payload)}\r\n".encode() + payload + b"\r\n")

    def add_callback(self, callback: Callable[[str, bytes], None]) -> None:
        self._callbacks.append(callback)

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            async for message in self._ws:
                if message.type == aiohttp.WSMsgType.BINARY:
                    await self._handle(message.data)
                elif message.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - connection can die at any time
            _LOGGER.debug("NATS reader stopped: %s", err)
        finally:
            self._ws = None

    async def _handle(self, data: bytes) -> None:
        index = 0
        while index < len(data):
            end = data.find(b"\r\n", index)
            if end < 0:
                return
            line = data[index:end].decode("latin-1")
            index = end + 2
            if line.startswith("PING"):
                await self._send(b"PONG\r\n")
                continue
            parts = line.split(" ")
            if parts[0] in ("MSG", "HMSG"):
                subject = parts[1]
                header_len = int(parts[-2]) if parts[0] == "HMSG" else 0
                size = int(parts[-1])
                payload = data[index : index + size]
                index += size + 2
                body = payload[header_len:] if header_len else payload
                for callback in self._callbacks:
                    callback(subject, body)

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
        if self._ws:
            await self._ws.close()
        self._ws = None
