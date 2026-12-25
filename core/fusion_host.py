"""The process that owns the connection to DaVinci Resolve.

fusionscript holds Python's GIL for the whole duration of every call. While
Resolve is busy (rendering, loading a comp, changing page) a call can take
seconds or minutes, and every thread of the calling process stops with it,
so a background thread cannot keep a window responsive. Only a separate
process can. This module is that process; core/fusion_client.py is the
other end of the pipe.

Protocol: length-prefixed pickles over stdin/stdout, one reply per request.
Native objects never cross the pipe. They are kept in a table here and the
client gets a Handle to refer to them by.
"""
import faulthandler
import os
import pickle
import struct
import sys
import types

HOST_FLAG = "--fusion-host"

# MFlow kills a host that takes 15 s to connect. If MFlow itself is gone by
# then, the host has to end on its own: a handshake with a dead Resolve never
# returns, and nothing written in Python runs while it waits.
CONNECT_LIMIT_S = 20

_PLAIN = (type(None), bool, int, float, str, bytes)
_METHODS = (types.FunctionType, types.MethodType, types.BuiltinFunctionType)


class Handle:
    """Pickled stand-in for a native object living in the host."""
    __slots__ = ("id",)

    def __init__(self, id_):
        self.id = id_

    def __getstate__(self):
        return self.id

    def __setstate__(self, id_):
        self.id = id_


class Method:
    """Reply to an attribute read whose value is a method."""


def write_msg(stream, obj):
    data = pickle.dumps(obj, protocol=4)
    stream.write(struct.pack("<I", len(data)) + data)
    stream.flush()


def read_msg(stream):
    """Next message; raises EOFError once the other end is gone."""
    return pickle.loads(_read_exact(stream, struct.unpack("<I", _read_exact(stream, 4))[0]))


def _read_exact(stream, size):
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise EOFError("pipe closed")
        data += chunk
    return data


def _is_method(value):
    return type(value).__name__ == "PyFunctionCall" or isinstance(value, _METHODS)


class Host:
    def __init__(self, connect):
        self._connect = connect      # connect(custom_path, uuid) -> resolve or None
        self._objects = {}
        self._next_id = 1
        self._locked = {}            # handle id -> Lock() calls not yet undone

    # ── value translation ────────────────────────────────────────────────────

    def _encode(self, value):
        if isinstance(value, _PLAIN):
            return value
        if isinstance(value, dict):
            return {self._encode(k): self._encode(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self._encode(v) for v in value)
        handle_id = self._next_id
        self._next_id += 1
        self._objects[handle_id] = value
        return Handle(handle_id)

    def _decode(self, value):
        if isinstance(value, Handle):
            return self._objects[value.id]
        if isinstance(value, dict):
            return {k: self._decode(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self._decode(v) for v in value)
        return value

    # ── requests ─────────────────────────────────────────────────────────────

    def handle(self, kind, *args):
        if kind == "get":
            handle_id, name = args
            value = getattr(self._objects[handle_id], name)
            return Method() if _is_method(value) else self._encode(value)
        if kind == "call":
            handle_id, name, call_args, call_kwargs = args
            fn = getattr(self._objects[handle_id], name)
            result = fn(*self._decode(call_args), **self._decode(call_kwargs))
            self._track_lock(handle_id, name)
            return self._encode(result)
        if kind == "op":
            from core.fusion_ops import OPS
            name, handle_id = args
            return self._encode(OPS[name](self._objects[handle_id]))
        if kind == "str":
            return str(self._objects[args[0]])
        if kind == "connect":
            return self._encode(self._connect(*args))
        raise ValueError(f"unknown request {kind!r}")

    def release(self, handle_ids):
        for handle_id in handle_ids:
            if handle_id not in self._locked:
                self._objects.pop(handle_id, None)

    def _track_lock(self, handle_id, name):
        if name == "Lock":
            self._locked[handle_id] = self._locked.get(handle_id, 0) + 1
        elif name == "Unlock" and handle_id in self._locked:
            self._locked[handle_id] -= 1
            if self._locked[handle_id] <= 0:
                del self._locked[handle_id]

    def unlock_all(self):
        """A comp left locked stops redrawing in Resolve. If MFlow goes away
        halfway through an Apply, close what it opened."""
        for handle_id, depth in self._locked.items():
            comp = self._objects.get(handle_id)
            for _ in range(depth):
                try:
                    comp.Unlock()
                except Exception:
                    break
            try:
                comp.EndUndo(True)
            except Exception:
                pass
        self._locked = {}


def serve(host, stream_in, stream_out):
    try:
        while True:
            released, request = read_msg(stream_in)
            host.release(released)
            try:
                reply = (True, host.handle(*request))
            except Exception as e:
                reply = (False, f"{type(e).__name__}: {e}")
            write_msg(stream_out, reply)
    except (EOFError, OSError):
        host.unlock_all()


def main():
    # fusionscript may print. Keep the real pipe private and send everything
    # else that is written to stdout to nowhere.
    stream_in = os.fdopen(os.dup(0), "rb")
    stream_out = os.fdopen(os.dup(1), "wb")
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)

    from core.resolve_connection import get_resolve
    trace = open(os.devnull, "w")

    def connect(*args):
        faulthandler.dump_traceback_later(CONNECT_LIMIT_S, exit=True, file=trace)
        try:
            return get_resolve(*args)
        finally:
            faulthandler.cancel_dump_traceback_later()

    serve(Host(connect), stream_in, stream_out)
    # Skip interpreter teardown: unloading fusionscript with a dead Resolve on
    # the other end can hang.
    sys.stderr and sys.stderr.flush()
    os._exit(0)
