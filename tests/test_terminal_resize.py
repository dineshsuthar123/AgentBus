"""A PTY session leader must observe the new dimensions before repainting."""

import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PTY session semantics")
def test_new_session_receives_resize_on_its_own_pty():
    import pty
    import select

    from scripts.terminal_probe import _pty_size

    master, slave = pty.openpty()
    child = None

    def read(expected):
        assert select.select([master], [], [], 5)[0], "missing PTY notification"
        assert os.read(master, 256).strip() == expected

    try:
        _pty_size(master, 34, 132)
        child = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                """
import os, signal

def report(*args):
    size = os.get_terminal_size()
    print(f"{size.lines}x{size.columns}", flush=True)

signal.signal(signal.SIGWINCH, report)
report()
signal.pause()
""",
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        read(b"34x132")
        _pty_size(master, 26, 80, child)
        read(b"26x80")
    finally:
        if child is not None:
            child.kill()
            child.wait(timeout=5)
        os.close(master)
        os.close(slave)
