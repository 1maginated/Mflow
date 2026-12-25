"""python -m unittest discover tests"""
import os, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
os.environ["MFLOW_FAKE_BUSY"] = os.path.join(tempfile.mkdtemp(), "busy")

import fake_resolve
from core import curve_engine
from core.fusion_client import FusionClient, FusionError, FusionWorker, HostGone, RemoteObject, run_op
from core.fusion_host import Host
from core.resolve_watcher import comp_address

COMMAND = [sys.executable, os.path.join(HERE, "fake_resolve.py")]


def off_main(fn):
    """The client complains when it is used from the main thread."""
    def wrapper(self):
        box = []
        def run():
            try: fn(self)
            except BaseException as e: box.append(e)
        t = threading.Thread(target=run); t.start(); t.join(60)
        self.assertFalse(t.is_alive(), "test hung")
        if box: raise box[0]
    return wrapper


class HostTest(unittest.TestCase):
    def setUp(self):
        self.client = FusionClient(COMMAND)
        self.addCleanup(self.client.close)

    def comp(self):
        return self.client.connect().Fusion().CurrentComp

    @off_main
    def test_main_py_keeps_the_pipe_clean(self):
        """Anything the real entry point prints would corrupt the protocol."""
        client = FusionClient()
        self.addCleanup(client.close)
        client.start()
        threading.Timer(15, client.kill).start()
        with self.assertRaisesRegex(FusionError, "unknown request"):
            client.request("hello")

    @off_main
    def test_remote_objects(self):
        comp = self.comp()
        self.assertEqual(comp.ActiveTool.Name, "Blur1")
        self.assertIsNone(comp.NoSuchThing)
        self.assertEqual(comp_address(comp), "0x0000000000000A01")
        self.assertIsNone(comp.FindTool("nope"))
        self.assertIsInstance(comp.FindTool("Blur1"), RemoteObject)
        with self.assertRaises(FusionError):
            comp.StartUndo()                       # missing argument

    @off_main
    def test_scan_ignores_connections_that_are_not_keyframes(self):
        comp = self.comp()
        scan = run_op("scan_animated", comp)
        self.assertEqual({k: set(v) for k, v in scan.items()}, {"Blur1": {"Size"}})
        self.assertEqual(set(run_op("tool_inputs", comp.ActiveTool)), {"Size"})

    @off_main
    def test_apply_writes_handles_through_the_host(self):
        spline = self.comp().FindTool("Blur1Size")
        self.assertTrue(curve_engine.apply_bezier(spline, [0.25, 0.0], [0.5, 1.0]))
        kf = spline.GetKeyFrames()
        self.assertEqual(kf[0.0]["RH"], {1: 6.0, 2: 0.0})
        self.assertEqual(kf[24.0]["LH"], {1: -12.0, 2: 0.0})

    @off_main
    def test_kill_releases_a_blocked_call(self):
        comp = self.comp()
        fake_resolve.busy(30)
        threading.Timer(0.5, self.client.kill).start()
        t0 = time.monotonic()
        with self.assertRaises(HostGone):
            comp.GetAttrs()
        self.assertLess(time.monotonic() - t0, 5)
        with self.assertRaises(HostGone):
            comp.GetAttrs()

    @off_main
    def test_connect_is_bounded_and_old_objects_are_rejected(self):
        old = self.comp()
        self.client.close()
        fake_resolve.busy(0)
        self.assertIsNotNone(self.client.connect())
        with self.assertRaises(HostGone):
            old.GetAttrs()

    @off_main
    def test_no_host_is_started_once_mflow_is_closing(self):
        self.client.shut_down()
        with self.assertRaises(HostGone):
            self.client.connect()
        self.assertFalse(self.client.alive)

    @off_main
    def test_a_host_stuck_connecting_ends_without_mflow(self):
        code = ("import sys, time; sys.path[:0] = sys.argv[1:3]\n"
                "import fake_resolve\n"
                "from core import fusion_host, resolve_connection\n"
                "fusion_host.CONNECT_LIMIT_S = 1\n"
                "resolve_connection.get_resolve = lambda *a: fake_resolve._sleep_ms(30000)\n"
                "fusion_host.main()")
        client = FusionClient([sys.executable, "-c", code, HERE, os.path.dirname(HERE)])
        self.addCleanup(client.kill)
        t0 = time.monotonic()
        self.assertIsNone(client.connect())
        self.assertLess(time.monotonic() - t0, 10)

    @off_main
    def test_objects_are_released(self):
        comp = self.comp()
        for _ in range(50):
            comp.ActiveTool
        self.assertLessEqual(len(self.client._released), 1)

    @off_main
    def test_other_threads_run_while_resolve_is_blocked(self):
        comp = self.comp()
        gaps, stop = [], threading.Event()
        def tick():
            last = time.monotonic()
            while not stop.is_set():
                time.sleep(0.005)
                now = time.monotonic(); gaps.append(now - last); last = now
        t = threading.Thread(target=tick); t.start()
        fake_resolve.busy(2)
        t0 = time.monotonic(); comp.GetAttrs(); took = time.monotonic() - t0
        stop.set(); t.join()
        self.assertGreater(took, 1.9)
        self.assertLess(max(gaps), 0.3)

    def test_vanished_client_leaves_nothing_locked(self):
        resolve = fake_resolve.FakeResolve()
        host = Host(lambda path, uuid: resolve)
        comp = resolve._fusion.CurrentComp
        h = host._encode(comp)
        host.handle("call", h.id, "Lock", (), {})
        host.release([h.id])
        host.unlock_all()
        self.assertEqual(comp.LockDepth, 0)


class WorkerTest(unittest.TestCase):
    def test_order_and_coalescing(self):
        w, gate, ran, done = FusionWorker(), threading.Event(), [], threading.Event()
        w.submit(gate.wait)
        time.sleep(0.05)
        for i in range(5):
            w.submit(lambda i=i: ran.append(f"poll{i}"), key="poll", priority=w.BACKGROUND)
        w.submit(lambda: ran.append("apply"))
        self.assertGreater(w.user_wait(), 0)
        w.submit(done.set, priority=w.BACKGROUND)
        gate.set(); done.wait(5)
        self.assertEqual(ran, ["apply", "poll4"])
        self.assertTrue(w.stop())
        self.assertEqual(w.user_wait(), 0)

    def test_a_failing_job_does_not_end_the_worker(self):
        w, done = FusionWorker(), threading.Event()
        w.submit(lambda: 1 / 0)
        w.submit(done.set)
        self.assertTrue(done.wait(5))
        w.stop()


class CurveTest(unittest.TestCase):
    def test_one_sample_per_frame(self):
        frames = curve_engine.bake_steps(0.0, 0.0, 48.0, 1.0, 24)
        self.assertLessEqual(len(frames), 50)
        frames = curve_engine._labs_bake_easing(0.0, 0.0, 48.0, 1.0, 24, {})
        self.assertEqual(len(frames), 49)


if __name__ == "__main__":
    unittest.main()
