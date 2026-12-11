"""Tuya Local protocol v3.1 / v3.3 / v3.4 / v3.5 client, LAN UDP discovery,
smart-plug DP normalization, and optional one-time Tuya Cloud OpenAPI key lookup.

Standard library only (crypto from oh_power.tuya_crypto).
Never logs or returns local_key secrets in public summaries.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import json
import math
import os
import select
import socket
import struct
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from oh_power import tuya_crypto as crypto

TUYA_TCP_PORT = 6668
TUYA_UDP_PORTS = (6666, 6667, 7000)
TUYA_OUIS = ("30:48:7d",)
TUYA_HOSTNAMES = ()
SUPPORTED_VERSIONS = ("3.1", "3.3", "3.4", "3.5")

UDP_KEY = hashlib.md5(b"yGAdlopoPVldABfn").digest()

PREFIX_55AA = b"\x00\x00\x55\xaa"
SUFFIX_55AA = b"\x00\x00\xaa\x55"
PREFIX_6699 = b"\x00\x00\x66\x99"
SUFFIX_6699 = b"\x00\x00\x99\x66"

CMD_UDP = 0x00
CMD_SESS_KEY_NEG_START = 0x03
CMD_SESS_KEY_NEG_RESP = 0x04
CMD_SESS_KEY_NEG_FINISH = 0x05
CMD_CONTROL = 0x07
CMD_STATUS = 0x08
CMD_HEART_BEAT = 0x09
CMD_DP_QUERY = 0x0A
CMD_CONTROL_NEW = 0x0D
CMD_DP_QUERY_NEW = 0x10
CMD_UPDATEDPS = 0x12
CMD_UDP_NEW = 0x13
CMD_REQ_DEVINFO = 0x25

# Standard smart plug Data Points (DPs) and default raw-integer divisors.
DEFAULT_SWITCH_DP = "1"
DEFAULT_ENERGY_DP = "17"
DEFAULT_CURRENT_DP = "18"
DEFAULT_POWER_DP = "19"
DEFAULT_VOLTAGE_DP = "20"
DEFAULT_COUNTDOWN_DP = "9"
DEFAULT_RELAY_STATUS_DP = "38"

DEFAULT_CURRENT_SCALE = 1000.0  # mA -> A
DEFAULT_POWER_SCALE = 10.0      # 0.1 W -> W
DEFAULT_VOLTAGE_SCALE = 10.0    # 0.1 V -> V
DEFAULT_ENERGY_SCALE = 100.0    # 0.01 kWh -> kWh

CLOUD_REGIONS: dict[str, str] = {
    "us": "https://openapi.tuyaus.com",
    "us-e": "https://openapi-ueaz.tuyaus.com",
    "eu": "https://openapi.tuyaeu.com",
    "eu-w": "https://openapi-weaz.tuyaeu.com",
    "cn": "https://openapi.tuyacn.com",
    "in": "https://openapi.tuyain.com",
}


class TuyaError(Exception):
    """Base error for Tuya local LAN or cloud-key operations."""

    def __init__(self, message: str, *, code: str = "tuya_error") -> None:
        super().__init__(message)
        self.code = code


class TuyaAuthError(TuyaError):
    """Raised when local_key handshake, HMAC, or GCM authentication fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="auth_error")


class TuyaTimeoutError(TuyaError):
    """Raised when the plug does not answer within the socket timeout."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="timeout")


class TuyaConnectionError(TuyaError):
    """Raised on TCP connect failure, reset, or closed socket."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="unreachable")


@dataclass(frozen=True)
class TuyaFrame:
    """Decoded Tuya 55aa or 6699 message frame."""

    seq: int
    cmd: int
    retcode: int | None
    payload: bytes
    protocol: str  # "55aa" | "6699"


@dataclass(frozen=True)
class DiscoveredPlug:
    """One Tuya device discovered on the local LAN via UDP 6666/6667/7000."""

    ip: str
    gw_id: str
    version: str
    product_key: str | None = None
    uuid: str | None = None
    encrypt: bool = True
    active: int | None = None
    mac: str | None = None

    def to_public_dict(self, *, include_ids: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ip": self.ip,
            "gw_id_hint": redact_id(self.gw_id),
            "version": self.version,
            "encrypt": self.encrypt,
        }
        if include_ids:
            out["gw_id"] = self.gw_id
        if self.product_key:
            out["product_key"] = self.product_key
        if self.active is not None:
            out["active"] = self.active
        if self.mac:
            out["mac"] = self.mac
        return out


@dataclass(frozen=True)
class PlugSpec:
    """Plug DP mapping and scaling configuration."""

    switch_dp: str = DEFAULT_SWITCH_DP
    current_dp: str = DEFAULT_CURRENT_DP
    power_dp: str = DEFAULT_POWER_DP
    voltage_dp: str = DEFAULT_VOLTAGE_DP
    energy_dp: str = DEFAULT_ENERGY_DP
    countdown_dp: str = DEFAULT_COUNTDOWN_DP
    relay_status_dp: str = DEFAULT_RELAY_STATUS_DP
    current_scale: float = DEFAULT_CURRENT_SCALE
    power_scale: float = DEFAULT_POWER_SCALE
    voltage_scale: float = DEFAULT_VOLTAGE_SCALE
    energy_scale: float = DEFAULT_ENERGY_SCALE


@dataclass(frozen=True)
class PlugReading:
    """Normalized smart-plug telemetry decoded from raw Tuya DPS."""

    switch_on: bool | None
    power_watts: float | None = None
    current_amps: float | None = None
    voltage_volts: float | None = None
    energy_kwh: float | None = None
    countdown_s: int | None = None
    relay_status: str | None = None
    dps: Mapping[str, Any] = ()  # type: ignore[assignment]  # replaced with dict in __post_init__

    def __post_init__(self) -> None:
        if not isinstance(self.dps, dict):
            object.__setattr__(self, "dps", dict(self.dps) if isinstance(self.dps, Mapping) else {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "switch_on": self.switch_on,
            "power_watts": self.power_watts,
            "current_amps": self.current_amps,
            "voltage_volts": self.voltage_volts,
            "energy_kwh": self.energy_kwh,
            "countdown_s": self.countdown_s,
            "relay_status": self.relay_status,
            "metered": any(
                v is not None for v in (self.power_watts, self.current_amps, self.voltage_volts, self.energy_kwh)
            ),
            "dps": dict(self.dps),
        }


def redact_id(value: str | None) -> str:
    """Return a non-secret display hint (first 4 + last 4 chars) for a device ID or key."""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) <= 8:
        return "****"
    return f"{text[:4]}...{text[-4:]}"


def validate_local_key(key: str) -> bytes:
    """Validate a 16-byte UTF-8 Tuya local_key (or 32-char hex encoding)."""
    if not isinstance(key, str) or not key:
        raise TuyaAuthError("local_key must be a non-empty 16-byte string")
    raw = key.encode("utf-8")
    if len(raw) == 16:
        return raw
    if len(key) == 32:
        try:
            decoded = bytes.fromhex(key)
            if len(decoded) == 16:
                return decoded
        except ValueError:
            pass
    raise TuyaAuthError(f"local_key must be 16 bytes (or 32 hex chars), got {len(raw)} bytes")


def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


# ------------------------------------------------------------------ framing


def pack_55aa(
    seq: int,
    cmd: int,
    payload: bytes,
    *,
    hmac_key: bytes | None = None,
) -> bytes:
    """Encode a Tuya 55aa frame (CRC32 for v3.1/v3.3, HMAC-SHA256 for v3.4)."""
    trailer_len = 36 if hmac_key is not None else 8
    header = PREFIX_55AA + struct.pack(">III", seq & 0xFFFFFFFF, cmd & 0xFFFFFFFF, len(payload) + trailer_len)
    body = header + payload
    if hmac_key is not None:
        digest = _hmac_sha256(hmac_key, body)
        return body + digest + SUFFIX_55AA
    crc = binascii.crc32(body) & 0xFFFFFFFF
    return body + struct.pack(">I", crc) + SUFFIX_55AA


def unpack_55aa(data: bytes, *, hmac_key: bytes | None = None, has_retcode: bool = True) -> tuple[TuyaFrame, bytes]:
    """Decode one leading Tuya 55aa frame from `data`, returning (frame, remainder)."""
    if len(data) < 20 or not data.startswith(PREFIX_55AA):
        raise TuyaError("invalid 55aa frame header", code="protocol_error")
    seq, cmd, length = struct.unpack(">III", data[4:16])
    total = 16 + length
    if len(data) < total:
        raise TuyaError("truncated 55aa frame", code="protocol_error")
    frame_bytes = data[:total]
    if not frame_bytes.endswith(SUFFIX_55AA):
        raise TuyaError("invalid 55aa frame suffix", code="protocol_error")
    if hmac_key is not None:
        if length < 36:
            raise TuyaError("short v3.4 55aa frame", code="protocol_error")
        expected = _hmac_sha256(hmac_key, frame_bytes[:-36])
        actual = frame_bytes[-36:-4]
        if not hmac.compare_digest(expected, actual):
            raise TuyaAuthError("Tuya v3.4 HMAC mismatch (check local_key)")
        raw_payload = frame_bytes[16:-36]
    else:
        if length < 8:
            raise TuyaError("short 55aa frame", code="protocol_error")
        expected_crc = binascii.crc32(frame_bytes[:-8]) & 0xFFFFFFFF
        actual_crc = struct.unpack(">I", frame_bytes[-8:-4])[0]
        if expected_crc != actual_crc:
            raise TuyaError("Tuya CRC32 mismatch", code="protocol_error")
        raw_payload = frame_bytes[16:-8]
    retcode: int | None = None
    payload = raw_payload
    if has_retcode and len(raw_payload) >= 4:
        retcode = struct.unpack(">I", raw_payload[:4])[0]
        payload = raw_payload[4:]
    return TuyaFrame(seq=seq, cmd=cmd, retcode=retcode, payload=payload, protocol="55aa"), data[total:]


def pack_6699(
    seq: int,
    cmd: int,
    payload: bytes,
    key: bytes,
    *,
    iv: bytes | None = None,
    unknown: int = 0,
) -> bytes:
    """Encode a Tuya v3.5 6699 AES-128-GCM frame."""
    nonce = os.urandom(12) if iv is None else iv
    if len(nonce) != 12:
        raise TuyaError("6699 GCM IV must be 12 bytes", code="protocol_error")
    length = 12 + len(payload) + 16
    aad = struct.pack(">HIII", unknown & 0xFFFF, seq & 0xFFFFFFFF, cmd & 0xFFFFFFFF, length)
    ct, tag = crypto.aes128_gcm_encrypt(key, nonce, payload, aad)
    return PREFIX_6699 + aad + nonce + ct + tag + SUFFIX_6699


def unpack_6699(data: bytes, key: bytes, *, has_retcode: bool = True) -> tuple[TuyaFrame, bytes]:
    """Decode and authenticate one leading Tuya v3.5 6699 AES-128-GCM frame."""
    if len(data) < 42 or not data.startswith(PREFIX_6699):
        raise TuyaError("invalid 6699 frame header", code="protocol_error")
    aad = data[4:18]
    _unknown, seq, cmd, length = struct.unpack(">HIII", aad)
    total = 18 + length + 4
    if length < 28 or len(data) < total:
        raise TuyaError("truncated 6699 frame", code="protocol_error")
    if data[total - 4 : total] != SUFFIX_6699:
        raise TuyaError("invalid 6699 frame suffix", code="protocol_error")
    iv = data[18:30]
    ct = data[30 : 18 + length - 16]
    tag = data[18 + length - 16 : 18 + length]
    try:
        plain = crypto.aes128_gcm_decrypt(key, iv, ct, tag, aad)
    except crypto.CryptoError as exc:
        raise TuyaAuthError("Tuya v3.5 AES-GCM authentication failed (check local_key)") from exc
    retcode: int | None = None
    payload = plain
    if has_retcode and len(plain) >= 4 and plain[:1] != b"{":
        retcode = struct.unpack(">I", plain[:4])[0]
        payload = plain[4:]
    return TuyaFrame(seq=seq, cmd=cmd, retcode=retcode, payload=payload, protocol="6699"), data[total:]


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise TuyaConnectionError("connection closed by Tuya plug")
        buf.extend(chunk)
    return bytes(buf)


def recv_frame(
    sock: socket.socket,
    *,
    key: bytes | None = None,
    protocol: str = "6699",
    has_retcode: bool = True,
) -> TuyaFrame:
    """Read and decode one complete Tuya frame from TCP socket."""
    try:
        prefix = _recv_exact(sock, 4)
        if prefix == PREFIX_6699:
            if key is None:
                raise TuyaAuthError("key required to decrypt 6699 frame")
            aad = _recv_exact(sock, 14)
            _unknown, _seq, _cmd, length = struct.unpack(">HIII", aad)
            if length < 28 or length > 65536:
                raise TuyaError(f"invalid 6699 frame length {length}", code="protocol_error")
            rest = _recv_exact(sock, length + 4)
            frame, _ = unpack_6699(prefix + aad + rest, key, has_retcode=has_retcode)
            return frame
        if prefix == PREFIX_55AA:
            head = _recv_exact(sock, 12)
            _seq, _cmd, length = struct.unpack(">III", head)
            if length < 8 or length > 65536:
                raise TuyaError(f"invalid 55aa frame length {length}", code="protocol_error")
            rest = _recv_exact(sock, length)
            hmac_key = key if protocol == "3.4" else None
            frame, _ = unpack_55aa(prefix + head + rest, hmac_key=hmac_key, has_retcode=has_retcode)
            return frame
        raise TuyaError(f"unexpected Tuya frame prefix {prefix.hex()}", code="protocol_error")
    except TimeoutError as exc:
        raise TuyaTimeoutError("timed out waiting for Tuya plug response") from exc
    except OSError as exc:
        raise TuyaConnectionError(f"socket error talking to Tuya plug: {exc}") from exc


# ------------------------------------------------------------------ UDP LAN discovery


def _parse_udp_packet(data: bytes, src_ip: str) -> DiscoveredPlug | None:
    payload_bytes: bytes | None = None
    if data.startswith(PREFIX_6699):
        try:
            frame, _ = unpack_6699(data, UDP_KEY)
            payload_bytes = frame.payload
        except TuyaError:
            return None
    elif data.startswith(PREFIX_55AA):
        try:
            frame, _ = unpack_55aa(data)
        except TuyaError:
            return None
        raw = frame.payload
        if raw.startswith(b"{"):
            payload_bytes = raw
        elif len(raw) >= 16 and len(raw) % 16 == 0:
            try:
                payload_bytes = crypto.aes128_ecb_decrypt(UDP_KEY, raw, unpad=True)
            except crypto.CryptoError:
                return None
    else:
        return None
    if not payload_bytes:
        return None
    idx = payload_bytes.find(b"{")
    if idx < 0:
        return None
    try:
        doc = json.loads(payload_bytes[idx:].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    gw_id = str(doc.get("gwId") or doc.get("id") or "").strip()
    if not gw_id:
        return None
    ip = str(doc.get("ip") or src_ip).strip() or src_ip
    version = str(doc.get("version") or "3.3").strip()
    product_key = str(doc.get("productKey") or "").strip() or None
    uuid = str(doc.get("uuid") or "").strip() or None
    encrypt = bool(doc.get("encrypt", True))
    active = doc.get("active") if isinstance(doc.get("active"), int) else None
    return DiscoveredPlug(
        ip=ip,
        gw_id=gw_id,
        version=version,
        product_key=product_key,
        uuid=uuid,
        encrypt=encrypt,
        active=active,
    )


decode_udp_packet = _parse_udp_packet


def _local_ip_and_broadcast(target_ip: str | None = None) -> tuple[str, list[str]]:
    probe_dst = target_ip or "192.0.2.1"
    local_ip = "0.0.0.0"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((probe_dst, TUYA_TCP_PORT))
            local_ip = s.getsockname()[0]
    except OSError:
        local_ip = "127.0.0.1"
    targets: list[str] = []
    if target_ip:
        targets.append(target_ip)
    targets.append("255.255.255.255")
    return local_ip, targets


def discover_lan(
    *,
    timeout: float = 5.0,
    target_ip: str | None = None,
    broadcast: str | None = None,
) -> list[DiscoveredPlug]:
    """Discover Tuya devices on the local LAN via UDP 6666/6667/7000,
    sending an active v3.5 REQ_DEVINFO (0x25) solicitation on UDP 7000."""
    local_ip, targets = _local_ip_and_broadcast(target_ip)
    if broadcast and broadcast not in targets:
        targets.insert(0, broadcast)
    socks: dict[socket.socket, int] = {}
    try:
        for port in TUYA_UDP_PORTS:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            try:
                s.bind(("", port))
                s.setblocking(False)
                socks[s] = port
            except OSError:
                s.close()

        req_payload = json.dumps({"from": "app", "ip": local_ip}, separators=(",", ":")).encode("utf-8")
        req_pkt = pack_6699(1, CMD_REQ_DEVINFO, req_payload, UDP_KEY)
        sock7000 = next((s for s, p in socks.items() if p == 7000), None)
        if sock7000 is not None:
            for dst in targets:
                try:
                    sock7000.sendto(req_pkt, (dst, 7000))
                except OSError:
                    continue

        found: dict[str, DiscoveredPlug] = {}
        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline and socks:
            remaining = max(0.05, deadline - time.monotonic())
            readable, _, _ = select.select(list(socks), [], [], min(0.25, remaining))
            for s in readable:
                try:
                    data, addr = s.recvfrom(4096)
                except OSError:
                    continue
                if addr[0] == local_ip:
                    continue
                if target_ip and addr[0] != target_ip:
                    continue
                plug = _parse_udp_packet(data, addr[0])
                if plug is not None:
                    found[plug.gw_id] = plug
                    if target_ip and plug.ip == target_ip:
                        return [plug]
        return sorted(found.values(), key=lambda p: (tuple(int(x) for x in p.ip.split(".")) if _is_ipv4(p.ip) else (0,), p.gw_id))
    finally:
        for s in socks:
            s.close()


def _is_ipv4(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False


# ------------------------------------------------------------------ TCP 6668 client


def _parse_dps_payload(raw: bytes, version: str, key: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    text_bytes = raw
    if version == "3.5":
        # 6699 frame was already decrypted by AES-GCM; strip optional "3.5" header if present.
        if text_bytes.startswith(b"3.5"):
            text_bytes = text_bytes[15:]
    elif version == "3.4":
        if not text_bytes.startswith(b"{"):
            try:
                text_bytes = crypto.aes128_ecb_decrypt(key, text_bytes, unpad=True)
            except crypto.CryptoError as exc:
                raise TuyaAuthError("failed to decrypt Tuya v3.4 payload") from exc
        if text_bytes.startswith(b"3.4"):
            text_bytes = text_bytes[15:]
    elif version == "3.3":
        if text_bytes.startswith(b"3.3"):
            text_bytes = text_bytes[15:]
        if not text_bytes.startswith(b"{"):
            try:
                text_bytes = crypto.aes128_ecb_decrypt(key, text_bytes, unpad=True)
            except crypto.CryptoError as exc:
                raise TuyaAuthError("failed to decrypt Tuya v3.3 payload") from exc
    elif version == "3.1":
        if text_bytes.startswith(b"3.1"):
            b64 = text_bytes[19:]
            try:
                text_bytes = crypto.aes128_ecb_decrypt(key, base64.b64decode(b64), unpad=True)
            except (ValueError, crypto.CryptoError) as exc:
                raise TuyaAuthError("failed to decrypt Tuya v3.1 payload") from exc

    idx = text_bytes.find(b"{")
    if idx < 0:
        return {}
    try:
        parsed = json.loads(text_bytes[idx:].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TuyaError("malformed JSON payload from Tuya plug", code="protocol_error") from exc
    if not isinstance(parsed, dict):
        return {}
    # v3.4/v3.5 wrap under {"protocol": 4, "t": ..., "data": {"dps": {...}}} or directly {"dps": {...}}
    data_node = parsed.get("data")
    if isinstance(data_node, dict) and isinstance(data_node.get("dps"), dict):
        return {str(k): v for k, v in data_node["dps"].items()}
    if isinstance(parsed.get("dps"), dict):
        return {str(k): v for k, v in parsed["dps"].items()}
    return {}


class TuyaLocalClient:
    """Short-lived TCP 6668 client supporting Tuya protocol v3.1, v3.3, v3.4, and v3.5.

    Opens a TCP connection per poll/command and closes it immediately afterward
    so Thermite never starves the single-connection Tuya device or blocks other
    local/app controllers (design/device-contract.md Shared Control).
    """

    def __init__(
        self,
        ip: str,
        gw_id: str,
        local_key: str,
        *,
        version: str = "3.5",
        port: int = TUYA_TCP_PORT,
        timeout: float = 4.0,
    ) -> None:
        if version not in SUPPORTED_VERSIONS:
            raise TuyaError(f"unsupported Tuya protocol version {version!r}", code="protocol_error")
        self.ip = ip
        self.gw_id = gw_id
        self.key = validate_local_key(local_key)
        self.version = version
        self.port = int(port)
        self.timeout = float(timeout)
        self._seq = 1

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    def _connect(self) -> socket.socket:
        try:
            sock = socket.create_connection((self.ip, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            return sock
        except TimeoutError as exc:
            raise TuyaTimeoutError(f"timed out connecting to {self.ip}:{self.port}") from exc
        except OSError as exc:
            raise TuyaConnectionError(f"cannot connect to {self.ip}:{self.port}: {exc}") from exc

    def _negotiate_session(self, sock: socket.socket) -> bytes:
        """Perform the 3-step Tuya v3.4/v3.5 session key handshake."""
        local_nonce = os.urandom(16)
        if self.version == "3.5":
            start = pack_6699(self._next_seq(), CMD_SESS_KEY_NEG_START, local_nonce, self.key)
            sock.sendall(start)
            try:
                resp = recv_frame(sock, key=self.key, protocol="3.5")
            except TuyaConnectionError as exc:
                raise TuyaAuthError("Tuya v3.5 plug closed connection during handshake (check local_key)") from exc
            if resp.cmd != CMD_SESS_KEY_NEG_RESP or len(resp.payload) < 48:
                raise TuyaAuthError("unexpected Tuya v3.5 session handshake response")
            remote_nonce = resp.payload[:16]
            remote_hmac = resp.payload[16:48]
            if not hmac.compare_digest(_hmac_sha256(self.key, local_nonce), remote_hmac):
                raise TuyaAuthError("Tuya v3.5 handshake HMAC verification failed")
            finish_payload = _hmac_sha256(self.key, remote_nonce)
            sock.sendall(pack_6699(self._next_seq(), CMD_SESS_KEY_NEG_FINISH, finish_payload, self.key))
            xored = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce, strict=True))
            session_key, _tag = crypto.aes128_gcm_encrypt(self.key, local_nonce[:12], xored, b"")
            return session_key

        # v3.4 (55aa + AES-ECB + HMAC-SHA256)
        enc_nonce = crypto.aes128_ecb_encrypt(self.key, local_nonce, pad=True)
        sock.sendall(pack_55aa(self._next_seq(), CMD_SESS_KEY_NEG_START, enc_nonce, hmac_key=self.key))
        try:
            resp = recv_frame(sock, key=self.key, protocol="3.4")
        except TuyaConnectionError as exc:
            raise TuyaAuthError("Tuya v3.4 plug closed connection during handshake (check local_key)") from exc
        if resp.cmd != CMD_SESS_KEY_NEG_RESP:
            raise TuyaAuthError("unexpected Tuya v3.4 session handshake response")
        try:
            plain = crypto.aes128_ecb_decrypt(self.key, resp.payload, unpad=True)
        except crypto.CryptoError as exc:
            raise TuyaAuthError("failed to decrypt Tuya v3.4 handshake response") from exc
        if len(plain) < 48:
            raise TuyaAuthError("truncated Tuya v3.4 handshake payload")
        remote_nonce = plain[:16]
        remote_hmac = plain[16:48]
        if not hmac.compare_digest(_hmac_sha256(self.key, local_nonce), remote_hmac):
            raise TuyaAuthError("Tuya v3.4 handshake HMAC verification failed")
        finish_plain = _hmac_sha256(self.key, remote_nonce)
        finish_enc = crypto.aes128_ecb_encrypt(self.key, finish_plain, pad=True)
        sock.sendall(pack_55aa(self._next_seq(), CMD_SESS_KEY_NEG_FINISH, finish_enc, hmac_key=self.key))
        xored = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce, strict=True))
        return crypto.aes128_ecb_encrypt(self.key, xored, pad=False)

    def _encode_query(self, session_key: bytes) -> bytes:
        seq = self._next_seq()
        if self.version == "3.5":
            body = json.dumps({}, separators=(",", ":")).encode("utf-8")
            return pack_6699(seq, CMD_DP_QUERY_NEW, body, session_key)
        if self.version == "3.4":
            body = json.dumps({}, separators=(",", ":")).encode("utf-8")
            enc = crypto.aes128_ecb_encrypt(session_key, body, pad=True)
            return pack_55aa(seq, CMD_DP_QUERY_NEW, enc, hmac_key=session_key)
        body = json.dumps({"gwId": self.gw_id, "devId": self.gw_id}, separators=(",", ":")).encode("utf-8")
        if self.version == "3.3":
            enc = crypto.aes128_ecb_encrypt(self.key, body, pad=True)
            return pack_55aa(seq, CMD_DP_QUERY, enc)
        return pack_55aa(seq, CMD_DP_QUERY, body)

    def _encode_control(self, dps: Mapping[str, Any], session_key: bytes, now: int) -> bytes:
        seq = self._next_seq()
        if self.version == "3.5":
            body = json.dumps(
                {"protocol": 5, "t": now, "data": {"dps": dict(dps)}},
                separators=(",", ":"),
            ).encode("utf-8")
            return pack_6699(seq, CMD_CONTROL_NEW, b"3.5" + (b"\x00" * 12) + body, session_key)
        if self.version == "3.4":
            body = json.dumps(
                {"protocol": 5, "t": now, "data": {"dps": dict(dps)}},
                separators=(",", ":"),
            ).encode("utf-8")
            enc = crypto.aes128_ecb_encrypt(session_key, b"3.4" + (b"\x00" * 12) + body, pad=True)
            return pack_55aa(seq, CMD_CONTROL_NEW, enc, hmac_key=session_key)
        body = json.dumps(
            {"devId": self.gw_id, "uid": self.gw_id, "t": str(now), "dps": dict(dps)},
            separators=(",", ":"),
        ).encode("utf-8")
        if self.version == "3.3":
            enc = crypto.aes128_ecb_encrypt(self.key, body, pad=True)
            return pack_55aa(seq, CMD_CONTROL, b"3.3" + (b"\x00" * 12) + enc)
        # v3.1
        b64 = base64.b64encode(crypto.aes128_ecb_encrypt(self.key, body, pad=True))
        sig_input = b"data=" + b64 + b"||lpv=3.1||" + self.key
        sig = hashlib.md5(sig_input).hexdigest()[8:24].encode("ascii")
        return pack_55aa(seq, CMD_CONTROL, b"3.1" + sig + b64)

    def _encode_updatedps(self, dp_ids: Sequence[int], session_key: bytes) -> bytes:
        seq = self._next_seq()
        body = json.dumps({"dpId": list(dp_ids)}, separators=(",", ":")).encode("utf-8")
        if self.version == "3.5":
            return pack_6699(seq, CMD_UPDATEDPS, body, session_key)
        if self.version == "3.4":
            enc = crypto.aes128_ecb_encrypt(session_key, body, pad=True)
            return pack_55aa(seq, CMD_UPDATEDPS, enc, hmac_key=session_key)
        if self.version == "3.3":
            enc = crypto.aes128_ecb_encrypt(self.key, body, pad=True)
            return pack_55aa(seq, CMD_UPDATEDPS, enc)
        return pack_55aa(seq, CMD_UPDATEDPS, body)

    def status(self, *, refresh_dps: Sequence[int] = ()) -> dict[str, Any]:
        """Query current DPS dictionary from the plug over local TCP 6668."""
        with self._connect() as sock:
            session_key = self._negotiate_session(sock) if self.version in ("3.4", "3.5") else self.key
            if refresh_dps:
                try:
                    sock.sendall(self._encode_updatedps(refresh_dps, session_key))
                except OSError:
                    pass
            sock.sendall(self._encode_query(session_key))
            frame = recv_frame(sock, key=session_key, protocol=self.version)
            return _parse_dps_payload(frame.payload, self.version, session_key)

    def set_dps(self, dps: Mapping[str, Any], *, now: int | None = None) -> dict[str, Any]:
        """Send a DPS control write and return the plug's status update / fresh query."""
        ts = int(time.time()) if now is None else int(now)
        with self._connect() as sock:
            session_key = self._negotiate_session(sock) if self.version in ("3.4", "3.5") else self.key
            sock.sendall(self._encode_control(dps, session_key, ts))
            # Tuya plugs respond with an ACK (often empty payload) followed by a CMD_STATUS push.
            # Read up to 2 frames cleanly; if none carries DPS, issue an explicit DP_QUERY.
            reported: dict[str, Any] = {}
            for _ in range(2):
                try:
                    frame = recv_frame(sock, key=session_key, protocol=self.version)
                except TuyaTimeoutError:
                    break
                parsed = _parse_dps_payload(frame.payload, self.version, session_key)
                if parsed:
                    reported.update(parsed)
                    if all(str(k) in reported for k in dps):
                        break
            if not all(str(k) in reported for k in dps):
                sock.sendall(self._encode_query(session_key))
                frame = recv_frame(sock, key=session_key, protocol=self.version)
                reported.update(_parse_dps_payload(frame.payload, self.version, session_key))
            return reported


# ------------------------------------------------------------------ DP decoding


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def decode_plug_dps(dps: Mapping[str, Any], spec: PlugSpec | None = None) -> PlugReading:
    """Normalize raw Tuya DPS dictionary into typed smart-plug readings.

    Unreported metering DPs stay None (never coerced to 0.0).
    """
    cfg = spec or PlugSpec()
    raw_switch = dps.get(cfg.switch_dp)
    switch_on = raw_switch if isinstance(raw_switch, bool) else None

    raw_power = _finite_number(dps.get(cfg.power_dp))
    power_watts = round(raw_power / cfg.power_scale, 2) if raw_power is not None and cfg.power_scale > 0 else None

    raw_current = _finite_number(dps.get(cfg.current_dp))
    current_amps = round(raw_current / cfg.current_scale, 3) if raw_current is not None and cfg.current_scale > 0 else None

    raw_voltage = _finite_number(dps.get(cfg.voltage_dp))
    voltage_volts = round(raw_voltage / cfg.voltage_scale, 1) if raw_voltage is not None and cfg.voltage_scale > 0 else None

    raw_energy = _finite_number(dps.get(cfg.energy_dp))
    energy_kwh = round(raw_energy / cfg.energy_scale, 3) if raw_energy is not None and cfg.energy_scale > 0 else None

    raw_countdown = dps.get(cfg.countdown_dp)
    countdown_s = int(raw_countdown) if type(raw_countdown) is int and raw_countdown >= 0 else None

    raw_relay = dps.get(cfg.relay_status_dp)
    relay_status = str(raw_relay) if isinstance(raw_relay, str) and raw_relay.strip() else None

    return PlugReading(
        switch_on=switch_on,
        power_watts=power_watts,
        current_amps=current_amps,
        voltage_volts=voltage_volts,
        energy_kwh=energy_kwh,
        countdown_s=countdown_s,
        relay_status=relay_status,
        dps=dict(dps),
    )


# ------------------------------------------------------------------ Optional one-time Tuya Cloud key lookup


def _cloud_sign(
    access_id: str,
    access_secret: str,
    method: str,
    path_with_query: str,
    *,
    body: bytes = b"",
    token: str = "",
    t_ms: str,
    nonce: str = "",
) -> str:
    content_hash = hashlib.sha256(body).hexdigest()
    string_to_sign = f"{method.upper()}\n{content_hash}\n\n{path_with_query}"
    payload = f"{access_id}{token}{t_ms}{nonce}{string_to_sign}"
    return hmac.new(access_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest().upper()


def _cloud_request(
    base_url: str,
    access_id: str,
    access_secret: str,
    path: str,
    *,
    token: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    t_ms = str(int(time.time() * 1000))
    sign = _cloud_sign(access_id, access_secret, "GET", path, token=token, t_ms=t_ms)
    headers = {
        "client_id": access_id,
        "sign": sign,
        "t": t_ms,
        "sign_method": "HMAC-SHA256",
        "Accept": "application/json",
    }
    if token:
        headers["access_token"] = token
    req = urllib.request.Request(f"{base_url.rstrip('/')}{path}", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read(1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise TuyaError(f"Tuya Cloud HTTP {exc.code}", code="cloud_error") from exc
    except (OSError, ValueError) as exc:
        raise TuyaError(f"Tuya Cloud request failed: {exc}", code="cloud_error") from exc
    if not isinstance(doc, dict) or not doc.get("success"):
        msg = str(doc.get("msg") if isinstance(doc, dict) else "unexpected cloud response")
        raise TuyaAuthError(f"Tuya Cloud rejected request: {msg}")
    result = doc.get("result")
    return result if isinstance(result, dict) else {}


def fetch_local_key_from_cloud(
    *,
    access_id: str,
    access_secret: str,
    gw_id: str,
    region: str = "us",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """One-time helper to fetch a Tuya device's `local_key` (plus name/model/category)
    from the Tuya IoT OpenAPI v2.0 so runtime control stays 100% local LAN."""
    base_url = CLOUD_REGIONS.get(region.lower())
    if base_url is None:
        raise TuyaError(f"unknown Tuya cloud region {region!r} (choices: {', '.join(sorted(CLOUD_REGIONS))})")
    token_res = _cloud_request(base_url, access_id, access_secret, "/v1.0/token?grant_type=1", timeout=timeout)
    token = str(token_res.get("access_token") or "")
    if not token:
        raise TuyaAuthError("Tuya Cloud did not return an access_token")
    dev_path = f"/v1.0/devices/{urllib.parse.quote(gw_id, safe='')}"
    info = _cloud_request(base_url, access_id, access_secret, dev_path, token=token, timeout=timeout)
    local_key = str(info.get("local_key") or "")
    if not local_key:
        raise TuyaAuthError("Tuya Cloud returned no local_key for that device ID")
    return {
        "gw_id": gw_id,
        "local_key": local_key,
        "name": str(info.get("name") or ""),
        "product_name": str(info.get("product_name") or ""),
        "product_id": str(info.get("product_id") or ""),
        "category": str(info.get("category") or ""),
        "model": str(info.get("model") or ""),
        "online": bool(info.get("online", False)),
    }
