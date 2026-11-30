import os
import sys
import tempfile
import unittest
from unittest import mock

from lightcycle.adapters.process_group import run_in_group
from lightcycle.adapters.tui import app
from lightcycle.adapters.tui.stderr_guard import stderr_off_the_screen

_PRINT_FD2 = "import os; os.write(2, b'leaked')"


class TestStderrOffTheScreen(unittest.TestCase):
    def _run_child_with_fd2_on(self, path):
        saved = os.dup(2)
        fd = os.open(path, os.O_WRONLY)
        try:
            os.dup2(fd, 2)
            with stderr_off_the_screen():
                run_in_group([sys.executable, "-c", _PRINT_FD2], timeout=30)
        finally:
            os.dup2(saved, 2)
            os.close(saved)
            os.close(fd)

    def test_run_in_group_child_does_not_inherit_the_screens_fd_2(self):
        with tempfile.NamedTemporaryFile() as tty:
            self._run_child_with_fd2_on(tty.name)
            self.assertEqual(open(tty.name, "rb").read(), b"")

    def test_fd_2_is_restored_after_the_block(self):
        with tempfile.NamedTemporaryFile() as tty:
            saved = os.dup(2)
            fd = os.open(tty.name, os.O_WRONLY)
            try:
                os.dup2(fd, 2)
                with stderr_off_the_screen():
                    pass
                run_in_group([sys.executable, "-c", _PRINT_FD2], timeout=30)
            finally:
                os.dup2(saved, 2)
                os.close(saved)
                os.close(fd)
            self.assertEqual(open(tty.name, "rb").read(), b"leaked")

    def test_stderr_objects_keep_writing_to_the_screens_fd_while_children_lose_theirs(self):
        with tempfile.NamedTemporaryFile() as tty:
            saved = os.dup(2)
            fd = os.open(tty.name, os.O_WRONLY)
            original = (sys.__stderr__, sys.stderr)
            try:
                os.dup2(fd, 2)
                with stderr_off_the_screen():
                    sys.__stderr__.write("screen")
                    sys.__stderr__.flush()
                    run_in_group([sys.executable, "-c", _PRINT_FD2], timeout=30)
                self.assertEqual((sys.__stderr__, sys.stderr), original)
            finally:
                os.dup2(saved, 2)
                os.close(saved)
                os.close(fd)
            self.assertEqual(open(tty.name, "rb").read(), b"screen")

    def test_tui_run_holds_the_guard_while_the_app_runs(self):
        seen = {}

        def fake_app_run(_self):
            seen["fd2"] = os.fstat(2).st_ino == os.stat(os.devnull).st_ino

        with mock.patch.object(app.LightcycleApp, "__init__", return_value=None), \
                mock.patch.object(app.LightcycleApp, "run", fake_app_run):
            app.run(object())
        self.assertTrue(seen["fd2"])
