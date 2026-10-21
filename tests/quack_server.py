"""
Run a DuckDB Quack server for the test suite.

    python -m tests.quack_server PORT TOKEN [DATABASE]

Serves DATABASE (default: in-memory) on quack:localhost:PORT, prints
"ready" once it accepts connections, and exits when stdin closes, so the
parent process controls its lifetime through the pipe.

The server is configured the way the README asks a project's server to be:
default_transaction_invalidation_policy is server-global, so the backend
checks it rather than setting it from each client.  Pass --default-policy to
leave DuckDB 2.0's default in place (used to test that check).
"""

import os
import sys

import duckdb


def main(argv):
    default_policy = "--default-policy" in argv
    args = [a for a in argv if a != "--default-policy"]
    port, token = args[0], args[1]
    database = args[2] if len(args) > 2 else ":memory:"
    con = duckdb.connect(database)
    if not default_policy:
        con.execute(
            "SET default_transaction_invalidation_policy = "
            "'SYNTACTIC_ERRORS_DO_NOT_INVALIDATE'"
        )
    con.execute(
        "CALL quack_serve(?, token = ?)", ["quack:localhost:%s" % port, token]
    )
    print("ready", flush=True)
    sys.stdin.read()
    # A DuckDB that is still serving hangs the interpreter at exit.
    os._exit(0)


if __name__ == "__main__":
    main(sys.argv[1:])
