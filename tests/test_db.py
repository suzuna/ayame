import sqlite3

import pytest

from ayame.db import get_meta, set_meta, transaction


def test_transaction_commits(conn):
    with transaction(conn):
        set_meta(conn, "k", "v")
    assert get_meta(conn, "k") == "v"
    assert not conn.in_transaction


def test_transaction_rolls_back_on_error(conn):
    with pytest.raises(RuntimeError, match="boom"):
        with transaction(conn):
            set_meta(conn, "k", "v")
            raise RuntimeError("boom")
    assert get_meta(conn, "k") is None
    assert not conn.in_transaction


def test_error_is_kept_when_sqlite_has_already_rolled_back(conn):
    set_meta(conn, "k", "v")
    # OR ROLLBACK makes SQLite roll the transaction back by itself, as it does
    # when the disk is full. A ROLLBACK after that fails ("no transaction is
    # active"), and its error used to replace this one.
    with pytest.raises(sqlite3.IntegrityError):
        with transaction(conn):
            set_meta(conn, "other", "x")
            conn.execute("INSERT OR ROLLBACK INTO meta (key, value) VALUES ('k', 'w')")
    assert get_meta(conn, "other") is None
    assert get_meta(conn, "k") == "v"
    # The connection is ready for the next transaction.
    with transaction(conn):
        set_meta(conn, "other", "y")
    assert get_meta(conn, "other") == "y"
