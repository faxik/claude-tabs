import os
import shutil
import subprocess
import threading
import time
import unittest

from unittest import mock

from claude_tabs import notifier
from claude_tabs.notifier import NotifyError, ask_with_buttons
from tests.fake_notifications import FakeNotifications, available

BUTTONS = [("restore", "Восстановить"), ("dismiss", "Не нужно")]


@unittest.skipUnless(available(), "нет dbus-daemon")
class NotifierTest(unittest.TestCase):
    def ask(self, server, body="Открыть их снова?"):
        """Спросить в отдельном потоке: бесконечное ожидание — это провал, а не зависший набор."""
        got = {}

        def run():
            try:
                got["answer"] = ask_with_buttons("Вкладки Claude Code", body, BUTTONS, address=server.address)
            except NotifyError as exc:
                got["error"] = exc
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "ответа не дождались")
        if "error" in got:
            raise got["error"]
        return got["answer"]

    def test_pressed_button_is_returned(self):
        for key, _label in BUTTONS:
            with self.subTest(key), FakeNotifications(lambda s: s.click(key)) as server:
                self.assertEqual(self.ask(server), key)

    def test_both_buttons_and_the_text_reach_the_server(self):
        with FakeNotifications(lambda s: s.close()) as server:
            self.ask(server, "Запустится: vim «отчёт».txt")
        self.assertEqual(server.shown, [{"app": "claude-tabs", "icon": "utilities-terminal", "summary": "Вкладки Claude Code",
                                         "body": "Запустится: vim «отчёт».txt",
                                         "actions": ["restore", "Восстановить", "dismiss", "Не нужно"]}])

    def test_closed_without_a_choice(self):
        with FakeNotifications(lambda s: s.close()) as server:
            self.assertIsNone(self.ask(server))

    def test_other_notifications_do_not_answer_for_ours(self):
        def react(s):
            s.click("restore", nid=7)
            s.close(nid=7)
            s.click("dismiss")
        with FakeNotifications(react) as server:
            self.assertEqual(self.ask(server), "dismiss")

    def test_server_gone_means_no_choice_not_endless_wait(self):
        with FakeNotifications(lambda s: s.quit()) as server:
            self.assertIsNone(self.ask(server))

    def test_answer_may_come_long_after_the_notification_is_shown(self):
        def react(s):
            time.sleep(1)
            s.click("restore")
        with mock.patch.object(notifier, "REPLY_WAIT", 0.3), FakeNotifications(react) as server:
            self.assertEqual(self.ask(server), "restore")      # срок — на показ, а не на раздумья

    def test_failure_to_show_is_an_error(self):
        with FakeNotifications(refuse=True) as server, self.assertRaises(NotifyError):
            self.ask(server)
        with FakeNotifications(serve=False) as server, self.assertRaises(NotifyError):
            self.ask(server)                                   # шина есть, сервера уведомлений нет
        with self.assertRaises(NotifyError):
            ask_with_buttons("a", "b", BUTTONS, address="unix:path=/nonexistent/bus")
        with self.assertRaises(NotifyError):
            ask_with_buttons("a", "b", BUTTONS, address="tcp:host=localhost,port=1")

    def test_name_that_is_not_text_does_not_break_the_message(self):
        with FakeNotifications(lambda s: s.click("restore")) as server:
            self.assertEqual(self.ask(server, os.fsdecode(b"vim \xff.txt")), "restore")
        self.assertEqual(server.shown[0]["body"], "vim ?.txt")

    @unittest.skipUnless(shutil.which("dbus-monitor"), "нет dbus-monitor")
    def test_independent_reader_sees_a_critical_notification_that_never_expires(self):
        # Поддельный сервер читает сообщение тем же кодом, каким оно написано; dbus-monitor — чужим.
        def react(s):
            time.sleep(0.3)
            s.close()
        with FakeNotifications(react) as server:
            mon = subprocess.Popen(["dbus-monitor", "--address", server.address, "member='Notify'"],
                                   stdout=subprocess.PIPE, text=True)
            time.sleep(0.5)
            self.ask(server)
            time.sleep(0.2)
            mon.terminate()
            text = mon.communicate()[0]
        call = " ".join(text[text.index("member=Notify"):].split())
        self.assertIn('array [ string "restore" string "Восстановить" string "dismiss" string "Не нужно" ]', call)
        self.assertIn('dict entry( string "urgency" variant byte 2 )', call)
        self.assertRegex(call, r"\] int32 0\b")             # последний параметр: не закрывать по времени


if __name__ == "__main__":
    unittest.main()
