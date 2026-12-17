import unittest

from claude_tabs.claude_args import filter_flags


class FilterFlagsTest(unittest.TestCase):
    def test_positional_prompt_is_never_replayed(self):
        self.assertEqual(filter_flags(["claude", "сделай X и закоммить"], "/w"), [])
        self.assertEqual(filter_flags(["claude", "--model", "opus", "сделай X"], "/w"), ["--model", "opus"])

    def test_session_selection_flags_dropped(self):
        argv = ["claude", "--resume", "abc", "--session-id", "u", "--fork-session", "--name", "n", "-c",
                "--permission-mode", "auto"]
        self.assertEqual(filter_flags(argv, "/w"), ["--permission-mode", "auto"])

    def test_equals_form(self):
        self.assertEqual(filter_flags(["claude", "--model=opus", "--effort=high"], "/w"),
                         ["--model", "opus", "--effort", "high"])

    def test_bool_flag_kept(self):
        self.assertEqual(filter_flags(["claude", "--dangerously-skip-permissions"], "/w"),
                         ["--dangerously-skip-permissions"])

    def test_relative_path_made_absolute_json_kept(self):
        self.assertEqual(filter_flags(["claude", "--settings", "./s.json"], "/repo"), ["--settings", "/repo/s.json"])
        self.assertEqual(filter_flags(["claude", "--settings", '{"a":1}'], "/repo"), ["--settings", '{"a":1}'])

    def test_variadic(self):
        self.assertEqual(filter_flags(["claude", "--add-dir", "a", "/b", "--model", "x"], "/w"),
                         ["--add-dir", "/w/a", "/b", "--model", "x"])

    def test_double_dash_stops_parsing(self):
        self.assertEqual(filter_flags(["claude", "--model", "m", "--", "--dangerously-skip-permissions"], "/w"),
                         ["--model", "m"])

    def test_value_of_dropped_flag_is_not_read_as_flag(self):
        argv = ["claude", "--append-system-prompt", "--dangerously-skip-permissions", "--model", "m"]
        self.assertEqual(filter_flags(argv, "/w"), ["--model", "m"])
        self.assertEqual(filter_flags(["claude", "-r", "--model", "m"], "/w"), ["--model", "m"])

    def test_unknown_flag_and_its_value_dropped(self):
        self.assertEqual(filter_flags(["claude", "--foo", "bar", "--model", "m"], "/w"), ["--model", "m"])


if __name__ == "__main__":
    unittest.main()
