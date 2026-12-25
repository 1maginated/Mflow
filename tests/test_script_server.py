"""Choosing a Resolve from the script server's list, and names used as files."""
import os, socket, struct, sys, tempfile, threading, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE)]

from core import preset_manager, script_server
from core.script_server import ResolveHost, ScriptServerError, find_resolve


def encode(value):
    if value is None:
        return struct.pack("<I", 0)
    if isinstance(value, (int, float)):
        return struct.pack("<Id", 1, value)
    if isinstance(value, str):
        return struct.pack("<I", 2) + value.encode() + b"\0"
    return struct.pack("<II", 10, len(value)) + b"".join(
        encode(k) + encode(v) for k, v in value.items())


def host(pid, uuid, name="Resolve"):
    return {"Name": name, "PingInfo": None, "Port": 49152, "ProcessID": pid,
            "Priorities": {"Resolve": 1}, "UUID": uuid}


class ScriptServerTest(unittest.TestCase):
    def serve(self, value=None, raw=None):
        body = bytes(0x20) + encode(value)
        reply = raw if raw is not None else struct.pack("<I", len(body) + 4) + body
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        def answer():
            conn, _ = server.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(reply)
        threading.Thread(target=answer, daemon=True).start()
        return server.getsockname()

    def find(self, running, *args, **kwargs):
        address = self.serve(*args, **kwargs)
        with mock.patch.object(script_server, "resolve_running", lambda pid: pid in running):
            return find_resolve(address)

    def test_a_crashed_resolve_that_is_still_listed_is_skipped(self):
        listed = {-1: {1: host(23612, "dead"), 2: host(3684, "alive")}}
        self.assertEqual(self.find({3684}, listed), ResolveHost(3684, "alive"))

    def test_only_a_crashed_resolve_is_listed(self):
        self.assertIsNone(self.find({3684}, {-1: {1: host(23612, "dead")}}))

    def test_other_programs_are_not_resolve(self):
        self.assertIsNone(self.find({7}, {-1: {1: host(7, "x", name="Fusion")}}))

    def test_empty_list(self):
        self.assertIsNone(self.find({1}, {-1: {}}))

    def test_anything_unexpected_is_reported_as_such(self):
        for reply in ({"raw": b""}, {"raw": b"HTTP/1.1 400 Bad Request\r\n\r\n"},
                      {"value": {1: 2}}, {"value": "hello"},
                      {"value": {-1: {1: {"Name": "Resolve"}}}}):
            with self.subTest(reply), self.assertRaises(ScriptServerError):
                self.find({1}, **reply)

    def test_no_script_server(self):
        with socket.create_server(("127.0.0.1", 0)) as s:
            address = s.getsockname()
        with self.assertRaises(ScriptServerError):
            find_resolve(address)


class FileNameTest(unittest.TestCase):
    def test_names_cannot_leave_their_folder(self):
        root = tempfile.mkdtemp()
        with mock.patch.object(preset_manager, "profiles_dir", lambda: root):
            for name in ("..", ".", "", "a/b", "a\\b", "C:\\x", "what?", "../../x"):
                folder = preset_manager._profile_dir(name)
                self.assertEqual(os.path.dirname(folder), root, name)
                self.assertTrue(os.path.isdir(folder), name)
            self.assertEqual(os.path.dirname(preset_manager._mode_file("Default", "../../evil")),
                             os.path.join(root, "Default"))

    def test_ordinary_names_are_kept(self):
        for name in ("Default", "Mis curvas", "v1.2 (new)", "100%", "???".replace("?", "\u00bf")):
            self.assertEqual(preset_manager._file_name(name), name)

    def test_a_nested_folder_from_an_older_version_is_still_used(self):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "a", "b"))
        with mock.patch.object(preset_manager, "profiles_dir", lambda: root):
            self.assertEqual(os.path.normpath(preset_manager._profile_dir("a/b")),
                             os.path.join(root, "a", "b"))


if __name__ == "__main__":
    unittest.main()
