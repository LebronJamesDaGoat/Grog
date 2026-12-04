"""Tests for the time-limit handoff (paper desk): dispatch call, retry, no handoff on cancel, workflow wiring."""
import os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("GITHUB_REPOSITORY", "o/r"); os.environ.setdefault("GITHUB_TOKEN", "tok-test")
import ci_loop

try:
    import yaml
except ImportError:
    yaml = None


class Resp:
    def __init__(self, code, text=""): self.status_code, self.text = code, text


class DispatchTests(unittest.TestCase):
    def setUp(self):
        ci_loop.REPO, ci_loop.TOKEN = "o/r", "tok-test"
        self.sl = mock.patch("ci_loop.time.sleep").start()
        self.addCleanup(mock.patch.stopall)

    def test_dispatch_payload_no_reset(self):
        with mock.patch("requests.post", return_value=Resp(204)) as p:
            self.assertTrue(ci_loop.dispatch_next_run())
        url = p.call_args[0][0]; kw = p.call_args[1]
        self.assertTrue(url.endswith("/repos/o/r/actions/workflows/desk.yml/dispatches"))
        self.assertEqual(set(kw["json"]), {"ref"})          # no inputs -> reset defaults to false
        self.assertIn("Bearer", kw["headers"]["Authorization"])

    def test_retries_then_succeeds(self):
        with mock.patch("requests.post", side_effect=[Resp(500), Exception("boom"), Resp(204)]) as p:
            self.assertTrue(ci_loop.dispatch_next_run())
        self.assertEqual(p.call_count, 3)

    def test_gives_up_without_leaking_token(self):
        out = []
        with mock.patch("requests.post", return_value=Resp(403, "nope")), mock.patch("ci_loop.say", side_effect=out.append):
            self.assertFalse(ci_loop.dispatch_next_run())
        self.assertFalse(any("tok-test" in m for m in out))

    def test_no_token_no_call(self):
        ci_loop.TOKEN = ""
        with mock.patch("requests.post") as p:
            self.assertFalse(ci_loop.dispatch_next_run())
        p.assert_not_called()

    def test_publish_final_retries(self):
        with mock.patch("ci_loop.publish", side_effect=[False, True]) as p:
            self.assertTrue(ci_loop.publish_final("x"))
        self.assertEqual(p.call_count, 2)


class MainFlowTests(unittest.TestCase):
    """main(): handoff only after a normal time-limit end, and only after the final publish."""
    def run_main(self, max_min, stop_first):
        order = []
        ci_loop.stop = False
        def fake_scan(*a, **k):
            if stop_first: ci_loop.stop = True
        with mock.patch.object(ci_loop, "MAX_MIN", max_min), \
             mock.patch("ci_loop.run_scan" if hasattr(ci_loop, "run_scan") else "run_loop.run_scan", side_effect=fake_scan), \
             mock.patch("ci_loop.control_poll"), mock.patch("ci_loop.fast_loop"), \
             mock.patch("ci_loop.publish_final", side_effect=lambda r: order.append("publish") or True), \
             mock.patch("ci_loop.dispatch_next_run", side_effect=lambda: order.append("dispatch") or True), \
             mock.patch("ci_loop.signal.signal"), mock.patch("common.connect"), mock.patch("ci_loop.publish"), \
             mock.patch("ci_loop.time.sleep"), mock.patch("ci_loop.say"):
            ci_loop.main()
        return order

    def test_time_limit_publishes_then_dispatches(self):
        self.assertEqual(self.run_main(0.0001, False), ["publish", "dispatch"])

    def test_cancel_publishes_but_does_not_dispatch(self):
        self.assertEqual(self.run_main(60, True), ["publish"])


@unittest.skipUnless(yaml, "pyyaml not installed")
class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.wf = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), ".github/workflows/desk.yml")))
        self.on = self.wf.get("on", self.wf.get(True))

    def test_permissions_and_triggers(self):
        self.assertEqual(self.wf["permissions"]["actions"], "write")
        self.assertEqual(self.on["schedule"][0]["cron"], "*/15 * * * *")
        self.assertIn("workflow_dispatch", self.on)

    def test_scan_queues_never_cancels(self):
        c = self.wf["jobs"]["scan"]["concurrency"]
        self.assertEqual(c["group"], "practice-desk"); self.assertIs(c["cancel-in-progress"], False)
        self.assertNotIn("concurrency", self.wf)            # guard must not be serialized behind the desk
        self.assertEqual(self.wf["jobs"]["scan"]["needs"], "guard")

    def test_loop_limit_below_job_timeout(self):
        self.assertLess(ci_loop.MAX_MIN + 5, self.wf["jobs"]["scan"]["timeout-minutes"])


if __name__ == "__main__":
    unittest.main()
