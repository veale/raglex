"""External Compose entrypoint. Wait for the restored catalogue on every start."""

import os
import sys
import time

import psycopg


def ready():
    # pg_isready can succeed on a standby or a new empty instance. RagLex would
    # create tables in an empty database and start harvesting into the wrong one.
    with psycopg.connect(os.environ["RAGLEX_DB_URL"], connect_timeout=5,
                         options="-c statement_timeout=5000") as conn:
        return conn.execute("""
            SELECT NOT pg_is_in_recovery()
               AND current_setting('transaction_read_only') = 'off'
               AND EXISTS (SELECT FROM pg_extension WHERE extname = 'vector')
               AND EXISTS (SELECT FROM documents)
        """).fetchone()[0]


if __name__ == "__main__":
    while True:
        try:
            if ready():
                break
            reason = "expected a writable, populated catalogue with pgvector"
        except psycopg.Error as exc:
            reason = type(exc).__name__
        print(f"Waiting for external RagLex PostgreSQL ({reason})", file=sys.stderr)
        time.sleep(10)
    os.execvp(sys.argv[1], sys.argv[1:])
