import unittest
from pathlib import Path

from lifecycle_worker import unknown_executable_path


class CommandLineTests(unittest.TestCase):
    def test_workers_sanitize_identically(self):
        import activity_worker
        import context_worker
        import lifecycle_worker

        for name, command, expected in (
            ("app.exe", "", ""),
            ("editor.exe", "editor --renderer-client-id=32", "editor --renderer-client-id=32"),
            ("Chrome.exe", "chrome --renderer-client-id=32 --launch-time-ticks=45",
             "chrome --renderer-client-id=<client-id> --launch-time-ticks=<ticks>"),
        ):
            for worker in (activity_worker, context_worker, lifecycle_worker):
                with self.subTest(worker=worker.__name__, name=name):
                    self.assertEqual(worker.sanitize_command_line(name, command), expected)


class UnknownExecutablePathTests(unittest.TestCase):
    def test_unknown_path_uses_explicit_placeholder(self):
        path = unknown_executable_path("git.exe")

        self.assertEqual(path, r"<unknown>\git.exe")
        self.assertFalse(path.lower().startswith(r"c:\windows\system32"))

    def test_unknown_path_sanitizes_empty_or_path_like_name(self):
        self.assertEqual(unknown_executable_path(""), r"<unknown>\Unknown.exe")
        self.assertEqual(unknown_executable_path(r"C:\Temp\python.exe"), r"<unknown>\python.exe")

    def test_unknown_fallbacks_do_not_fabricate_system32_paths(self):
        root = Path(__file__).resolve().parent
        for filename in ("lifecycle_worker.py", "context_worker.py"):
            with self.subTest(filename=filename):
                source = (root / filename).read_text(encoding="utf-8")
                self.assertNotIn(r"C:\Windows\System32\Unknown.exe", source)
                self.assertNotIn(r"C:\Windows\System32\{name}", source)


if __name__ == "__main__":
    unittest.main()
