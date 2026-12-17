import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from claude_tabs import cli
from claude_tabs.common import Paths
from claude_tabs.procfs import ProcFS
from claude_tabs.sessions import Sessions, SessionState, mark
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
        self.plans = []
        cli.launch = lambda paths, plan, bus, **kw: self.plans.append(plan) or [{"window": 0, "service": "new", "problems": []}]
        cli.KonsoleBus = lambda: object()

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(cli, n, v)
        self.tmp.cleanup()

    def run_restore(self, verified, unsettled, entry=None, choice=None):
        cli.verify = lambda paths, plan, proc, interactive=False: verified
        cli.settle_check = lambda paths, plan, launched, bus, proc: unsettled
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.do_restore(self.paths, entry or self.entry, yes=True, dry_run=False, all_windows=False,
                                  delay=0, choice=choice)
        self.out = out.getvalue()
        return code

    def test_full_success_marks_resolved(self):
        self.assertEqual(self.run_restore({"x": True, "y": True}, []), 0)
        self.assertIn(self.entry.id, self.store.resolved())

    def test_partial_failure_keeps_snapshot_offered(self):
        self.assertEqual(self.run_restore({"x": True, "y": False}, []), 3)
        self.assertNotIn(self.entry.id, self.store.resolved())
        # Явная команда с номером: предложение текущей загрузки после частичного
        # сбоя может исчезнуть (новое окно стало «последним состоянием»).
        self.assertIn(f"claude-tabs restore {self.entry.id}", self.out)

    def test_shells_are_opened_only_on_first_restore(self):
        e, _ = self.store.record(snap([["x", "s", "y"]], "A", 20))
        self.run_restore({"x": True, "y": False}, [], entry=e)
        self.run_restore({"y": True}, [], entry=e)
        kinds = [[t["kind"] for t in p["windows"][0]["tabs"]] for p in self.plans]
        self.assertEqual(kinds[0], ["claude", "shell", "claude"])
        self.assertNotIn("shell", kinds[1])

    def test_shells_reopen_after_another_reboot(self):
        e, _ = self.store.record(snap([["x", "s", "y"]], "A", 20))
        boot = {"value": "B"}
        orig = cli.ProcFS
        cli.ProcFS = lambda: type("P", (orig,), {"boot_id": lambda self: boot["value"]})()
        try:
            self.run_restore({"x": True, "y": False}, [], entry=e)
            boot["value"] = "C"                                # оболочки загрузки B погибли с ней
            self.run_restore({"y": True}, [], entry=e)
        finally:
            cli.ProcFS = orig
        self.assertIn("shell", [t["kind"] for t in self.plans[1]["windows"][0]["tabs"]])

    def test_explicit_restore_of_pinned_snapshot_unpins_on_full_success(self):
        self.store.pin(self.entry, "A")
        self.run_restore({"x": True, "y": True}, [])            # claude-tabs restore <номер> без выбора
        self.assertIsNone(self.store.pinned())

    def test_dismissing_old_notification_keeps_newer_pin(self):
        old = self.store.pin(self.entry, "A", now=100)
        newer = self.store.pin(self.entry, "A", now=200)
        self.assertFalse(self.store.unpin("тест", only_at=old.at))
        self.assertIsNotNone(self.store.pinned())
        self.assertTrue(self.store.unpin("тест", only_at=newer.at))

    def test_pinned_restore_unpins_and_resolves_base_only_on_full_success(self):
        from claude_tabs.store import choose
        base, _ = self.store.record(snap([["x", "y", "w"]], "A", 30))
        self.store.pin(self.entry, "A")
        c = choose(self.store.entries(), set(), "B", self.store.resolved(), pin=self.store.pinned())
        self.assertEqual(c.source, "pinned")
        self.assertEqual([t["session_id"] for t in c.extra], ["w"])
        self.run_restore({"x": True, "y": True, "w": False}, [], entry=c.entry, choice=c)
        self.assertIsNotNone(self.store.pinned())
        self.assertNotIn(base.id, self.store.resolved())
        self.assertIn("claude-tabs restore\n", self.out)         # повтор без номера: закрепление включает и w
        self.assertEqual([t["session_id"] for t in self.plans[0]["windows"][-1]["tabs"]], ["x", "y", "w"])
        self.run_restore({"x": True, "y": True, "w": True}, [], entry=c.entry, choice=c)
        self.assertIsNone(self.store.pinned())
        self.assertIn(base.id, self.store.resolved())

    def test_session_only_starting_elsewhere_keeps_snapshot_and_pin(self):
        """«Уже открытую» сессию план пропускает, но она могла только запускаться и не открыться."""
        self.store.pin(self.entry, "A")
        mark(self.paths, "x", ProcFS())                          # держит живой процесс, в реестре нет
        self.assertEqual(self.run_restore({"y": True}, []), 0)
        self.assertEqual([t["session_id"] for t in self.plans[0]["windows"][0]["tabs"]], ["y"])
        self.assertIsNotNone(self.store.pinned())
        self.assertNotIn(self.entry.id, self.store.resolved())
        self.assertIn("среди работающих её пока нет", self.out)
        with mock.patch.object(cli, "running_ids", lambda *a: {"x", "y"}):
            self.assertEqual(self.run_restore({"y": True}, []), 0)
        self.assertIsNone(self.store.pinned())                   # контроль: x работает — снимок восстановлен

    def test_nothing_to_open_does_not_claim_that_busy_sessions_work(self):
        for sid in ("x", "y"):
            mark(self.paths, sid, ProcFS())
        self.assertEqual(self.run_restore({}, []), 0)
        self.assertEqual(self.plans, [])
        self.assertIn("заняты другими процессами", self.out)
        with mock.patch.object(cli, "running_ids", lambda *a: {"x", "y"}):
            self.run_restore({}, [])
        self.assertIn("все сессии из снимка уже работают", self.out)

    def test_no_manual_command_for_a_session_open_elsewhere(self):
        self.assertEqual(self.run_restore({"x": False, "y": True}, []), 3)
        self.assertIn("claude --resume x", self.out)             # контроль: нигде не открыта
        cli.launch = lambda paths, plan, bus, **kw: mark(self.paths, "x", ProcFS()) or [
            {"window": 0, "service": "new", "problems": []}]
        self.assertEqual(self.run_restore({"x": False, "y": True}, []), 3)
        self.assertNotIn("claude --resume x", self.out)
        self.assertIn("открывается или закрывается", self.out)

    def test_session_open_in_another_pane_is_offered_to_take(self):
        with mock.patch.object(Sessions, "state", lambda *a, **kw: SessionState("running")):
            self.assertEqual(self.run_restore({"x": False, "y": True}, []), 3)
        self.assertNotIn("claude --resume x", self.out)
        self.assertIn("claude-tabs take", self.out)

    def test_snapshot_under_the_pin_waits_for_its_own_sessions_too(self):
        """Закреплён снимок с x; под ним — снимок с x и w. w занята, поэтому в план не попала вовсе."""
        from claude_tabs.store import choose
        pinned, _ = self.store.record(snap([["x"]], "A", 20))
        base, _ = self.store.record(snap([["x", "w"]], "A", 30))
        self.store.pin(pinned, "A")
        mark(self.paths, "w", ProcFS())
        c = choose(self.store.entries(), {"w"}, "B", self.store.resolved(), pin=self.store.pinned())
        self.assertEqual((c.base.id, c.extra), (base.id, []))
        self.run_restore({"x": True}, [], entry=c.entry, choice=c)
        self.assertEqual(self.store.resolved(), {})
        self.assertIsNotNone(self.store.pinned())

    def test_unknown_attachment_keeps_snapshot_offered(self):
        self.run_restore({"x": True, "y": True}, None)
        self.assertNotIn(self.entry.id, self.store.resolved())


class PromptConsentTest(unittest.TestCase):
    """Кнопка «Восстановить» запускает только программы, названные в уведомлении:
    уведомление составлено раньше, чем план, по которому идёт запуск."""

    def setUp(self):
        from claude_tabs.programs import load_rules, read_machine_id
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = Paths(root / "claude", root / "state", root / "config")
        self.paths.config_dir.mkdir(parents=True)
        rule = load_rules(self.paths.config_dir).by_name("ssh")
        s = snap([["x", "s"]], "A", 10)
        s["machine_id"] = read_machine_id()
        s["windows"][0]["tabs"][1]["program"] = {"rule": "ssh", "fingerprint": rule.fingerprint, "names": ["ssh"],
                                                 "argv": ["ssh", "h"], "command": ["ssh", "h"]}
        Store(self.paths).record(s)
        self.saved = {n: getattr(cli, n) for n in ("launch", "verify", "settle_check", "KonsoleBus")}
        self.plans = []
        cli.launch = lambda paths, plan, bus, **kw: self.plans.append(plan) or [{"window": 0, "service": "new", "problems": []}]
        cli.KonsoleBus = lambda: object()
        cli.verify = lambda paths, plan, proc, interactive=False: {"x": True}
        cli.settle_check = lambda paths, plan, launched, bus, proc: []

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(cli, n, v)
        self.tmp.cleanup()

    def click_restore(self, before_click):
        import types
        from claude_tabs import prompt
        shown = []

        def ask(choice, programs=None):
            shown.append(list(programs or []))
            before_click()
            return "restore"
        with mock.patch.object(prompt, "ask", ask), mock.patch.object(prompt, "notify_result", lambda *a, **k: None), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_prompt(types.SimpleNamespace(wait=0, delay=0), self.paths)
        return shown

    def commands(self):
        return [t.get("command") for p in self.plans for w in p["windows"] for t in w["tabs"] if t["kind"] == "shell"]

    def test_named_program_runs(self):
        self.assertEqual(self.click_restore(lambda: None), [["ssh h"]])
        self.assertEqual(self.commands(), [["ssh", "h"]])

    def test_program_not_named_does_not_run(self):
        rules = self.paths.config_dir / "programs.toml"
        rules.write_text("[x\n")                        # испорчен, пока уведомление на экране…
        self.assertEqual(self.click_restore(rules.unlink), [[]])   # …исправлен до нажатия
        self.assertEqual(self.commands(), [None])


if __name__ == "__main__":
    unittest.main()
