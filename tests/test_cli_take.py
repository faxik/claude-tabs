"""Связь take с остальной программой: снимок, восстановление, закрепление."""
import contextlib
import io
import types
from unittest import mock

from claude_tabs import cli
from claude_tabs.procfs import ProcFS
from claude_tabs.sessions import mark, read_records
from claude_tabs.store import Store
from tests.test_mapping import tab
from tests.test_sessions import Base
from tests.test_store import snap
from tests.test_take import Bus


class CliTakeTest(Base):
    def setUp(self):
        super().setUp()
        self.patches = [mock.patch.object(cli, "ProcFS", lambda: ProcFS(self.fs.proc)),
                        mock.patch.object(cli, "KonsoleBus", lambda: Bus([tab("1", 100)])),
                        mock.patch.object(cli, "_system_stopping", lambda: False),
                        mock.patch.object(ProcFS, "boot_id", lambda self: "boot-now")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        super().tearDown()

    def save(self):
        self.assertEqual(cli.cmd_save(types.SimpleNamespace(quiet=True), self.paths), 0)
        return max(Store(self.paths).entries(), key=lambda e: e.last_seen)

    def test_save_keeps_taken_session_in_its_tab_and_refreshes_its_record(self):
        self.record()
        self.fs.process(301, 1, ["claude", "--resume", "S", "--model", "opus"], start=5)
        self.fs.session(301, "S", start=5, cwd="/w", name="Новое имя")
        entry = self.save()
        panes = entry.claude_tabs()
        self.assertEqual([(p["session_id"], p.get("away")) for p in panes], [("S", True)])
        self.assertEqual(read_records(self.paths)["S"].name, "Новое имя")

    def test_moving_session_counts_as_open_for_restore(self):
        self.fs.process(300, 1, ["claude", "--resume", "S"], start=5)
        self.assertIn("S", cli._live_ids(self.paths, self.proc))

    def show(self):
        store = Store(self.paths)
        s = snap([["x"]], "boot-now", 10)
        s["windows"][0]["tabs"][0]["name"] = "Почта"
        s["outside"] = [{"session_id": "o", "cwd": "/w", "name": "Вне", "kind": "interactive"}]
        entry, _ = store.record(s)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.cmd_show(types.SimpleNamespace(id=entry.id), self.paths), 0)
        return out.getvalue()

    def test_show_gives_the_resume_command_only_when_it_cannot_open_a_second_copy(self):
        text = self.show()                                                        # обе закрыты
        self.assertIn("claude --resume x", text)
        self.assertIn("claude --resume o", text)
        self.fs.process(300, 100, ["claude", "--resume", "Почта"], start=5)      # запускается по названию
        self.fs.process(301, 1, ["claude", "--resume", "o"], start=5)
        text = self.show()
        self.assertEqual(text.count("открывается или закрывается"), 2)
        self.assertNotIn("claude --resume", text)
        self.fs.session(300, "x", start=5)
        self.fs.session(301, "o", start=5)
        text = self.show()
        self.assertEqual((text.count("сейчас открыта"), text.count("claude-tabs take")), (2, 2))
        self.assertNotIn("claude --resume", text)

    def test_show_is_careful_when_it_cannot_know(self):
        self.fs.process(300, 100, ["claude", "-c"], start=5)
        (self.fs.sessions / "300.json").write_text("{")                           # работает, но с чем — неизвестно
        self.assertNotIn("claude --resume", self.show())
        self.fs.session(300, "x", start=5)
        self.fs.process(301, 1, ["claude", "-c"], start=5)
        self.fs.session(301, "x", start=5)
        text = self.show()
        self.assertIn("открыта дважды", text)
        self.assertNotIn("claude-tabs take", text)                                # take такую не отдаст

    def test_show_after_clear_does_not_call_the_old_conversation_open(self):
        self.fs.process(300, 100, ["claude"], start=5)
        mark(self.paths, "x", self.proc, pid=300)
        self.fs.session(300, "NEW", start=5)
        text = self.show()
        self.assertIn("теперь другой разговор", text)
        self.assertNotIn("сейчас открыта", text)
        self.assertIn("claude --resume x", text)

    def test_pin_is_kept_when_its_session_ended_while_konsole_was_answering(self):
        store = Store(self.paths)
        entry, _ = store.record(snap([["x"]], "old-boot", 10))
        store.pin(entry, "old-boot")
        self.fs.process(300, 100, ["claude"], start=5)
        self.fs.session(300, "x", start=5)
        fs = self.fs

        class Slow(Bus):
            def session_info(self, service, s):
                fs.kill(300)
                return super().session_info(service, s)
        with mock.patch.object(cli, "KonsoleBus", lambda: Slow([tab("1", 100)])):
            self.save()
        self.assertIsNotNone(Store(self.paths).pinned())

    def test_pin_is_kept_while_its_session_is_only_starting(self):
        store = Store(self.paths)
        entry, _ = store.record(snap([["x"]], "old-boot", 10))
        store.pin(entry, "old-boot")
        self.fs.process(300, 100, ["claude", "--resume", "x"], start=5)          # ждёт ответа о доверии к папке
        self.save()
        self.assertIsNotNone(Store(self.paths).pinned())
        self.fs.session(300, "x", start=5)
        self.save()
        self.assertIsNone(Store(self.paths).pinned())
