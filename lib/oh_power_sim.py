"""In-process Tuya Local v3.1/v3.3/v3.4/v3.5 TCP smart-plug simulator for
offline protocol, daemon, integration, and end-to-end tests.

Binds strictly to 127.0.0.1 with an ephemeral port and speaks authentic Tuya
55aa/6699 framing (including v3.4/v3.5 3-way session key negotiation).
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
import hashlib
import hmac
import json
import os
import socket
import struct
import threading
import time
from typing import Any

from oh_power import tuya_crypto as crypto
from oh_power import tuya_local as tuya


class FakeTuyaPlugServer:
    """Stateful fake Tuya smart plug listening on 127.0.0.1:<ephemeral>."""

    def __init__(
        self,
        *,
        gw_id: str = "eb00000000000000demo01",
        local_key: str = "0123456789abcdef",
        version: str = "3.5",
        initial_dps: Mapping[str, Any] | None = None,
        fault_mode: str | None = None,
        reject_writes: bool = False,
        ignore_writes: bool = False,
    ) -> None:
        self.gw_id = gw_id
        self.local_key = local_key
        self.key_bytes = tuya.validate_local_key(local_key)
        self.version = version
        self.dps: dict[str, Any] = dict(
            initial_dps
            if initial_dps is not None
            else {"1": False, "18": 0, "19": 0, "20": 1204, "17": 125}
        )
        self.fault_mode = fault_mode  # None | "close" | "timeout" | "bad_hmac" | "drop_after_write"
        self.reject_writes = reject_writes
        self.ignore_writes = ignore_writes
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.host: str = "127.0.0.1"
        self.port: int = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def __enter__(self) -> FakeTuyaPlugServer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _pack_reply(self, seq: int, cmd: int, payload: bytes, session_key: bytes, *, retcode: int = 0) -> bytes:
        with_rc = struct.pack(">I", retcode) + payload
        if self.version == "3.5":
            return tuya.pack_6699(seq, cmd, with_rc, session_key)
        if self.version == "3.4":
            enc = crypto.aes128_ecb_encrypt(session_key, payload, pad=True) if payload else b""
            return tuya.pack_55aa(seq, cmd, struct.pack(">I", retcode) + enc, hmac_key=session_key)
        if self.version == "3.3":
            enc = crypto.aes128_ecb_encrypt(self.key_bytes, payload, pad=True) if payload else b""
            return tuya.pack_55aa(seq, cmd, struct.pack(">I", retcode) + enc)
        return tuya.pack_55aa(seq, cmd, struct.pack(">I", retcode) + payload)

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(2.0)
            if self.fault_mode == "close":
                return
            if self.fault_mode == "timeout":
                time.sleep(0.6)
                return
            session_key = self.key_bytes
            remote_nonce = os.urandom(16)
            try:
                while not self._stop.is_set():
                    try:
                        frame = tuya.recv_frame(conn, key=session_key, protocol=self.version, has_retcode=False)
                    except (tuya.TuyaError, OSError):
                        break
                    if frame.cmd == tuya.CMD_SESS_KEY_NEG_START:
                        local_nonce = frame.payload
                        if self.version == "3.4":
                            local_nonce = crypto.aes128_ecb_decrypt(self.key_bytes, frame.payload, unpad=True)
                        local_nonce = local_nonce[:16]
                        tag = hmac.new(self.key_bytes, local_nonce, hashlib.sha256).digest()
                        if self.fault_mode == "bad_hmac":
                            tag = b"\x00" * 32
                        resp_body = remote_nonce + tag
                        if self.version == "3.5":
                            conn.sendall(tuya.pack_6699(frame.seq, tuya.CMD_SESS_KEY_NEG_RESP, struct.pack(">I", 0) + resp_body, self.key_bytes))
                            xored = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce, strict=True))
                            new_key, _t = crypto.aes128_gcm_encrypt(self.key_bytes, local_nonce[:12], xored, b"")
                        else:
                            enc = crypto.aes128_ecb_encrypt(self.key_bytes, resp_body, pad=True)
                            conn.sendall(tuya.pack_55aa(frame.seq, tuya.CMD_SESS_KEY_NEG_RESP, struct.pack(">I", 0) + enc, hmac_key=self.key_bytes))
                            xored = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce, strict=True))
                            new_key = crypto.aes128_ecb_encrypt(self.key_bytes, xored, pad=False)
                        # Expect SESS_KEY_NEG_FINISH
                        fin = tuya.recv_frame(conn, key=self.key_bytes, protocol=self.version, has_retcode=False)
                        if fin.cmd != tuya.CMD_SESS_KEY_NEG_FINISH:
                            break
                        fin_body = fin.payload if self.version == "3.5" else crypto.aes128_ecb_decrypt(self.key_bytes, fin.payload, unpad=True)
                        expected_fin = hmac.new(self.key_bytes, remote_nonce, hashlib.sha256).digest()
                        if not hmac.compare_digest(fin_body[:32], expected_fin):
                            break
                        session_key = new_key
                        continue

                    if frame.cmd in (tuya.CMD_DP_QUERY, tuya.CMD_DP_QUERY_NEW):
                        with self._lock:
                            self.requests.append({"cmd": "query"})
                            snap = dict(self.dps)
                        if self.version in ("3.4", "3.5"):
                            body = json.dumps({"dps": snap}, separators=(",", ":")).encode("utf-8")
                        else:
                            body = json.dumps({"devId": self.gw_id, "dps": snap}, separators=(",", ":")).encode("utf-8")
                        conn.sendall(self._pack_reply(frame.seq, frame.cmd, body, session_key))
                        continue

                    if frame.cmd in (tuya.CMD_CONTROL, tuya.CMD_CONTROL_NEW):
                        incoming = self._decode_incoming_dps(frame.payload, session_key)
                        with self._lock:
                            self.requests.append({"cmd": "control", "dps": incoming})
                            if not self.reject_writes and not self.ignore_writes:
                                self.dps.update(incoming)
                                # Simulate realistic aerator power draw when DP 1 toggles if metered
                                if "1" in incoming and "19" in self.dps:
                                    if incoming["1"]:
                                        self.dps["19"] = 4850  # 485.0 W
                                        self.dps["18"] = 4030  # 4.030 A
                                    else:
                                        self.dps["19"] = 0
                                        self.dps["18"] = 0
                            snap = dict(self.dps)
                        if self.fault_mode == "drop_after_write":
                            return
                        if self.reject_writes:
                            conn.sendall(self._pack_reply(frame.seq, frame.cmd, b"", session_key, retcode=1))
                            continue
                        # ACK + status push
                        conn.sendall(self._pack_reply(frame.seq, frame.cmd, b"", session_key))
                        body = json.dumps({"dps": snap}, separators=(",", ":")).encode("utf-8")
                        conn.sendall(self._pack_reply(frame.seq + 1, tuya.CMD_STATUS, body, session_key))
                        continue

                    if frame.cmd == tuya.CMD_UPDATEDPS:
                        with self._lock:
                            self.requests.append({"cmd": "updatedps"})
                        continue
            except Exception:
                return

    def _decode_incoming_dps(self, raw: bytes, session_key: bytes) -> dict[str, Any]:
        buf = raw
        if self.version == "3.5":
            if buf.startswith(b"3.5"):
                buf = buf[15:]
        elif self.version == "3.4":
            buf = crypto.aes128_ecb_decrypt(session_key, buf, unpad=True)
            if buf.startswith(b"3.4"):
                buf = buf[15:]
        elif self.version == "3.3":
            if buf.startswith(b"3.3"):
                buf = buf[15:]
            buf = crypto.aes128_ecb_decrypt(self.key_bytes, buf, unpad=True)
        elif self.version == "3.1":
            if buf.startswith(b"3.1"):
                buf = crypto.aes128_ecb_decrypt(self.key_bytes, base64.b64decode(buf[19:]), unpad=True)
        parsed = json.loads(buf[buf.find(b"{") :].decode("utf-8"))
        if isinstance(parsed.get("data"), dict) and isinstance(parsed["data"].get("dps"), dict):
            return {str(k): v for k, v in parsed["data"]["dps"].items()}
        if isinstance(parsed.get("dps"), dict):
            return {str(k): v for k, v in parsed["dps"].items()}
        return {}
