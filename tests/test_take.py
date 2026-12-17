import io
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from claude_tabs import take
from claude_tabs.common import FileLock, text_width
from claude_tabs.procfs import ProcFS
from claude_tabs.sessions import Place, Sessions, mark, read_records
from claude_tabs.snapshot import observe
from tests.test_mapping import tab
from tests.test_sessions import Base

BIDI = chr(0x202e)   # знак, разворачивающий текст справа налево


class Bus:
    """Одно окно Konsole; tabs — сведения о вкладках, как их отдаёт session_info."""

    def __init__(self, tabs):
        self.tabs = {t["konsole_session"]: t for t in tabs}

    def services(self):
        return ["org.kde.konsole-50"]

    def windows(self, service):
        return ["/Windows/1"]

    def view_hierarchy(self, service, window):
        return [f"({i})[{10 + i}]" for i in range(len(self.tabs))]

    def session_list(self, service, window):
        return list(self.tabs)

    def current_session(self, service, window):
        return next(iter(self.tabs))

    def session_info(self, service, s):
        return self.tabs[s]


class TakeBase(Base):
    def setUp(self):
        super().setUp()
        self.work = self.fs.root / "work"
        self.work.mkdir()
        self.old_cwd = os.getcwd()
        self.me = os.getpid()
        self.fs.process(self.me, 1, ["python3", "claude-tabs", "take"], start=900)
        self.log = []                       # события по порядку
        self.env = mock.patch.dict(os.environ, {"CLAUDE_TABS_CLAUDE_BIN": sys.executable})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        os.chdir(self.old_cwd)
        super().tearDown()

    def claude(self, pid, sid, parent=100, status="idle", argv=("claude", "--model", "opus"), name="Почта", state="S", **kw):
        self.fs.process(pid, parent, list(argv), start=pid, state=state, cwd=str(self.work))
        self.fs.session(pid, sid, start=pid, cwd=str(self.work), status=status, name=name, **kw)

    def survey(self, bus="default"):
        bus = Bus([tab("1", 100, title="photoalbum : claude")]) if bus == "default" else bus
        return take.survey(self.paths, self.proc, bus, my_pid=self.me)

    def row(self, sid="S", **kw):
        return next(r for r in self.survey(**kw).rows if r.session_id == sid)

    def terminate(self, pid, start, proc):
        self.log.append(("term", pid))
        self.fs.kill(pid)
        return True

    def move(self, row, terminate=None, wait=5.0, execvp=None, rename=None):
        self.out = io.StringIO()

        def execute(name, argv):
            live = [s.session_id for s in Sessions(self.paths, self.proc).live]
            self.log.append(("exec", argv[1:], os.getcwd(), live))
        return take.transfer(self.paths, row, self.proc, out=self.out, execvp=execvp or execute,
                             terminate=terminate or self.terminate, sleep=lambda s: None, wait=wait,
                             rename=rename or (lambda n: self.log.append(("tmux", n))))


class StateTest(TakeBase):
    def test_each_state(self):
        self.claude(201, "free")
        self.claude(202, "waiting", status="waiting")
        self.claude(203, "busy", status="busy")
        self.claude(204, "background")
        self.fs.process(304, 204, ["/usr/bin/zsh", "-c", "sleep 9"])
        self.claude(205, "unknown", status="dreaming")
        self.claude(206, "suspended", state="T")
        self.claude(207, "mcp")
        self.fs.process(307, 207, ["node", "server.js"])
        self.claude(208, "shell", status="shell")
        got = {r.session_id: r.state for r in self.survey().rows}
        self.assertEqual(got, {"free": "free", "waiting": "waiting", "busy": "busy", "background": "background",
                               "unknown": "unknown", "suspended": "suspended", "mcp": "free", "shell": "background"})

    def test_only_free_and_closed_go_without_a_question(self):
        self.assertEqual({k for k, s in take.STATES.items() if not s.loss and not s.refusal}, {"free", "closed"})
        self.assertEqual({k for k, s in take.STATES.items() if s.refusal}, {"suspended", "moving", "double"})

    def test_copy_starting_next_to_a_running_one_is_double(self):
        self.claude(201, "S")
        self.fs.process(500, 1, ["claude", "--resume", "S"], start=500)
        self.assertEqual(self.row().state, "double")

    def test_moving_session_is_listed_without_konsole(self):
        self.record(sid="S")
        self.fs.process(400, 1, ["python3", "claude-tabs", "take"], start=400)
        mark(self.paths, "S", self.proc, pid=400)
        self.assertEqual([(r.session_id, r.state) for r in self.survey(bus=None).rows], [("S", "moving")])

    def test_session_gone_while_konsole_was_answering_is_not_in_its_tab(self):
        """Опрос Konsole идёт секунды; завершившаяся за это время сессия не считается сидящей во вкладке."""
        self.claude(201, "S")
        fs = self.fs

        class Slow(Bus):
            def session_info(self, service, s):
                fs.kill(201)
                return super().session_info(service, s)
        for bus, kind in ((Bus, "claude"), (Slow, "shell")):
            snap = observe(bus([tab("1", 100)]), Sessions(self.paths, self.proc))
            self.assertEqual([t["kind"] for t in snap["windows"][0]["tabs"]], [kind])

    def test_double_has_no_number(self):
        self.claude(201, "S")
        self.claude(202, "S", parent=1)
        self.claude(203, "T")
        rows = self.survey().rows
        self.assertEqual({r.session_id: (r.state, r.selectable) for r in rows},
                         {"S": ("double", False), "T": ("free", True)})
        marks = {r.session_id: line.split()[0] for r, line in zip(rows, take.table(rows, 120)[1:])}
        self.assertEqual(marks, {"S": "–", "T": "1"})


class SurveyTest(TakeBase):
    def test_names_order_and_groups(self):
        self.fs.process(110, 50, ["zsh"], start=12)
        self.claude(201, "A", parent=110, name="Почта для коллеги")
        self.claude(202, "B", parent=100, name="Branched session")
        self.claude(301, "OUT", parent=1, name="Сканы")
        self.claude(302, "BG", parent=1, kind="bg", name="фон")
        self.record("GONE")
        bus = Bus([{**tab("1", 100, title="Ремонт гаража"), "title_format": ["Ремонт гаража", "(%u) %H"]},
                   {**tab("2", 110, title="photoalbum : claude"), "title_format": ["%d : %n", "(%u) %H"]}])
        found = self.survey(bus=bus)
        self.assertEqual([(r.tab, r.name, r.state) for r in found.rows],
                         [("Ремонт гаража", "Branched session", "free"), ("photoalbum", "Почта для коллеги", "free"),
                          ("(вне Konsole)", "Сканы", "free"), ("photoalbum", "Почта", "closed")])
        self.assertEqual(found.background, ["фон"])
        self.assertEqual([r.window_name for r in found.rows][:2], ["Ремонт гаража", "Почта для коллеги"])

    def test_session_running_this_command_is_not_offered(self):
        self.claude(201, "OTHER")
        self.claude(202, "SELF")
        self.fs.process(203, 202, ["zsh"])
        self.fs.process(204, 203, ["python3", "take"])
        ids = [r.session_id for r in take.survey(self.paths, self.proc, Bus([tab("1", 100)]), my_pid=204).rows]
        self.assertEqual(ids, ["OTHER"])

    def test_without_konsole_place_is_still_known(self):
        self.claude(201, "S")
        found = self.survey(bus=None)
        self.assertFalse(found.konsole)
        self.assertEqual([(r.tab, r.state) for r in found.rows], [("(вкладка Konsole)", "free")])
        self.move(found.rows[0])
        self.assertEqual(read_records(self.paths)["S"].place, Place("boot-now", 100, "11"))
        self.fs.kill(self.me)
        self.assertEqual((self.row(bus=None).state, self.row(bus=None).tab), ("closed", "(вкладка Konsole)"))

    def test_names_cannot_control_the_terminal(self):
        self.claude(201, "S", name="имя\x1b]0;чужой заголовок\x07\x1b[2J\n" + BIDI + "вторая")
        for width in (40, 120):
            lines = take.table(self.survey().rows, width)
            bad = [c for line in lines for c in line if ord(c) < 32 or 127 <= ord(c) < 160 or c == BIDI]
            self.assertEqual(bad, [])
            self.assertIn("имя", "".join(lines))

    def test_table_fits_the_terminal(self):
        self.claude(201, "S", name="очень длинное название сессии " * 5, status="waiting")
        for width in (40, 60, 80, 100, 200):
            for line in take.table(self.survey().rows, width):
                self.assertLessEqual(text_width(line), width, (width, line))


class TransferTest(TakeBase):
    def test_closes_there_then_opens_here_with_flags_in_its_folder(self):
        self.claude(201, "S")
        self.assertEqual(self.move(self.row()), 0)
        self.assertEqual(self.log, [("term", 201), ("tmux", "Почта"),
                                    ("exec", ["--resume", "S", "--model", "opus"], str(self.work), [])])
        rec = read_records(self.paths)["S"]
        self.assertEqual((rec.place, rec.title, rec.name, rec.flags, rec.cwd),
                         (Place("boot-now", 100, "11"), "photoalbum", "Почта", ["--model", "opus"], str(self.work)))
        self.assertEqual(Sessions(self.paths, self.proc).moving(), {"S": self.me})

    def test_never_starts_while_old_copy_is_alive(self):
        self.claude(201, "S")
        with self.assertRaises(take.Refused) as e:
            self.move(self.row(), terminate=lambda *a: self.log.append("term") or True, wait=0)
        self.assertIn("Вторую копию я не открываю", str(e.exception))
        self.assertEqual(self.log, ["term"])

    def test_still_closing_session_is_moving_then_closed(self):
        """Claude убирает файл из реестра раньше, чем завершается (замерено: за 1,4 с)."""
        self.claude(201, "S")

        def slow(pid, start, proc):
            (self.fs.sessions / "201.json").unlink()
            return True
        with self.assertRaises(take.Refused):
            self.move(self.row(), terminate=slow, wait=0)
        self.assertEqual(Sessions(self.paths, self.proc).moving(), {"S": 201})
        self.assertEqual(self.row().state, "moving")
        self.fs.kill(201)
        self.assertEqual(self.row().state, "closed")
        self.assertEqual(self.move(self.row()), 0)
        self.assertEqual(self.log[-1][1], ["--resume", "S", "--model", "opus"])

    def test_wrapper_must_exit_too(self):
        self.fs.process(200, 100, ["claude", "--model", "sonnet"], start=200)
        self.claude(201, "S", parent=200, argv=("/x/claude/versions/2.1.346",))
        row = self.row()
        self.assertEqual(row.flags, ["--model", "sonnet"])
        with self.assertRaises(take.Refused) as e:
            self.move(row, wait=0)                              # ребёнок завершился, обёртка жива
        self.assertIn("не закрылась", str(e.exception))
        self.assertNotIn("exec", [x[0] for x in self.log])

    def test_state_change_after_the_list_is_a_refusal(self):
        self.claude(201, "S")
        row = self.row()
        self.fs.session(201, "S", start=201, cwd=str(self.work), status="busy")
        with self.assertRaises(take.Refused):
            self.move(row)
        self.assertEqual(self.log, [])
        busy = self.row()
        self.fs.session(201, "S", start=201, cwd=str(self.work), status="idle")
        self.assertEqual(self.move(busy), 0)                    # освободилась — можно

    def test_suspended_after_the_list_is_refused_with_its_reason(self):
        self.claude(201, "S")
        row = self.row()
        self.fs.kill(201)
        self.claude(201, "S", state="T")                         # тот же процесс, но остановлен по Ctrl+Z
        with self.assertRaises(take.Refused) as e:
            self.move(row)
        self.assertIn("fg", str(e.exception))
        self.assertEqual(self.log, [])

    def test_state_is_checked_again_right_before_the_signal(self):
        self.claude(201, "S")
        row = self.row()
        real = mark

        def late(*a, **kw):
            self.fs.session(201, "S", start=201, cwd=str(self.work), status="busy")
            return real(*a, **kw)
        with mock.patch.object(take, "mark", late), self.assertRaises(take.Refused):
            self.move(row)
        self.assertEqual(self.log, [])

    def test_closed_by_itself_just_before_the_signal_says_so(self):
        self.claude(201, "S")
        row = self.row()

        def closes(*a):
            self.fs.kill(201)
            return [201]
        with mock.patch.object(Sessions, "chain", closes), self.assertRaises(take.Refused) as e:
            self.move(row)
        self.assertIn("закрылась сама", str(e.exception))
        self.assertEqual(self.log, [])

    def test_unknown_flags_are_a_refusal_while_the_session_is_alive(self):
        """Ключи не прочитались: открыть без них или с прежними значило бы сменить права сессии молча."""
        self.record(sid="S")
        self.claude(301, "S", parent=1, argv=("claude", "--permission-mode", "plan"))
        with mock.patch.object(Sessions, "flags", lambda self, s: None):
            blind = self.row()
            with self.assertRaises(take.Refused):
                self.move(self.row())
        with self.assertRaises(take.Refused):
            self.move(blind)                                     # в списке не прочитались, теперь читаются
        self.assertEqual(self.log, [])
        self.assertEqual(read_records(self.paths)["S"].flags, ["--model", "opus"])

    def test_unreadable_registry_or_records_are_a_refusal_while_the_session_is_alive(self):
        self.record(sid="S")
        self.claude(301, "S", parent=1)
        row = self.row()
        self.fs.process(400, 1, ["claude"], start=400)
        (self.fs.sessions / "400.json").write_text("{")
        with self.assertRaises(take.Refused) as e:
            self.move(row)
        self.assertIn("400", str(e.exception))
        (self.fs.sessions / "400.json").unlink()
        self.paths.taken_file.chmod(0)
        with self.assertRaises(take.Refused):
            self.move(row)
        self.paths.taken_file.chmod(0o600)
        self.assertEqual(self.log, [])
        self.assertEqual(read_records(self.paths)["S"].title, "photoalbum")
        self.assertEqual(self.move(row), 0)                      # контроль

    def test_records_unreadable_for_a_moment_do_not_cost_the_place(self):
        self.record(sid="S")
        self.claude(301, "S", parent=1)
        row, kind = self.row(), type(self.paths.taken_file)
        real, failures = kind.read_text, [OSError("сбой чтения")]

        def flaky(path, *a, **kw):
            if path == self.paths.taken_file and failures:
                raise failures.pop()
            return real(path, *a, **kw)
        with mock.patch.object(kind, "read_text", flaky), self.assertRaises(take.Refused):
            self.move(row)
        self.assertEqual((self.log, failures), ([], []))
        self.assertEqual(read_records(self.paths)["S"].place, Place("boot-now", 100, "11"))

    def test_renamed_at_the_last_moment_is_a_refusal(self):
        self.claude(201, "S")
        row, real = self.row(), mark

        def late(*a, **kw):
            self.fs.session(201, "S", start=201, cwd=str(self.work), status="idle", name="Новое имя")
            return real(*a, **kw)
        with mock.patch.object(take, "mark", late), self.assertRaises(take.Refused):
            self.move(row)
        self.assertEqual(self.log, [])

    def test_what_would_block_the_start_here_is_found_before_the_stop(self):
        """Тёзка работает под обёрткой, открывшей её по названию: после закрытия S открыть её было бы нельзя."""
        self.claude(201, "S")
        self.fs.process(500, 1, ["claude", "--resume", "Почта"], start=500)
        self.claude(501, "T", parent=500, argv=("/x/claude/versions/2",))
        with self.assertRaises(take.Refused) as e:
            self.move(self.row())
        self.assertIn("500", str(e.exception))
        self.assertEqual(self.log, [])
        self.fs.kill(501)
        self.fs.kill(500)
        self.assertEqual(self.move(self.row()), 0)               # контроль
        self.assertEqual([e[0] for e in self.log], ["term", "tmux", "exec"])

    def test_own_wrapper_does_not_stand_in_the_way(self):
        self.fs.process(200, 100, ["claude", "--resume", "S", "--model", "sonnet"], start=200)
        self.claude(201, "S", parent=200, argv=("/x/claude/versions/2",))

        def both(pid, start, proc):
            self.fs.kill(200)
            return self.terminate(pid, start, proc)
        self.assertEqual(self.move(self.row(), terminate=both), 0)

    def test_last_check_knows_the_name_even_without_the_records(self):
        self.claude(201, "S", name="Проект  Альфа")

        def by_name(name):
            self.paths.taken_file.unlink()
            self.fs.process(500, 1, ["claude", "--resume", "Проект  Альфа"], start=500)
        with self.assertRaises(take.Refused):
            self.move(self.row(), rename=by_name)
        self.assertNotIn("exec", [e[0] for e in self.log])

    def test_unknown_holder_at_the_last_check_is_a_refusal(self):
        self.claude(201, "S")

        def broken(name):
            (self.paths.state_dir / "session-locks" / "S.json").chmod(0)
        with self.assertRaises(take.Refused):
            self.move(self.row(), rename=broken)
        self.assertNotIn("exec", [e[0] for e in self.log])

    def test_two_copies_at_the_last_check_are_a_refusal(self):
        self.claude(201, "S")

        def two(name):
            self.claude(208, "S", parent=1)
            self.claude(209, "S", parent=1)
        with self.assertRaises(take.Refused):
            self.move(self.row(), rename=two)
        self.assertNotIn("exec", [e[0] for e in self.log])

    def test_copy_started_by_the_exact_name_is_a_refusal(self):
        """В списке название показано приведённым (один пробел), а команду набирают с настоящим."""
        self.claude(201, "S", name="Проект  Альфа")

        def by_name(name):
            self.fs.process(500, 1, ["claude", "--resume", "Проект  Альфа"], start=500)
        with self.assertRaises(take.Refused):
            self.move(self.row(), rename=by_name)
        self.assertNotIn("exec", [e[0] for e in self.log])
        self.assertEqual(read_records(self.paths)["S"].name, "Проект  Альфа")

    def test_restarted_under_another_process_is_a_refusal(self):
        self.claude(201, "S")
        row = self.row()
        self.fs.kill(201)
        self.claude(202, "S")
        with self.assertRaises(take.Refused):
            self.move(row)
        self.assertEqual(self.log, [])

    def test_opened_by_hand_while_closing_is_a_refusal(self):
        self.claude(201, "S")

        def sneaky(pid, start, proc):
            self.fs.kill(201)
            self.claude(209, "S", parent=1)
            return True
        with self.assertRaises(take.Refused):
            self.move(self.row(), terminate=sneaky)
        self.assertNotIn("exec", [e[0] for e in self.log])

    def test_copy_started_by_hand_before_it_reaches_the_registry_is_a_refusal(self):
        """Claude, ждущий ответа о доверии к папке, не виден в реестре 15 с и больше."""
        self.claude(201, "S")

        def by_hand(name):
            self.fs.process(500, 1, ["claude", "--resume", "S"], start=500)
        with self.assertRaises(take.Refused):
            self.move(self.row(), rename=by_hand)
        self.assertNotIn("exec", [e[0] for e in self.log])

    def test_restore_mark_after_the_stop_is_a_refusal(self):
        """Восстановление вкладок ставит отметку раньше, чем Claude попадает в реестр."""
        self.claude(201, "S")

        def restore_starts(pid, start, proc):
            self.fs.kill(pid)
            self.fs.process(450, 100, ["python3", "claude-tabs-tab"], start=450)
            mark(self.paths, "S", self.proc, pid=450)
            return True
        with self.assertRaises(take.Refused):
            self.move(self.row(), terminate=restore_starts)
        self.assertNotIn("exec", [e[0] for e in self.log])

    def test_reused_process_number_is_a_refusal(self):
        self.claude(201, "S")
        row = self.row()
        self.fs.kill(201)
        self.fs.process(201, 100, ["claude", "--model", "opus"], start=777, cwd=str(self.work))
        self.fs.session(201, "S", start=777, cwd=str(self.work))
        with self.assertRaises(take.Refused):
            self.move(row)
        self.assertEqual(self.log, [])

    def test_mark_is_on_the_session_process_not_its_wrapper(self):
        """Если обёртка завершится раньше, сессия остаётся «в пути», пока жив сам Claude."""
        self.fs.process(200, 100, ["claude", "--model", "sonnet"], start=200)
        self.claude(201, "S", parent=200, argv=("/x/claude/versions/2.1.346",))

        def wrapper_dies_first(pid, start, proc):
            self.fs.kill(200)
            (self.fs.sessions / "201.json").unlink()
            return True
        with self.assertRaises(take.Refused):
            self.move(self.row(), terminate=wrapper_dies_first, wait=0)
        self.assertEqual(self.row().state, "moving")

    def test_ctrl_z_stays_ignored_until_the_very_exec(self):
        self.claude(201, "S")
        seen = []

        class Out(io.StringIO):
            def write(self, s):
                seen.append(signal.getsignal(signal.SIGTSTP))
                return super().write(s)
        take.transfer(self.paths, self.row(), self.proc, out=Out(), execvp=lambda *a: None, terminate=self.terminate,
                      sleep=lambda s: None, rename=lambda n: None)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {signal.SIG_IGN})

    def test_ctrl_c_while_writing_the_notice_keeps_the_interrupt(self):
        self.claude(201, "S")

        def interrupted(fd):
            os.close(fd)
            raise KeyboardInterrupt
        with mock.patch.object(take, "open_terminal", lambda proc, pid: os.open(os.devnull, os.O_WRONLY)), \
                mock.patch.object(take, "_notify_terminal", interrupted), self.assertRaises(KeyboardInterrupt):
            self.move(self.row())
        self.assertTrue(FileLock(self.paths.restore_lock).acquire())
        self.assertNotEqual(signal.getsignal(signal.SIGTSTP), signal.SIG_IGN)

    def test_record_under_the_old_id_is_replaced(self):
        self.record(sid="S")
        self.claude(301, "NEW", parent=1)
        mark(self.paths, "S", self.proc, pid=301)
        self.move(self.row("NEW"))
        self.assertEqual(list(read_records(self.paths)), ["NEW"])

    def test_record_write_failure_is_a_refusal_before_the_signal(self):
        self.claude(201, "S")
        with mock.patch.object(take, "save_record", side_effect=PermissionError("нельзя")), \
                self.assertRaises(take.Refused):
            self.move(self.row())
        self.assertEqual(self.log, [])

    def test_closed_session_opened_by_hand_is_a_refusal(self):
        self.record(sid="S")
        row = self.row()
        row.cwd = str(self.work)
        self.claude(209, "S", parent=1)
        with self.assertRaises(take.Refused):
            self.move(row)
        self.assertEqual(self.log, [])

    def test_problems_here_are_found_before_the_old_copy_is_touched(self):
        self.claude(201, "S")
        for spoil in (lambda r: setattr(r, "cwd", "/нет/такой"), lambda r: setattr(r, "session_id", "../x"),
                      lambda r: os.environ.update(CLAUDE_TABS_CLAUDE_BIN="/нет/claude")):
            row = self.row()
            spoil(row)
            with self.assertRaises(take.Refused):
                self.move(row)
        self.assertEqual(self.log, [])
        self.assertEqual(read_records(self.paths), {})

    def test_failed_start_leaves_the_session_closed_and_visible(self):
        self.claude(201, "S")

        def broken(name, argv):
            raise OSError("нет такого файла")
        self.assertEqual(self.move(self.row(), execvp=broken), 5)
        self.fs.kill(self.me)                                   # сама команда завершилась
        self.assertEqual(self.row().state, "closed")

    def test_ctrl_c_while_closing_leaves_it_visible_and_frees_the_lock(self):
        self.claude(201, "S")

        def interrupted(pid, start, proc):
            self.fs.kill(pid)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.move(self.row(), terminate=interrupted)
        self.assertEqual(self.row().state, "closed")
        self.assertTrue(FileLock(self.paths.restore_lock).acquire())
        self.assertNotEqual(signal.getsignal(signal.SIGTSTP), signal.SIG_IGN)

    def test_busy_lock_is_a_refusal(self):
        self.claude(201, "S")
        held = FileLock(self.paths.restore_lock)
        self.assertTrue(held.acquire())
        with mock.patch.object(take, "LOCK_WAIT", 0), self.assertRaises(take.Refused):
            self.move(self.row())
        held.release()
        self.assertEqual(self.log, [])

    def test_lock_is_held_and_ctrl_z_ignored_until_the_start(self):
        self.claude(201, "S")
        seen = {}

        def look(pid, start, proc):
            seen["stop"] = (FileLock(self.paths.restore_lock).acquire(), signal.getsignal(signal.SIGTSTP))
            return self.terminate(pid, start, proc)

        def execute(name, argv):
            seen["exec"] = (FileLock(self.paths.restore_lock).acquire(), signal.getsignal(signal.SIGTSTP))
        self.move(self.row(), terminate=look, execvp=execute)
        self.assertEqual(seen["stop"], (False, signal.SIG_IGN))
        self.assertEqual(seen["exec"][0], False)
        self.assertNotEqual(seen["exec"][1], signal.SIG_IGN)     # иначе у Claude не работал бы Ctrl+Z

    def test_second_transfer_keeps_the_original_tab(self):
        self.record(sid="S")
        self.claude(301, "S", parent=1)
        row = self.row()
        self.assertEqual((row.tab, row.label), ("photoalbum", "свободна, в другом терминале"))
        self.move(row)
        rec = read_records(self.paths)["S"]
        self.assertEqual((rec.place, rec.title), (Place("boot-now", 100, "11"), "photoalbum"))

    def test_new_id_keeps_the_original_tab(self):
        self.record(sid="S")
        self.claude(301, "NEW", parent=1)
        mark(self.paths, "S", self.proc, pid=301)
        self.move(self.row("NEW"))
        self.assertEqual(read_records(self.paths)["NEW"].place, Place("boot-now", 100, "11"))

    def test_session_born_outside_has_no_place_but_is_not_lost(self):
        self.claude(301, "S", parent=1)
        self.move(self.row())
        self.fs.kill(self.me)
        self.assertIsNone(read_records(self.paths)["S"].place)
        self.assertEqual((self.row().state, self.row().tab), ("closed", "(вне Konsole)"))


class DialogTest(TakeBase):
    def run_take(self, *answers, env=None):
        self.out = io.StringIO()
        answers = list(answers)
        self.asked = []

        def ask(q):
            self.asked.append(q)
            return answers.pop(0)
        with mock.patch.object(take, "transfer", lambda p, row, proc, **k: self.log.append(row.session_id) or 0):
            return take.run(self.paths, self.proc, Bus([tab("1", 100)]), ask=ask, out=self.out, env=env or {})

    def test_free_session_needs_only_a_number(self):
        self.claude(201, "S")
        self.assertEqual(self.run_take("1"), 0)
        self.assertEqual((self.log, len(self.asked)), (["S"], 1))

    def test_enter_and_wrong_numbers_take_nothing(self):
        self.claude(201, "S")
        for answer in ("", "0", "2", "-1", "x", "²"):
            self.run_take(answer)
        self.assertEqual(self.log, [])

    def test_losses_are_named_and_default_is_no(self):
        self.claude(201, "S", status="waiting", argv=("claude", "--tools", "Read", "--model", "opus", "привет"))
        self.assertEqual(self.run_take("1", ""), 1)
        self.assertEqual(self.log, [])
        self.assertIn("исчезнет с экрана", self.out.getvalue())
        self.assertIn("--tools", self.out.getvalue())
        self.assertNotIn("привет", self.out.getvalue())
        self.run_take("1", "д")
        self.assertEqual(self.log, ["S"])

    def test_lost_flags_alone_need_consent(self):
        self.claude(201, "S", argv=("claude", "--append-system-prompt", "секрет"))
        self.assertEqual(self.run_take("1", "н"), 1)
        self.assertEqual(self.log, [])
        self.assertNotIn("секрет", self.out.getvalue())

    def test_ctrl_d_takes_nothing(self):
        self.claude(201, "S", status="busy")

        def eof(q):
            raise EOFError
        for answers in ([eof], ["1", eof]):
            seq = list(answers)
            ask = lambda q: seq.pop(0)(q) if callable(seq[0]) else seq.pop(0)
            with mock.patch.object(take, "transfer", lambda *a, **k: self.log.append("moved") or 0):
                take.run(self.paths, self.proc, Bus([tab("1", 100)]), ask=ask, out=io.StringIO(), env={})
        self.assertEqual(self.log, [])

    def test_prompt_starting_with_a_dash_is_not_a_lost_flag(self):
        self.claude(201, "S", argv=("claude", "--model", "opus", "-fix this please"))
        self.assertEqual(self.run_take("1"), 0)
        self.assertEqual((self.log, len(self.asked)), (["S"], 1))
        self.assertNotIn("fix", self.out.getvalue())

    def test_suspended_is_refused_without_a_question(self):
        self.claude(201, "S", state="T")
        self.assertEqual(self.run_take("1"), 1)
        self.assertEqual(self.log, [])
        self.assertIn("fg", self.out.getvalue())

    def test_ssh_without_tmux_is_warned(self):
        self.claude(201, "S")
        self.run_take("", env={"SSH_CONNECTION": "x"})
        self.assertIn("не запустили tmux", self.out.getvalue())
        self.run_take("", env={"SSH_CONNECTION": "x", "TMUX": "y"})
        self.assertNotIn("не запустили tmux", self.out.getvalue())


class SystemTest(unittest.TestCase):
    """Настоящие процессы, сигналы и псевдотерминалы."""

    def test_signal_goes_only_to_the_same_process(self):
        child = subprocess.Popen(["sleep", "30"])
        try:
            proc = ProcFS()
            start = proc.stat(child.pid).start
            self.assertFalse(take.send_term(child.pid, "1", proc))
            time.sleep(0.2)
            self.assertIsNone(child.poll())
            self.assertTrue(take.send_term(child.pid, start, proc))
            self.assertEqual(child.wait(5), -signal.SIGTERM)
        finally:
            child.kill()
            child.wait()

    def test_stopped_terminal_does_not_hang_the_notice(self):
        import pty
        import termios
        master, slave = pty.openpty()
        child = subprocess.Popen(["sleep", "30"], stdin=slave)
        try:
            fd = take.open_terminal(ProcFS(), child.pid)
            self.assertIsNotNone(fd)
            take._notify_terminal(os.dup(fd))
            self.assertIn("claude-tabs take", os.read(master, 4096).decode())   # контроль: вывод доходит
            termios.tcflow(slave, termios.TCOOFF)                                  # Ctrl+S там
            t = threading.Thread(target=take._notify_terminal, args=(fd,), daemon=True)
            t.start()
            t.join(2)
            self.assertFalse(t.is_alive(), "строка в остановленный терминал повесила перенос")
        finally:
            termios.tcflow(slave, termios.TCOON)
            child.kill()
            child.wait()
            os.close(master)
            os.close(slave)

    def test_only_a_numbered_pseudoterminal_is_opened(self):
        """/dev/ptmx открылся бы как новый терминал, а не как терминал сессии."""
        with mock.patch.object(ProcFS, "fd_target", return_value="/dev/ptmx"):
            self.assertIsNone(take.open_terminal(ProcFS(), os.getpid()))

    def test_own_terminal_is_not_opened(self):
        import pty
        master, slave = pty.openpty()
        saved = os.dup(0)
        child = subprocess.Popen(["sleep", "30"], stdin=slave)
        try:
            os.dup2(slave, 0)
            self.assertIsNone(take.open_terminal(ProcFS(), child.pid))
            os.dup2(saved, 0)
            fd = take.open_terminal(ProcFS(), child.pid)                         # контроль: чужой открывается
            self.assertIsNotNone(fd)
            os.close(fd)
        finally:
            os.dup2(saved, 0)
            os.close(saved)
            child.kill()
            child.wait()
            os.close(master)
            os.close(slave)

    def test_only_a_terminal_is_opened(self):
        child = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL)
        try:
            self.assertIsNone(take.open_terminal(ProcFS(), child.pid))
        finally:
            child.kill()
            child.wait()

    def test_tmux_name_cannot_run_commands(self):
        calls = []
        run = lambda argv, **k: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
        take.name_tmux_window("Почта #(touch /tmp/x) #{pid}\x1b[2J", {"TMUX": "s", "TMUX_PANE": "%3"}, run)
        self.assertEqual(calls, [["tmux", "rename-window", "-t", "%3", "--", "Почта (touch /tmp/x) {pid}[2J"]])
        take.name_tmux_window("имя", {}, run)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
