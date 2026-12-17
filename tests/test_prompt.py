import unittest
from unittest import mock

from claude_tabs import prompt
from claude_tabs.notifier import NotifyError
from claude_tabs.store import Choice
from tests.test_store import entry


class PromptTest(unittest.TestCase):
    def choice(self):
        e = entry([["x", "y", "s"]], "A", 10)
        return Choice(e, e.claude_tabs(), "previous-boot")

    def test_answer_is_the_pressed_button(self):
        offered = []
        for pressed in ("restore", "dismiss", None):
            got = prompt.ask(self.choice(), show=lambda title, body, buttons: offered.append(buttons) or pressed)
            self.assertEqual(got, pressed)
        self.assertEqual(offered[0], [("restore", "Восстановить"), ("dismiss", "Не нужно")])

    def test_without_buttons_the_text_names_the_command(self):
        sent = []

        def broken(*a):
            raise NotifyError("нет шины")
        with mock.patch.object(prompt.shutil, "which", lambda n: "/usr/bin/notify-send"), \
                mock.patch.object(prompt.notify_result, "__defaults__", (False, lambda cmd, **kw: sent.append(cmd))):
            self.assertIsNone(prompt.ask(self.choice(), show=broken))
        self.assertIn("До перезагрузки", sent[0][-1])
        self.assertIn("claude-tabs restore", sent[0][-1])
        self.assertIn("--urgency=critical", sent[0])             # не исчезнет через несколько секунд
        self.assertFalse([a for a in sent[0] if a.startswith(("--action", "--wait"))])   # с ними notify-send ждёт вечно

    def test_body_mentions_count(self):
        text = prompt.body_text(self.choice())
        self.assertIn("2 сессии", text)
        self.assertIn("До перезагрузки", text)


if __name__ == "__main__":
    unittest.main()
