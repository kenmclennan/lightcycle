import contextlib
import os
import sys


@contextlib.contextmanager
def stderr_off_the_screen():
    try:
        sys.stderr.flush()
    except (OSError, ValueError, AttributeError):
        pass
    original_dunder = sys.__stderr__
    original_stderr = sys.stderr
    saved = os.dup(2)
    screen = os.fdopen(os.dup(saved), "w", buffering=1, closefd=True)
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        sys.__stderr__ = screen
        sys.stderr = screen
        os.dup2(devnull, 2)
        yield
    finally:
        os.dup2(saved, 2)
        sys.__stderr__ = original_dunder
        sys.stderr = original_stderr
        try:
            screen.flush()
        except (OSError, ValueError):
            pass
        screen.close()
        os.close(saved)
        os.close(devnull)
