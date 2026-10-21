"""Start and stop tests.quack_server subprocesses for the test suite."""

import os
import secrets
import socket
import subprocess
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent


def quack_available():
    """True when this DuckDB can load the quack extension (DuckDB 2.0+)."""
    if duckdb.__version__.startswith("1."):
        return False
    con = duckdb.connect()
    try:
        con.execute("LOAD quack")
        return True
    except duckdb.Error:
        try:
            con.execute("INSTALL quack")
            con.execute("LOAD quack")
            return True
        except duckdb.Error:
            return False
    finally:
        con.close()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class QuackServer:
    """
    A Quack server in a child process.

    Run out of process on purpose: a DuckDB that is still serving hangs its
    interpreter at exit.
    """

    def __init__(self, database=None, default_policy=False):
        self.port = free_port()
        self.token = secrets.token_hex(8)
        self.uri = "quack:localhost:%d" % self.port
        args = [sys.executable, "-m", "tests.quack_server", str(self.port), self.token]
        if database:
            args.append(database)
        if default_policy:
            args.append("--default-policy")
        self.process = subprocess.Popen(
            args,
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
        )
        line = self.process.stdout.readline().strip()
        if line != "ready":
            self.stop()
            raise RuntimeError("Quack server failed to start (got %r)" % line)

    def stop(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()
