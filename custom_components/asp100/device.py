"""Blocking ASP-100 client: mDNS discovery + authenticated read/write.

All methods are synchronous (UDP + a short listen) and are intended to be run
from HA via hass.async_add_executor_job. Each call opens a fresh ECDH session
and authenticates with the stored token — stateless and robust for polling.
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from contextlib import contextmanager

from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

from .commands import (
    CMD_MODE,
    CMD_PROGRAM_DATA,
    CMD_SPEED,
    CMD_TARGET_TEMPERATURE,
    decode_state,
    encode_temp,
)
from .protocol import CMD_TIMESYNC, TYPE_CMD, Session, parse_handshake_reply

_LOGGER = logging.getLogger(__name__)

SERVICE_TYPE = "_syncleo._udp.local."
POLL_LOCK_TIMEOUT = 5.0  # a poll that loses the race just retries in 30s
WRITE_LOCK_TIMEOUT = 20.0  # a user is waiting on a write; outlast a worst-case session
REDISCOVER_AFTER = 3  # consecutive failures before we distrust the cached pubkey


class AuthError(Exception):
    """Device rejected our token (returned a zero token)."""


class DeviceUnavailable(Exception):
    """Device not found on the network or not responding."""


class DeviceBusy(Exception):
    """Another session is in flight. The device is NOT known to be offline."""


def _discover(mac: str, timeout: float = 6.0) -> dict | None:
    """Resolve a device by MAC via mDNS -> ip, port, pubkey (hex)."""
    mac = mac.lower().replace("-", ":")
    found: dict = {}

    class _L(ServiceListener):
        def add_service(self, zc, t, name):
            self._h(zc, t, name)

        def update_service(self, zc, t, name):
            self._h(zc, t, name)

        def remove_service(self, zc, t, name):
            pass

        def _h(self, zc, t, name):
            if "ip" in found:
                return
            info = zc.get_service_info(t, name, timeout=3000)
            if not info:
                return
            props = {
                (k.decode() if isinstance(k, bytes) else k): (
                    v.decode() if isinstance(v, bytes) else v
                )
                for k, v in (info.properties or {}).items()
            }
            if (props.get("macaddr") or "").lower() != mac:
                return
            addrs = info.parsed_addresses()
            ipv4 = next((a for a in addrs if ":" not in a), addrs[0] if addrs else None)
            found.update(ip=ipv4, port=info.port, pubkey=props.get("public", ""))

    zc = Zeroconf()
    try:
        ServiceBrowser(zc, SERVICE_TYPE, _L())
        end = time.time() + timeout
        while time.time() < end and "ip" not in found:
            time.sleep(0.2)
    finally:
        zc.close()
    return found if "ip" in found else None


class Asp100Device:
    """High-level client for one breezer."""

    def __init__(self, mac: str, token: str, host: str | None = None) -> None:
        self._mac = mac
        self._token = bytes.fromhex(token)
        self._configured_host = host  # user-pinned IP (config flow), if any
        self._host = host
        self._port = 41122
        self._pubkey: bytes | None = None
        self._failures = 0
        self._pin_distrusted = False
        self._lock = threading.Lock()  # one session at a time (poll vs. write)
        self.firmware: str | None = None

    @property
    def mac(self) -> str:
        return self._mac

    @contextmanager
    def _session_lock(self, timeout: float):
        """Serialize sessions, but never queue behind a dead device.

        A session can block ~17s (mDNS + handshake retries) on HA's *shared*
        executor, so waiters are bounded rather than allowed to pile up. Writes
        wait longer than polls: someone is watching a write, and a poll that
        loses the race just runs again in 30s.
        """
        if not self._lock.acquire(timeout=timeout):
            raise DeviceBusy(f"{self._mac} busy (another session in flight)")
        try:
            yield
        finally:
            self._lock.release()

    @property
    def _pin(self) -> str | None:
        """The user's static IP, unless it has been proven wrong (see _open_session).

        Distrust is not permanent: it lifts as soon as the pin is proven right
        again (_open_session), so one power cut can't discard the user's config.
        """
        return None if self._pin_distrusted else self._configured_host

    def _ensure_endpoint(self) -> None:
        """Discover ip + port + pubkey, caching the result until invalidated."""
        if self._pubkey is not None:
            if self._host is not None:
                return
            if self._pin:
                # Address is pinned, so a dropped address doesn't cost an mDNS
                # round trip — the pubkey only changes on a factory reset.
                self._host = self._pin
                return
        dev = _discover(self._mac)
        if not dev or not dev.get("ip") or not dev.get("pubkey"):
            raise DeviceUnavailable(f"{self._mac} not found via mDNS")
        if len(dev["pubkey"]) != 64:
            raise DeviceUnavailable("device not on encrypted protocol 2")
        # The pin wins while we still believe in it; once distrusted, the address
        # mDNS just handed us is the whole point of having re-resolved.
        self._host = self._pin or dev["ip"]
        self._port = dev["port"]
        self._pubkey = bytes.fromhex(dev["pubkey"])

    def _open_session(self):
        """Discover, ECDH, authenticate. Returns (sock, sess, dest, seq)."""
        self._ensure_endpoint()
        try:
            session = self._handshake()
        except AuthError:
            # The device answered, so the endpoint is good — only the token is
            # wrong. Nothing to re-resolve; don't let this feed the counter.
            self._failures = 0
            raise
        except (DeviceUnavailable, OSError):
            # The address is suspect: the device may have taken a new DHCP lease
            # (power loss / router reboot). Drop it so the next call re-resolves.
            self._host = None
            self._failures += 1
            if self._failures >= REDISCOVER_AFTER:
                # Persistently unreachable at the address we believe in. Drop the
                # pubkey (forces a full mDNS resolve, the only way to pick up a
                # factory-reset keypair) AND stop trusting the pinned IP — it has
                # now failed REDISCOVER_AFTER times, so re-pinning it would just
                # discard the fresh address that resolve is about to return.
                self._pubkey = None
                self._pin_distrusted = True
            raise
        self._failures = 0
        # The handshake landed, so this address works. If it IS the pinned one,
        # the pin has re-earned our trust — a device that was merely rebooting
        # (and came back on the same lease) must not lose its pin for good.
        # If we're talking to a *different* address, the pin really is stale and
        # stays distrusted: re-trusting it here would re-pin the dead IP on the
        # next dropped address, which is the bug distrust exists to prevent.
        if self._host == self._configured_host:
            self._pin_distrusted = False
        return session

    def _handshake(self):
        sess = Session(self._pubkey)
        dest = (self._host, self._port)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(2.0)
            hs = sess.build_handshake(self._token)
            for _ in range(5):
                sock.sendto(hs, dest)
                try:
                    while True:
                        data, _src = sock.recvfrom(4096)
                        parsed = sess.parse_frame(data)
                        if not parsed:
                            continue
                        seq, ftype, inner = parsed
                        if ftype == TYPE_CMD and inner:
                            sock.sendto(sess.build_ack(seq), dest)
                            if inner[0] == 0x00:
                                reply = parse_handshake_reply(inner)
                                if reply and not any(reply["token"]):
                                    raise AuthError("device rejected token")
                                if reply:
                                    self.firmware = reply["firmware"]
                                    return sock, sess, dest, 1
                except socket.timeout:
                    continue
            raise DeviceUnavailable("no handshake reply")
        except BaseException:
            sock.close()
            raise

    def _pump(self, sock, sess, dest, duration, frames) -> None:
        end = time.time() + duration
        sock.settimeout(0.5)
        while time.time() < end:
            try:
                data, _src = sock.recvfrom(4096)
            except socket.timeout:
                continue
            parsed = sess.parse_frame(data)
            if not parsed:
                continue
            seq, ftype, inner = parsed
            if ftype != TYPE_CMD or not inner:
                continue
            sock.sendto(sess.build_ack(seq), dest)
            cmd, payload = inner[0], inner[1:]
            if cmd == CMD_PROGRAM_DATA and payload:
                # One frame per program ([program][fields]); keyed by program so
                # program 1's frame doesn't overwrite program 0's.
                frames[(cmd, payload[0])] = payload[1:]
            else:
                frames[cmd] = payload

    # ---- public API (call via executor) ----
    def read_state(self, listen: float, tz_offset_minutes: int) -> dict[str, object]:
        """Read live state. `tz_offset_minutes` is the UTC offset to hand the
        device in TimeSync; pass HA's configured zone via util.tz_offset_minutes
        (the process TZ is often UTC in a container even when HA is not)."""
        with self._session_lock(POLL_LOCK_TIMEOUT):
            sock, sess, dest, seq = self._open_session()
            try:
                stamp = struct.pack("<ih", int(time.time()), tz_offset_minutes)
                sock.sendto(sess.build_cmd(CMD_TIMESYNC, stamp, seq), dest)
                frames: dict[int | tuple[int, int], bytes] = {}
                self._pump(sock, sess, dest, listen, frames)
                return decode_state(frames)
            finally:
                sock.close()

    def _write(self, cmd: int, payload: bytes) -> None:
        with self._session_lock(WRITE_LOCK_TIMEOUT):
            sock, sess, dest, seq = self._open_session()
            try:
                sock.sendto(sess.build_cmd(cmd, payload, seq), dest)
                time.sleep(0.3)
                self._pump(sock, sess, dest, 1.0, {})  # drain echo
            finally:
                sock.close()

    def set_speed(self, value: int) -> None:
        self._write(CMD_SPEED, bytes([value & 0xFF]))

    def set_mode(self, value: int) -> None:
        """Select operating program via CmdMode (0x01): 0=Off,1=Manual,2=Auto,
        3=Night,4=Turbo,5=Fan. Turbo is program 4 (firmware ~15 min timer)."""
        self._write(CMD_MODE, bytes([value & 0xFF]))

    def set_target_temperature(self, value: float) -> None:
        self._write(CMD_TARGET_TEMPERATURE, encode_temp(value))

    def set_bool(self, cmd: int, on: bool) -> None:
        """Generic on/off for boolean features (child lock, ionization, …)."""
        self._write(cmd, bytes([1 if on else 0]))
