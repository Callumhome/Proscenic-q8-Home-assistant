"""Live map over Tuya P2P (LAN only) for the Proscenic Q8.

Adapted from the MIT-licensed Tkd-Alex/tuya-vacuum-local project
(https://github.com/Tkd-Alex/tuya-vacuum-local, custom_components/
tuya_vacuum/p2p.py and the LocalLink in coordinator.py), developed on a
Philips HomeRun 3000. The Q8 shows the same symptoms that project solved:
cloud realtime-map is empty and live position only streams over Tuya P2P.
Transport compatibility with the Q8 is being verified stage by stage; see
docs/p2p-live-map-plan.md.

How it works:

* signalling: JSON offer/answer/candidate messages in Tuya local-protocol
  frames, command 0x20 (IPC_LAN_302), on a persistent local session;
* ICE: plain STUN checks on host candidates; the robot is the controlling
  agent and nominates us with USE-CANDIDATE. Nomination is only accepted
  from the robot's IP with a valid MESSAGE-INTEGRITY, because the auth
  hash is sent over the resulting channel;
* transport: KCP (stream mode) over UDP; each segment payload is
  IV || AES-128-CBC(session key, PKCS7(plaintext)) and each packet ends
  with a 20-byte HMAC-SHA1 tag;
* application: on conv 0 authenticate as "admin" with
  md5(p2p_password + "||" + local_key), query the "ipc_sweeper_robot"
  album, then download map/cleanPath/navPath *.stream files on conv 5;
  the robot pushes them roughly every 3 s.

Safety: manual start/stop only. The local link never sends datapoint-set
or robot commands — only a status query, heartbeats, and 0x20 signalling.
Credentials, SDP, ICE passwords/candidates, the auth hash, and the
session key are never logged or returned by the status API.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import queue
import secrets
import select
import socket
import string
import struct
import threading
import time
import zlib
from typing import Any, Callable

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

CMD_LAN_302 = 0x20
MAGIC = 0x12345678
ALBUM = b"ipc_sweeper_robot"
STREAM_FILES = (b"map.bin.stream", b"cleanPath.bin.stream", b"navPath.bin.stream")
DATA_CONV = 5
STUN_MAGIC = 0x2112A442
ICE_TIMEOUT = 10.0
DATA_TIMEOUT = 15.0
P2P_USER_ID = "proscenic_q8_addon"  # the robot does not check the user id

# Signalling frames carry the bare encrypted JSON (no "3.3" version header).
try:
    import tinytuya

    if CMD_LAN_302 not in tinytuya.NO_PROTOCOL_HEADER_CMDS:
        tinytuya.NO_PROTOCOL_HEADER_CMDS.append(CMD_LAN_302)
except Exception:  # pragma: no cover - tinytuya is a hard dependency
    tinytuya = None  # type: ignore[assignment]


def auth_hash(p2p_password: str, local_key: str) -> str:
    return hashlib.md5(f"{p2p_password}||{local_key}".encode()).hexdigest()


def _rnd(n: int) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _local_ip_towards(ip: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ip, 9))
        return s.getsockname()[0]
    finally:
        s.close()


# ── STUN ────────────────────────────────────────────────────────────


def stun_build(mtype: int, txid: bytes, attrs: list[tuple[int, bytes]], mi_key: bytes) -> bytes:
    body = b""
    for t, v in attrs:
        body += struct.pack(">HH", t, len(v)) + v + b"\0" * (-len(v) % 4)
    hdr = struct.pack(">HHI", mtype, len(body) + 24, STUN_MAGIC) + txid
    body += struct.pack(">HH", 0x0008, 20) + hmac.new(mi_key, hdr + body, "sha1").digest()
    hdr = struct.pack(">HHI", mtype, len(body) + 8, STUN_MAGIC) + txid
    fp = (zlib.crc32(hdr + body) ^ 0x5354554E) & 0xFFFFFFFF
    body += struct.pack(">HHI", 0x8028, 4, fp)
    return struct.pack(">HHI", mtype, len(body), STUN_MAGIC) + txid + body


def stun_parse(data: bytes) -> tuple[int, bytes, dict[int, bytes]] | None:
    if len(data) < 20:
        return None
    mtype, length, magic = struct.unpack(">HHI", data[:8])
    if magic != STUN_MAGIC or mtype & 0xC000:
        return None
    attrs: dict[int, bytes] = {}
    i = 20
    while i + 4 <= min(len(data), 20 + length):
        t, ln = struct.unpack(">HH", data[i:i + 4])
        attrs[t] = data[i + 4:i + 4 + ln]
        i += 4 + ln + (-ln % 4)
    return mtype, data[8:20], attrs


def stun_integrity_ok(data: bytes, key: bytes) -> bool:
    """Verify MESSAGE-INTEGRITY (RFC 5389 15.4) of a STUN message with ``key``."""
    if len(data) < 20:
        return False
    i = 20
    length = struct.unpack(">H", data[2:4])[0]
    while i + 4 <= min(len(data), 20 + length):
        t, ln = struct.unpack(">HH", data[i:i + 4])
        if t == 0x0008 and ln == 20:
            # Length field must cover everything up to and including this attribute.
            hdr = data[:2] + struct.pack(">H", i + 24 - 20) + data[4:20]
            expected = hmac.new(key, hdr + data[20:i], "sha1").digest()
            return hmac.compare_digest(expected, data[i + 4:i + 24])
        i += 4 + ln + (-ln % 4)
    return False


def _xor_mapped(ip: str, port: int) -> bytes:
    raw = bytes(a ^ b for a, b in zip(socket.inet_aton(ip), struct.pack(">I", STUN_MAGIC)))
    return struct.pack(">BBH", 0, 1, port ^ (STUN_MAGIC >> 16)) + raw


# ── crypto + KCP ────────────────────────────────────────────────────


class _Crypto:
    def __init__(self, key: bytes) -> None:
        self.key = key

    def encrypt(self, plain: bytes) -> bytes:
        iv = os.urandom(16)
        padder = padding.PKCS7(128).padder()
        data = padder.update(plain) + padder.finalize()
        enc = Cipher(algorithms.AES(self.key), modes.CBC(iv)).encryptor()
        return iv + enc.update(data) + enc.finalize()

    def decrypt(self, blob: bytes) -> bytes:
        dec = Cipher(algorithms.AES(self.key), modes.CBC(blob[:16])).decryptor()
        plain = dec.update(blob[16:]) + dec.finalize()
        return plain[:-plain[-1]] if plain and plain[-1] <= 16 else plain

    def tag(self, data: bytes) -> bytes:
        return hmac.new(self.key, data, "sha1").digest()


class _Conv:
    def __init__(self) -> None:
        self.snd_nxt = 0
        self.rcv_nxt = 0
        self.unacked: dict[int, tuple[float, bytes]] = {}
        self.rcv_buf: dict[int, bytes] = {}
        self.stream = bytearray()


class _Kcp:
    """Just enough KCP: stream mode, immediate ACKs, fixed-interval resend."""

    MSS = 1024
    KCP_PUSH, KCP_ACK = 0x51, 0x52

    def __init__(self, crypto: _Crypto, sendto: Callable[[bytes], None]) -> None:
        self._c = crypto
        self._sendto = sendto
        self._t0 = time.monotonic()
        self.convs: dict[int, _Conv] = {}

    def conv(self, n: int) -> _Conv:
        return self.convs.setdefault(n, _Conv())

    def _packet(self, conv: int, cmd: int, ts: int, sn: int, una: int, payload: bytes = b"") -> bytes:
        data = struct.pack("<IBBHIIII", conv, cmd, 0, 0x200, ts, sn, una, len(payload)) + payload
        return data + self._c.tag(data)

    def send(self, conv_n: int, data: bytes) -> None:
        cv = self.conv(conv_n)
        for i in range(0, len(data), self.MSS):
            ts = int((time.monotonic() - self._t0) * 1000) & 0xFFFFFFFF
            pkt = self._packet(conv_n, self.KCP_PUSH, ts, cv.snd_nxt, cv.rcv_nxt,
                               self._c.encrypt(data[i:i + self.MSS]))
            cv.unacked[cv.snd_nxt] = (time.monotonic(), pkt)
            cv.snd_nxt += 1
            self._sendto(pkt)

    def input(self, d: bytes) -> bool:
        """Feed one UDP datagram. Returns True if it carried new stream data."""
        if len(d) < 44:
            return False
        conv, cmd, _frg, _wnd, ts, sn, una, ln = struct.unpack("<IBBHIIII", d[:24])
        if cmd not in (self.KCP_PUSH, self.KCP_ACK) or len(d) < 44 + ln:
            return False
        if not hmac.compare_digest(self._c.tag(d[:24 + ln]), d[24 + ln:44 + ln]):
            _LOGGER.debug("P2P: dropping packet with bad tag")
            return False
        cv = self.conv(conv)
        for s in [s for s in cv.unacked if s < una]:
            del cv.unacked[s]
        if cmd == self.KCP_ACK:
            cv.unacked.pop(sn, None)
            return False
        new = False
        if sn >= cv.rcv_nxt and sn not in cv.rcv_buf:
            try:
                cv.rcv_buf[sn] = self._c.decrypt(d[24:24 + ln])
            except Exception:
                return False
        while cv.rcv_nxt in cv.rcv_buf:
            cv.stream += cv.rcv_buf.pop(cv.rcv_nxt)
            cv.rcv_nxt += 1
            new = True
        self._sendto(self._packet(conv, self.KCP_ACK, ts, sn, cv.rcv_nxt))
        return new

    def resend(self) -> None:
        now = time.monotonic()
        for cv in self.convs.values():
            for sn, (sent, pkt) in list(cv.unacked.items()):
                if now - sent > 0.3:
                    cv.unacked[sn] = (now, pkt)
                    self._sendto(pkt)


# ── application messages ────────────────────────────────────────────


def _ctl_header(cmd: int, sub: int, typ: int, body_len: int) -> bytes:
    return struct.pack("<IHHIHHI", MAGIC, cmd, sub, 0, 100, typ, body_len)


def msg_auth(pw_hash: str) -> bytes:
    return struct.pack("<II", MAGIC, 0) + b"admin".ljust(32, b"\0") + pw_hash.encode().ljust(64, b"\0")


def msg_query() -> bytes:
    body = b"\xff\xff\xff\xff" + ALBUM.ljust(112, b"\0")
    return _ctl_header(5, 0, 12, len(body)) + body


def msg_download(files=STREAM_FILES, conv: int = DATA_CONV) -> bytes:
    body = struct.pack("<II", conv, 0) + ALBUM.ljust(52, b"\0") + struct.pack("<I", len(files))
    body += b"".join(f.ljust(48, b"\0") for f in files)
    return _ctl_header(6, 1, 13, len(body)) + body


# ── persistent local session (signalling transport) ─────────────────


class LocalLink(threading.Thread):
    """Persistent local Tuya session used only for P2P signalling.

    Sends a status query on connect, heartbeats, and queued cmd 0x20
    signalling frames. It never sends datapoint-set or robot commands.
    Incoming 0x20 messages go to ``on_signal``; datapoint updates are
    cached in ``dps`` for status reporting.
    """

    def __init__(
        self,
        device_id: str,
        device_ip: str,
        local_key: str,
        version: float = 3.3,
        on_state: Callable[[bool, str | None], None] | None = None,
    ) -> None:
        super().__init__(name="q8_local_link", daemon=True)
        self._device_id = device_id
        self._device_ip = device_ip
        self._local_key = local_key
        self._version = version
        self._on_state = on_state
        self._stop = threading.Event()
        self._queue: queue.Queue[dict] = queue.Queue()
        self.connected = False
        self.dps: dict[str, Any] = {}
        self.on_signal: Callable[[dict], None] | None = None

    def stop(self) -> None:
        self._stop.set()

    def send_signal(self, msg: dict) -> None:
        """Queue a P2P signalling message (cmd 0x20) on the local session."""
        if not self.connected:
            raise ConnectionError("local session not connected")
        self._queue.put(msg)

    def _device(self):
        dev = tinytuya.Device(
            self._device_id,
            self._device_ip,
            self._local_key,
            version=self._version,
            connection_timeout=5,
            connection_retry_limit=1,
            connection_retry_delay=0,
        )
        dev.set_socketTimeout(5)
        return dev

    def run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            dev = self._device()
            dev.set_socketPersistent(True)
            try:
                status = dev.status()
                if not status or "dps" not in status:
                    raise ConnectionError("local session status query failed")
                self.connected = True
                backoff = 2.0
                self.dps = dict(status["dps"])
                if self._on_state:
                    self._on_state(True, None)
                dev.set_socketTimeout(1)
                last_hb = time.monotonic()
                while not self._stop.is_set():
                    self._drain(dev)
                    msg = dev.receive()
                    if msg and "header" in msg:
                        if self.on_signal:
                            self.on_signal(msg)
                    elif msg and "dps" in msg:
                        self.dps.update(msg["dps"])
                    elif msg and msg.get("Err") in ("901", "905"):
                        raise ConnectionError("local session dropped by device")
                    if time.monotonic() - last_hb > 9:
                        dev.heartbeat(nowait=True)
                        last_hb = time.monotonic()
            except Exception as err:  # noqa: BLE001
                if self.connected:
                    _LOGGER.warning("Q8 local session lost: %s", type(err).__name__)
                self.connected = False
                if self._on_state and not self._stop.is_set():
                    self._on_state(False, f"{type(err).__name__}: {err}")
            finally:
                try:
                    dev.close()
                except Exception:  # noqa: BLE001
                    pass
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 30.0)

    def _drain(self, dev) -> None:
        while True:
            try:
                msg = self._queue.get_nowait()
            except queue.Empty:
                return
            raw = json.dumps(msg, separators=(",", ":")).encode()
            dev._send_receive(
                tinytuya.MessagePayload(CMD_LAN_302, raw), getresponse=False
            )


# ── P2P session ─────────────────────────────────────────────────────


class P2PSession(threading.Thread):
    """Keeps a live P2P session open and reports the streamed files.

    ``send_signal(dict)`` delivers signalling over the local session;
    incoming 0x20 messages are handed to :meth:`signal_in`.
    ``on_file(name, data)`` and ``on_stage(stage, error)`` are called from
    this thread. Retries with backoff until stopped; each attempt is
    bounded by ICE_TIMEOUT / DATA_TIMEOUT.
    """

    def __init__(
        self,
        device_id: str,
        device_ip: str,
        pw_hash: str,
        send_signal: Callable[[dict], None],
        on_file: Callable[[str, bytes], None],
        on_stage: Callable[[str, str | None], None] | None = None,
        udp_port: int = 0,
    ) -> None:
        super().__init__(name="q8_p2p_live", daemon=True)
        self._dev = device_id
        self._ip = device_ip
        self._hash = pw_hash
        self._send_signal = send_signal
        self._on_file = on_file
        self._on_stage = on_stage
        self._udp_port = udp_port
        self._stop = threading.Event()
        self._signals: queue.Queue[dict] = queue.Queue()
        self.connected = False
        self.stage = "idle"

    def stop(self) -> None:
        self._stop.set()

    def signal_in(self, msg: dict) -> None:
        self._signals.put(msg)

    def _set_stage(self, stage: str, error: str | None = None) -> None:
        self.stage = stage
        if self._on_stage:
            self._on_stage(stage, error)

    def run(self) -> None:
        backoff = 3.0
        while not self._stop.is_set():
            try:
                if self._session():
                    backoff = 3.0
            except Exception as err:  # noqa: BLE001
                stage = self.stage if self.stage not in ("idle", "error") else "signalling"
                self._set_stage("error", f"{stage}: {type(err).__name__}: {err}")
                _LOGGER.debug("P2P session error at %s: %s", stage, type(err).__name__)
            self.connected = False
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 60.0)

    def _session(self) -> bool:
        """Run one session. Returns True if data was received."""
        while not self._signals.empty():
            self._signals.get_nowait()
        self._set_stage("signalling")
        my_ip = _local_ip_towards(self._ip)
        ufrag, pwd, key = _rnd(4), _rnd(24), _rnd(16)
        crypto = _Crypto(key.encode())
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind((my_ip, self._udp_port))
        now = int(time.time())
        sid = f"{self._dev}{now}{_rnd(8)}"
        header = {"from": P2P_USER_ID, "to": self._dev, "sessionid": sid, "moto_id": "",
                  "trace_id": f"ipc_p2p_android_{self._dev}_{now * 1000}", "is_pre": 0,
                  "p2p_skill": 1603, "security_level": 3, "path": "lan"}
        sdp = (
            f"v=0\r\no=- {now} 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\na=group:BUNDLE imm0\r\n"
            f"a=msid-semantic: WMS {sid}\r\nm=application 9 imm 6001\r\nc=IN IP4 0.0.0.0\r\n"
            f"a=rtcp:9 IN IP4 0.0.0.0\r\na=ice-ufrag:{ufrag}\r\na=ice-pwd:{pwd}\r\n"
            f"a=ice-options:trickle\r\na=aes-key:{key.encode().hex()}\r\na=mid:imm0\r\n"
            f"a=rtpmap:6001 AES/KCP 330\r\na=ssrc:0 cname:{P2P_USER_ID}\r\n"
        )
        # A non-empty ICE server list is required or the robot gathers no candidates.
        self._send_signal({"header": {**header, "type": "offer"},
                           "msg": {"sdp": sdp, "preconnect": True, "tcp_token": {}, "log": {},
                                   "token": [{"urls": f"stun:{my_ip}:3478"}]}})
        self._send_signal({"header": {**header, "type": "candidate"},
                           "msg": {"candidate": f"a=candidate:1 1 UDP 2130706431 {my_ip} "
                                                f"{udp.getsockname()[1]} typ host\r\n"}})
        self._set_stage("ice")
        peer: tuple[str, int] | None = None
        kcp = _Kcp(crypto, lambda b: udp.sendto(b, peer))
        r_ufrag = r_pwd = None
        r_cands: list[tuple[str, int]] = []
        tiebreak = os.urandom(8)
        started = last_check = time.monotonic()
        last_data = 0.0
        partial: dict[str, list[bytes]] = {}
        got_data = False
        try:
            while not self._stop.is_set():
                now_m = time.monotonic()
                if peer is None and now_m - started > ICE_TIMEOUT:
                    raise TimeoutError(
                        "ICE timeout: no nomination from the robot "
                        "(check UDP both ways between HA host and Q8)"
                    )
                if peer is not None and now_m - max(last_data, started) > DATA_TIMEOUT:
                    raise TimeoutError("no streamed data after connecting")
                while not self._signals.empty():
                    msg = self._signals.get_nowait()
                    hdr = msg.get("header", {})
                    if hdr.get("sessionid") != sid:
                        continue
                    typ, body = hdr.get("type"), msg.get("msg") or {}
                    if typ == "answer":
                        for line in body.get("sdp", "").split("\r\n"):
                            if line.startswith("a=ice-ufrag:"):
                                r_ufrag = line.split(":", 1)[1]
                            elif line.startswith("a=ice-pwd:"):
                                r_pwd = line.split(":", 1)[1]
                    elif typ == "candidate":
                        c = body.get("candidate", "").split()
                        if len(c) >= 8 and c[7] == "host" and "." in c[4]:
                            try:
                                r_cands.append((c[4], int(c[5])))
                            except ValueError:
                                pass
                    elif typ == "disconnect":
                        raise ConnectionError("robot closed the P2P session")
                # Our checks (controlled role) keep NAT/consent state fresh.
                if peer is None and r_pwd and r_cands and now_m - last_check > 0.2:
                    last_check = now_m
                    for cand in r_cands:
                        attrs = [(0x0006, f"{r_ufrag}:{ufrag}".encode()),
                                 (0x0024, struct.pack(">I", 1853824767)),
                                 (0x8029, tiebreak)]
                        udp.sendto(stun_build(0x0001, os.urandom(12), attrs, r_pwd.encode()), cand)
                if peer is not None:
                    kcp.resend()
                ready, _, _ = select.select([udp], [], [], 0.1)
                if not ready:
                    continue
                data, addr = udp.recvfrom(65536)
                stun = stun_parse(data)
                if stun:
                    mtype, txid, attrs = stun
                    if mtype == 0x0001:
                        # Only the robot knows our ice-pwd (it travelled encrypted on
                        # the local session): drop checks that are not from it,
                        # otherwise any LAN host could get itself nominated and
                        # receive the auth hash.
                        if (addr[0] != self._ip or r_ufrag is None
                                or attrs.get(0x0006) != f"{ufrag}:{r_ufrag}".encode()
                                or not stun_integrity_ok(data, pwd.encode())):
                            _LOGGER.debug("P2P: ignoring unauthenticated STUN request")
                            continue
                        udp.sendto(stun_build(0x0101, txid, [(0x0020, _xor_mapped(*addr))],
                                              pwd.encode()), addr)
                        if peer is None and 0x0025 in attrs:  # nominated by the robot
                            peer = addr
                            self.connected = True
                            self._set_stage("connected")
                            kcp.send(0, msg_auth(self._hash))
                            kcp.send(0, msg_query())
                    continue
                if peer is None or addr != peer or not kcp.input(data):
                    continue
                self._handle_control(kcp)
                for name, blob in self._take_files(kcp.conv(DATA_CONV).stream, partial):
                    last_data = time.monotonic()
                    if not got_data:
                        self._set_stage("streaming")
                    got_data = True
                    self._on_file(name, blob)
        finally:
            try:
                self._send_signal({"header": {**header, "type": "disconnect"},
                                   "msg": {"close_reason_local": 0, "close_reason": 0}})
            except Exception:  # noqa: BLE001
                pass
            udp.close()
        return got_data

    def _handle_control(self, kcp: _Kcp) -> None:
        stream = kcp.conv(0).stream
        while len(stream) >= 20:
            magic, cmd, _sub, _flag, _a, _typ, blen = struct.unpack("<IHHIHHI", stream[:20])
            if magic != MAGIC:
                _LOGGER.debug("P2P: unexpected control data, resetting")
                stream.clear()
                return
            if len(stream) < 20 + blen:
                return
            body = bytes(stream[20:20 + blen])
            del stream[:20 + blen]
            if cmd == 5:  # album listing -> start the streams
                kcp.send(0, msg_download())
            elif cmd == 6:
                status = struct.unpack("<I", body[4:8])[0] if len(body) >= 8 else -1
                _LOGGER.debug("P2P download started (status %s)", status)

    @staticmethod
    def _take_files(stream: bytearray, partial: dict[str, list[bytes]]):
        while len(stream) >= 80:
            chunk = struct.unpack("<I", stream[68:72])[0]
            if len(stream) < 80 + chunk:
                return
            msg = bytes(stream[:80 + chunk])
            del stream[:80 + chunk]
            name = msg[20:68].split(b"\0")[0].decode(errors="replace")
            last = struct.unpack("<I", msg[76:80])[0]
            partial.setdefault(name, []).append(msg[80:])
            if last:
                yield name, b"".join(partial.pop(name))


# ── robot icon interpolation ────────────────────────────────────────
#
# The robot pushes a new cleanPath roughly every 3 s, so the marker
# would jump in steps. Between updates we extrapolate along the last
# measured velocity, but conservatively: never run ahead by more than
# one update interval, freeze at that cap, and fall back to the last
# reported position once the data is stale. Large jumps / sharp turns
# reset the samples in the manager, so the icon snaps instead.

MAX_ROBOT_SPEED_CELLS = 10.0  # ~0.5 m/s at 5 cm/cell; faster = bad data
STALE_AFTER_SECONDS = 6.0


def interpolated_robot_position(
    previous: tuple[float, float, float] | None,
    current: tuple[float, float, float] | None,
    now: float,
) -> tuple[tuple[float, float], tuple[float, float] | None, bool]:
    """Estimate the robot (col, row) at ``now`` from the last two samples.

    Samples are (col, row, monotonic_time). Returns (position, heading,
    moving): heading is the velocity direction (or None), and moving is
    True only while extrapolation is still advancing the icon, so the
    MJPEG stream knows when re-rendering at full rate is worthwhile.
    """
    if current is None:
        raise ValueError("current sample is required")
    col, row, sampled_at = current
    if previous is None:
        return (col, row), None, False
    prev_col, prev_row, prev_at = previous
    interval = sampled_at - prev_at
    age = now - sampled_at
    if interval <= 0 or age < 0:
        return (col, row), None, False
    vx = (col - prev_col) / interval
    vy = (row - prev_row) / interval
    speed = math.hypot(vx, vy)
    if speed < 0.2 or speed > MAX_ROBOT_SPEED_CELLS:
        return (col, row), None, False
    if age > STALE_AFTER_SECONDS:
        # Stream has gone quiet; trust the last reported position again
        # rather than leaving the icon parked ahead of the robot.
        return (col, row), (vx, vy), False
    ahead = min(age, interval, 3.0)
    return (col + vx * ahead, row + vy * ahead), (vx, vy), age < min(interval, 3.0)


# ── manager (manual start/stop, status, render) ─────────────────────


class LiveMapManager:
    """Owns the local link + P2P session and the latest streamed files.

    Manual start/stop only; nothing runs until start() is called. Status
    reports stage diagnostics and file metadata, never credential values.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._link: LocalLink | None = None
        self._session: P2PSession | None = None
        self._stage = "idle"
        self._last_error: dict[str, Any] | None = None
        self._started_at: float | None = None
        self._files: dict[str, dict[str, Any]] = {}
        # (col, row, monotonic) robot samples for icon interpolation,
        # plus the cleanPath point count to spot a new clean starting.
        self._robot_prev: tuple[float, float, float] | None = None
        self._robot_current: tuple[float, float, float] | None = None
        self._path_points: int | None = None
        self._sampled_path_count: int | None = None

    # -- lifecycle ----------------------------------------------------

    def start(
        self,
        *,
        device_id: str,
        device_ip: str,
        local_version: str = "3.3",
        udp_port: int = 0,
    ) -> dict[str, Any]:
        from services.mobile_credentials import load_credentials

        if not device_ip or not device_ip.strip():
            raise ValueError(
                "Set tuya_device_ip to the Q8's LAN address in the add-on "
                "configuration before starting the live map."
            )
        credentials = load_credentials() or {}
        local_key = credentials.get("local_key")
        p2p_password = credentials.get("p2p_password")
        if not (isinstance(local_key, str) and len(local_key) == 16
                and isinstance(p2p_password, str) and p2p_password):
            raise ValueError(
                "Stored credentials are incomplete. Run "
                "POST /robot/map/credentials/fetch first."
            )
        try:
            version = float(local_version)
        except (TypeError, ValueError):
            version = 3.3
        try:
            udp_port = int(udp_port)
        except (TypeError, ValueError):
            udp_port = 0
        if not 0 <= udp_port <= 65535:
            raise ValueError("live_map_udp_port must be between 0 and 65535.")

        with self._lock:
            if self._session is not None and self._session.is_alive():
                return self._status_locked()
            self._stage = "local_connecting"
            self._last_error = None
            self._started_at = time.time()
            self._robot_prev = self._robot_current = None
            self._path_points = None
            self._sampled_path_count = None
            link = LocalLink(
                device_id,
                device_ip.strip(),
                local_key,
                version=version,
                on_state=self._on_link_state,
            )
            session = P2PSession(
                device_id,
                device_ip.strip(),
                auth_hash(p2p_password, local_key),
                link.send_signal,
                self._on_file,
                on_stage=self._on_session_stage,
                udp_port=udp_port,
            )
            link.on_signal = session.signal_in
            self._link = link
            self._session = session
            link.start()
            session.start()
            return self._status_locked()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            session, link = self._session, self._link
            self._session = None
            self._link = None
            self._stage = "idle"
            self._started_at = None
        if session is not None:
            session.stop()
        if link is not None:
            link.stop()
        for thread in (session, link):
            if thread is not None:
                thread.join(timeout=2)
        return self.status()

    # -- callbacks ------------------------------------------------------

    def _on_link_state(self, connected: bool, error: str | None) -> None:
        with self._lock:
            if self._session is None:
                return
            if connected and self._stage == "local_connecting":
                self._stage = "signalling"
            elif not connected and error:
                self._last_error = {
                    "stage": "local_connecting",
                    "message": error[:300],
                    "at": int(time.time()),
                }

    def _on_session_stage(self, stage: str, error: str | None) -> None:
        with self._lock:
            if self._session is None:
                return
            # While the local link is still connecting, offer attempts fail
            # fast and retry; keep reporting local_connecting until it is up.
            if self._link is not None and not self._link.connected \
                    and stage in ("signalling", "error"):
                if error:
                    self._last_error = {
                        "stage": "local_connecting",
                        "message": error[:300],
                        "at": int(time.time()),
                    }
                self._stage = "local_connecting"
                return
            self._stage = stage
            if error:
                failed_stage, _, message = error.partition(": ")
                self._last_error = {
                    "stage": failed_stage or stage,
                    "message": (message or error)[:300],
                    "at": int(time.time()),
                }

    def _on_file(self, name: str, data: bytes) -> None:
        with self._lock:
            entry = self._files.get(name)
            self._files[name] = {
                "data": data,
                "received_at": time.time(),
                "count": (entry["count"] + 1) if entry else 1,
            }
            if name in ("map.bin.stream", "cleanPath.bin.stream"):
                self._update_robot_sample_locked()

    def _update_robot_sample_locked(self) -> None:
        """Track the robot position from the latest map + cleanPath.

        Called with the lock held whenever either file updates (the path
        can arrive before the map). Samples that would make the icon
        glide wrongly — a new clean (path shrinks), a teleport-sized
        jump, or a sharp turn — reset the previous sample so the icon
        snaps to the reported position instead.
        """
        map_entry = self._files.get("map.bin.stream")
        path_entry = self._files.get("cleanPath.bin.stream")
        if not map_entry or not path_entry:
            return
        if path_entry["count"] == self._sampled_path_count:
            # Only the map file refreshed; sampling the same path again
            # would clear the velocity and make the next real path
            # update look like a teleport. Wait for new path data.
            return
        self._sampled_path_count = path_entry["count"]
        try:
            from services.map_renderer import parse_map_header, parse_path_file, robot_cell

            header = parse_map_header(map_entry["data"])
            points = parse_path_file(path_entry["data"])
            cell = robot_cell(path_entry["data"], header)
        except Exception:  # noqa: BLE001 - a bad frame must not kill the stream
            return
        if cell is None:
            return
        now = time.monotonic()
        new_clean = (
            self._path_points is not None and len(points) < self._path_points - 5
        )
        self._path_points = len(points)
        current = self._robot_current
        if current is not None and not new_clean:
            dx, dy = cell[0] - current[0], cell[1] - current[1]
            distance = math.hypot(dx, dy)
            if distance < 0.1:
                # Same spot: refresh the timestamp so a stationary robot
                # does not accumulate extrapolation age, keep velocity.
                self._robot_current = (current[0], current[1], now)
                if self._robot_prev is not None:
                    # Stationary: drop velocity so the icon stays put.
                    self._robot_prev = None
                return
            interval = now - current[2]
            speed = distance / interval if interval > 0 else float("inf")
            sharp_turn = False
            if self._robot_prev is not None and distance > 0:
                pvx = current[0] - self._robot_prev[0]
                pvy = current[1] - self._robot_prev[1]
                prev_len = math.hypot(pvx, pvy)
                if prev_len > 0:
                    cos_angle = (pvx * dx + pvy * dy) / (prev_len * distance)
                    sharp_turn = cos_angle < 0  # >90 degrees
            if distance > 30 or speed > MAX_ROBOT_SPEED_CELLS or sharp_turn:
                self._robot_prev = None
                self._robot_current = (cell[0], cell[1], now)
                return
            self._robot_prev = current
        else:
            self._robot_prev = None
        self._robot_current = (cell[0], cell[1], now)

    # -- status / render ------------------------------------------------

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def _status_locked(self) -> dict[str, Any]:
        now = time.time()
        files = {
            name: {
                "size": len(entry["data"]),
                "age_seconds": round(now - entry["received_at"], 1),
                "count": entry["count"],
            }
            for name, entry in sorted(self._files.items())
        }
        return {
            "running": self._session is not None and self._session.is_alive(),
            "stage": self._stage,
            "local_connected": bool(self._link and self._link.connected),
            "p2p_connected": bool(self._session and self._session.connected),
            "started_at": int(self._started_at) if self._started_at else None,
            "files": files,
            "robot_cell": self._robot_cell_locked(),
            "last_error": self._last_error,
        }

    def _robot_cell_locked(self) -> dict[str, float] | None:
        map_entry = self._files.get("map.bin.stream")
        path_entry = self._files.get("cleanPath.bin.stream")
        if not map_entry or not path_entry:
            return None
        try:
            from services.map_renderer import parse_map_header, parse_path_file, to_cell

            header = parse_map_header(map_entry["data"])
            for x, y in reversed(parse_path_file(path_entry["data"])[-20:]):
                col, row = to_cell(x, y, header)
                if 0 <= col < header["width"] and 0 <= row < header["height"]:
                    return {"col": round(col, 1), "row": round(row, 1)}
        except Exception:  # noqa: BLE001 - status must never fail on a bad frame
            return None
        return None

    def frame_version(self) -> tuple | None:
        """Cheap identity of the latest streamed files, or None pre-frame.

        The MJPEG stream polls this to re-render only when the robot
        actually pushed something new (or the icon is interpolating).
        """
        with self._lock:
            if "map.bin.stream" not in self._files:
                return None
            return tuple(
                (name, self._files[name]["count"])
                for name in ("map.bin.stream", "cleanPath.bin.stream", "navPath.bin.stream")
                if name in self._files
            )

    def icon_moving(self, now: float | None = None) -> bool:
        """True while interpolation is still advancing the robot icon."""
        with self._lock:
            previous, current = self._robot_prev, self._robot_current
        if current is None:
            return False
        _pos, _heading, moving = interpolated_robot_position(
            previous, current, time.monotonic() if now is None else now
        )
        return moving

    def render_image(
        self, image_format: str = "PNG", now: float | None = None
    ) -> bytes | None:
        """Render the latest live frame, or None if no map has streamed yet.

        The robot icon is placed at its interpolated position for
        ``now`` (monotonic), so both the still image and the MJPEG
        stream show it gliding between the robot's ~3 s updates.
        """
        with self._lock:
            map_entry = self._files.get("map.bin.stream")
            if not map_entry:
                return None
            map_bytes = map_entry["data"]
            clean = self._files.get("cleanPath.bin.stream", {}).get("data")
            nav = self._files.get("navPath.bin.stream", {}).get("data")
            previous, current = self._robot_prev, self._robot_current
        robot_override = heading_override = None
        if current is not None:
            robot_override, heading_override, _moving = interpolated_robot_position(
                previous, current, time.monotonic() if now is None else now
            )
        from services.map_renderer import render_live_map

        return render_live_map(
            map_bytes,
            clean,
            nav,
            robot_override=robot_override,
            heading_override=heading_override,
            image_format=image_format,
        )

    def render_png(self) -> bytes | None:
        """Render the latest live frame as PNG, or None pre-first-frame."""
        return self.render_image("PNG")

    def render_jpeg(self, now: float | None = None) -> bytes | None:
        """Render the latest live frame as JPEG, or None pre-first-frame."""
        return self.render_image("JPEG", now=now)


MANAGER = LiveMapManager()
