import unittest
from types import SimpleNamespace

from claude_tabs import prompt
from claude_tabs.store import Choice
from tests.test_store import entry


class PromptTest(unittest.TestCase):
    def choice(self):
        e = entry([["x", "y", "s"]], "A", 10)
        return Choice(e, e.claude_tabs(), "previous-boot")

    def test_action_names_from_notify_send(self):
        orig = prompt.shutil.which
        prompt.shutil.which = lambda name: "/usr/bin/notify-send"
        try:
            for out, want in (("restore\n", "restore"), ("dismiss\n", "dismiss"), ("", None), ("0\n", None)):
                got = prompt.ask(self.choice(), runner=lambda cmd, **kw: SimpleNamespace(stdout=out, returncode=0))
                self.assertEqual(got, want, out)
        finally:
            prompt.shutil.which = orig

    def test_body_mentions_count(self):
        text = prompt.body_text(self.choice())
        self.assertIn("2 сессии", text)
        self.assertIn("До перезагрузки", text)


if __name__ == "__main__":
    unittest.main()
