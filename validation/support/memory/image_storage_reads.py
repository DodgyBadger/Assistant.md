"""Observe real SQLite column access without replacing storage or query results."""

import sqlite3
from contextlib import contextmanager


@contextmanager
def image_blob_reads():
    """Instrument connection creation; real SQLite executes every original query."""
    reads = []
    connect = sqlite3.connect

    def authorize(action, table, column, database, source):
        if (
            action == sqlite3.SQLITE_READ
            and table == "chat_image_blobs"
            and column == "data"
        ):
            reads.append((table, column))
        return sqlite3.SQLITE_OK

    def observed_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_authorizer(authorize)
        return connection

    # This adds a read observer at the SQLite boundary. It neither supplies data
    # nor changes admission, persistence, results or application collaborators.
    sqlite3.connect = observed_connect
    try:
        yield reads
    finally:
        sqlite3.connect = connect
