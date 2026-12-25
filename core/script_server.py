"""Asks Blackmagic's script server which Resolve to connect to.

Every Resolve registers with a small broker (`fuscript -s`, port 1144), and
scriptapp("Resolve") connects to the first one on the broker's list. That list
can hold a Resolve that no longer exists: if Resolve crashes while a program it
started is still open (a plug-in's preset browser, say), that program has
inherited Resolve's sockets and keeps them open, so the broker never notices.
From then on scriptapp("Resolve") talks to a dead port, no matter how often
Resolve or MFlow is restarted.

So read the list ourselves, keep the Resolve whose process is really running,
and connect to that one by its UUID.

The protocol is undocumented. Anything unexpected raises ScriptServerError and
the caller falls back to letting fusionscript choose.
"""
import logging
import socket
import struct
from collections import namedtuple

from core.platform_config import resolve_running

log = logging.getLogger("mflow")

ADDRESS = ("127.0.0.1", 1144)
_TIMEOUT = 2.0
_MAX_REPLY = 1 << 20
_REPLY_VALUE_AT = 0x24

ResolveHost = namedtuple("ResolveHost", "pid uuid")


class ScriptServerError(Exception):
    """The script server can't be reached or didn't answer as expected."""


def find_resolve(address=ADDRESS):
    """The running Resolve as a ResolveHost, or None when the script server
    doesn't list one (it is still starting, or external scripting is off)."""
    try:
        hosts = _resolves(_call(address, "GetHostList"))
    except (OSError, ValueError, IndexError, KeyError, TypeError,
            AttributeError, RecursionError, struct.error) as e:
        raise ScriptServerError(f"{type(e).__name__}: {e}") from e
    running = [h for h in hosts if resolve_running(h.pid) is not False]
    if len(running) < len(hosts):
        log.info("[Broker] Ignoring %d closed Resolve(s) still listed by the script server",
                 len(hosts) - len(running))
    return running[-1] if running else None      # the newest


def _resolves(reply):
    """{-1: {1: {Name, ProcessID, UUID, ...}, ...}} -> [ResolveHost]"""
    if reply is None:
        return []
    listed = reply[-1.0]
    if listed is None:
        return []
    return [ResolveHost(int(h["ProcessID"]), str(h["UUID"]))
            for _, h in sorted(listed.items()) if h["Name"] == "Resolve"]


# ── wire format ───────────────────────────────────────────────────────────────

def _call(address, function):
    name = struct.pack("<I", 2) + function.encode() + b"\0"
    index = struct.pack("<Id", 0x300001, 0.0)
    head = struct.pack("<IIIII", 0, 1, 0x90, 1, 1) + bytes(12)
    packet = head + struct.pack("<III", 0, 10, 1) + index + name
    with socket.create_connection(address, _TIMEOUT) as s:
        s.settimeout(_TIMEOUT)
        s.sendall(struct.pack("<I", len(packet)) + packet[4:])
        size = struct.unpack("<I", _read(s, 4))[0]
        if not _REPLY_VALUE_AT < size <= _MAX_REPLY:
            raise ValueError(f"unexpected reply size {size}")
        data = struct.pack("<I", size) + _read(s, size - 4)
    return _value(data, _REPLY_VALUE_AT)[0]


def _read(s, size):
    data = b""
    while len(data) < size:
        chunk = s.recv(size - len(data))
        if not chunk:
            raise ValueError("connection closed early")
        data += chunk
    return data


def _value(d, at):
    """(value, offset behind it)"""
    kind = struct.unpack_from("<I", d, at)[0] & 0xffff
    at += 4
    if kind == 0:
        return None, at
    if kind == 1:
        return struct.unpack_from("<d", d, at)[0], at + 8
    if kind == 2:
        end = d.index(b"\0", at)
        return d[at:end].decode("utf-8", "replace"), end + 1
    if kind == 3:
        return bool(d[at]), at + 1
    if kind in (4, 10):
        if kind == 4:
            at = d.index(b"\0", at) + 1          # class name
        count = struct.unpack_from("<I", d, at)[0]
        at += 4
        table = {}
        for _ in range(count):
            key, at = _value(d, at)
            table[key], at = _value(d, at)
        return table, at
    raise ValueError(f"unknown value type {kind}")
