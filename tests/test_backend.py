"""The Backend behind a real page, connected to the fake Resolve."""
import json, os, sys, tempfile, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
HOME = tempfile.mkdtemp(prefix="mflow_test_")
os.environ.update(USERPROFILE=HOME, HOME=HOME, APPDATA=HOME, XDG_CONFIG_HOME=HOME,
                  QT_QPA_PLATFORM="offscreen", MFLOW_FAKE_BUSY=os.path.join(HOME, "busy"))
sys.argv = ["main.py"]

import fake_resolve
from core import fusion_client
fusion_client._host_command = lambda: [sys.executable, os.path.join(HERE, "fake_resolve.py")]
import core.resolve_watcher, ui.backend
from core.script_server import ResolveHost
RESOLVE = {"pid": 1, "listed": True}               # don't look for the real one
for module in (core.resolve_watcher, ui.backend):
    module.resolve_running = lambda pid=None: \
        RESOLVE["pid"] is not None and pid in (None, RESOLVE["pid"])
ui.backend.find_resolve = lambda: \
    ResolveHost(RESOLVE["pid"], "uuid") if RESOLVE["listed"] else None
core.resolve_watcher.ResolveWatcher.ALIVE_CHECK_S = 0.3

import main
from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtWidgets import QApplication


def spin(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


class BackendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.win = main.MFlowWindow()
        cls.win.show()
        cls.backend = cls.win._backend
        cls.wait(cls, "$('conn-text').textContent.startsWith('Connected')", 15)

    @classmethod
    def tearDownClass(cls):
        cls.win.close()

    def js(self, code):
        box, loop = [], QEventLoop()
        self.win._view.page().runJavaScript(code, 0, lambda r: (box.append(r), loop.quit()))
        QTimer.singleShot(5000, loop.quit)
        loop.exec()
        return box[0] if box else None

    def wait(self, condition, seconds=8):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if BackendTest.js(self, f"!!({condition})"):
                return
            spin(50)
        raise AssertionError(f"timed out waiting for: {condition}")

    def reconnect(self):
        self.js("setConn(false, 'x'); backend.reconnect('')")
        self.wait("$('conn-text').textContent.startsWith('Connected')")

    def test_connecting_does_not_cut_off_the_page(self):
        methods = self.backend.metaObject().methodCount()
        self.reconnect()
        self.assertEqual(self.backend.metaObject().methodCount(), methods)

    def test_manual_reconnect_stays_connected(self):
        self.reconnect()
        spin(1500)
        self.assertTrue(self.js("$('conn-text').textContent.startsWith('Connected')"))
        self.assertTrue(self.backend._watcher.is_running())

    def test_window_stays_responsive_while_resolve_is_busy(self):
        gaps, last = [], [time.perf_counter()]
        def tick():
            now = time.perf_counter(); gaps.append(now - last[0]); last[0] = now
        timer = QTimer(interval=10); timer.setTimerType(Qt.TimerType.PreciseTimer)
        timer.timeout.connect(tick); timer.start()
        self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationInactive)
        fake_resolve.busy(3)
        self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
        spin(3500)
        timer.stop()
        self.assertFalse(os.path.exists(os.environ["MFLOW_FAKE_BUSY"]), "Resolve was never asked")
        self.assertLess(max(gaps), 0.3)

    def test_apply_uses_the_curve_as_it_was_when_clicked(self):
        done, written = [], []
        spline = "Blur1Size"
        self.backend.apply_done.connect(lambda ok, msg: done.append((ok, msg)))
        fake_resolve.busy(1)
        self.backend._h1 = [0.25, 0.0]
        self.backend.apply_curve()
        self.assertEqual(done, [])
        self.backend._h1 = [0.9, 0.9]
        spin(2500)
        self.assertEqual([ok for ok, _ in done], [True], done)
        comp = self.backend._comp
        self.backend._worker.submit(lambda: written.append(comp.FindTool(spline).GetKeyFrames()))
        spin(300)
        self.assertEqual(written[0][0.0]["RH"], {1: 6.0, 2: 0.0})

    def test_resolve_restarted_while_mflow_stays_open(self):
        done = []
        self.backend.apply_done.connect(lambda ok, msg: done.append((ok, msg)))
        old_host = self.backend._client._proc.pid
        # In the background, where the user is when they reopen Resolve.
        self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationInactive)
        RESOLVE.update(pid=2, listed=False)          # a new one, still loading
        try:
            self.wait("!$('conn-text').textContent.startsWith('Connected')")
            self.assertIsNone(self.backend._watcher)
            self.backend.apply_curve()
            spin(200)
            self.assertEqual(done, [(False, "Not connected to Resolve")])
            spin(5500)                               # at least one retry
            self.assertFalse(self.backend._client.alive, "nothing to connect to yet")
            RESOLVE["listed"] = True
            self.wait("$('conn-text').textContent.startsWith('Connected')", 12)
        finally:
            RESOLVE["listed"] = True
            self.app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
        self.assertNotEqual(self.backend._client._proc.pid, old_host)
        self.assertEqual(self.backend._resolve_pid, 2)
        self.assertTrue(self.backend._watcher.is_running())

    def test_every_button_reaches_the_backend(self):
        missing = self.js("""(() => {
            const used = new Set([...document.documentElement.innerHTML
                .matchAll(/\\bbackend\\.(\\w+)\\s*\\(/g)].map(m => m[1]));
            return [...used].filter(n => typeof backend[n] !== 'function').join();
        })()""")
        self.assertEqual(missing, "")

    def test_failed_export_is_not_reported_as_success(self):
        seen = []
        self.backend.status_changed.connect(lambda msg, _: seen.append(msg))
        folder = tempfile.mkdtemp()                  # a folder can't be overwritten by a file
        with mock.patch.object(ui.backend.QFileDialog, "getSaveFileName", lambda *a: (folder, "")):
            self.backend.export_settings()
        self.assertTrue(seen[-1].startswith("Export failed"), seen)

    def test_switching_comps_by_hand(self):
        seen = []
        self.backend.comp_list_updated.connect(lambda s: seen.append(json.loads(s)))
        self.backend.set_auto_comp(False)
        try:
            for comp_id, name in (("1", "Fusion Effect 1"), ("clip:1:1", "Clip B"), ("clip:1:0", "Clip A")):
                self.backend.set_active_comp(comp_id)
                spin(700)
                self.assertEqual([c["name"] for c in seen[-1] if c["active"]], [name])
        finally:
            self.backend.set_auto_comp(True)


if __name__ == "__main__":
    unittest.main()
