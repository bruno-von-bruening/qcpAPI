"""Use the same bounded SQLite lock wait for server and maintenance connections."""
from contextlib import closing
from pathlib import Path
import sqlite3

from sqlmodel import create_engine


# Let SQLite retry lock acquisition without replaying application side effects.
BUSY_TIMEOUT_SECONDS = 10


def database_engine(database):
    # FastAPI may open and close a session on different pool threads.
    return create_engine(f"sqlite:///{database}", connect_args={
        "check_same_thread": False, "timeout": BUSY_TIMEOUT_SECONDS,
    })


def existing_database(database, *, write=False):
    # Inspection and schema updates must never create a missing database.
    mode = "rw" if write else "ro"
    uri = f"{Path(database).resolve().as_uri()}?mode={mode}"
    return closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS))
