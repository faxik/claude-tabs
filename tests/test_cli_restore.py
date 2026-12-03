import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from claude_tabs import cli
from claude_tabs.common import Paths
from claude_tabs.store import Store
from tests.test_store import snap


class DoRestoreResolutionTest(unittest.TestCase):
    """Снимок помечается восстановленным только при полном успехе: иначе
    сессия, которая не запустилась (например, диск с её папкой не подключён),
    больше никогда не была бы предложена."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = Paths(root / "claude", root / "state", root / "config")
        self.store = Store(self.paths)
        self.entry, _ = self.store.record(snap([["x", "y"]], "A", 10))
        self.saved = {n: getattr(cli, n) for n in ("launch", "verify", "settle_check", "KonsoleBus")}
        cli.launch = lambda paths, plan, bus: [{"service": "new"}]
        cli.KonsoleBus = lambda: object()

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(cli, n, v)
        self.tmp.cleanup()

    def run_restore(self, verified, unsettled):
        cli.verify = lambda paths, plan, proc, interactive=False: verified
        cli.settle_check = lambda paths, plan, launched, bus, proc: unsettled
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.do_restore(self.paths, self.entry, yes=True, dry_run=False, all_windows=False, delay=0)

    def test_full_success_marks_resolved(self):
        self.assertEqual(self.run_restore({"x": True, "y": True}, []), 0)
        self.assertIn(self.entry.id, self.store.resolved())

    def test_partial_failure_keeps_snapshot_offered(self):
        self.assertEqual(self.run_restore({"x": True, "y": False}, []), 3)
        self.assertNotIn(self.entry.id, self.store.resolved())

    def test_unknown_attachment_keeps_snapshot_offered(self):
        self.run_restore({"x": True, "y": True}, None)
        self.assertNotIn(self.entry.id, self.store.resolved())


if __name__ == "__main__":
    unittest.main()
