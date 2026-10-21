#!/usr/bin/env python
"""
Run Django's own database test suite against a backend.

Usage:
    # SQLite baseline
    uv run python runtests.py --settings=tests.test_settings_sqlite basic

    # DuckDB backend
    uv run python runtests.py --settings=tests.test_settings_duckdb basic

    # Multiple modules
    uv run python runtests.py --settings=tests.test_settings_duckdb queries lookup

    # Verbose
    uv run python runtests.py --settings=tests.test_settings_sqlite basic --verbosity 2

    # Against a Quack server (DuckDB 2.0+), started and stopped around the run
    uv run python runtests.py --quack basic

Django source is cloned into ./django-src/ on first run (matching the
installed Django version). Set DJANGO_SOURCE env var to use an existing
checkout instead.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent


def get_django_source() -> Path:
    """Return path to Django source tree, cloning it if necessary."""
    if src := os.environ.get("DJANGO_SOURCE"):
        return Path(src)

    import django
    version = django.get_version()
    src_dir = ROOT / "django-src"

    if not src_dir.exists():
        print(f"Cloning Django {version} source into {src_dir} …")
        subprocess.run(
            [
                "git", "clone", "--depth", "1",
                "--branch", version,
                "https://github.com/django/django.git",
                str(src_dir),
            ],
            check=True,
        )
    return src_dir


def main():
    # Split args: flags (start with -) vs positional (test labels + --settings)
    args = sys.argv[1:]

    # Extract --settings from args if provided, otherwise require it
    settings = None
    quack = False
    remaining = []
    i = 0
    while i < len(args):
        if args[i] == "--quack":
            quack = True
            i += 1
        elif args[i] == "--settings" and i + 1 < len(args):
            settings = args[i + 1]
            i += 2
        elif args[i].startswith("--settings="):
            settings = args[i].split("=", 1)[1]
            i += 1
        else:
            remaining.append(args[i])
            i += 1

    if quack and not settings:
        settings = "tests.test_settings_quack"

    if not settings:
        print(
            "ERROR: --settings is required.\n"
            "  SQLite: uv run python runtests.py --settings=tests.test_settings_sqlite <modules>\n"
            "  DuckDB: uv run python runtests.py --settings=tests.test_settings_duckdb <modules>",
            file=sys.stderr,
        )
        sys.exit(1)

    django_src = get_django_source()
    tests_dir = django_src / "tests"
    if not tests_dir.exists():
        print(f"ERROR: Django tests not found at {tests_dir}", file=sys.stderr)
        sys.exit(1)

    cmd = [
        sys.executable,
        str(tests_dir / "runtests.py"),
        "--settings", settings,
        *remaining,
    ]

    env = os.environ.copy()
    # Ensure the repo root is on PYTHONPATH so test settings and the backend
    # package are importable by Django's test runner.
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(ROOT) + (":" + existing if existing else "")

    server = None
    if quack:
        from tests.quack_support import QuackServer

        server = QuackServer()
        env["DJANGO_DUCKDB_QUACK_URI"] = server.uri
        env["DJANGO_DUCKDB_QUACK_TOKEN"] = server.token
        print("Quack server:", server.uri)

    print("Running:", " ".join(cmd))
    try:
        result = subprocess.run(cmd, cwd=str(django_src), env=env)
    finally:
        if server is not None:
            server.stop()
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
