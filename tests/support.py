"""Shared helpers for the test suite."""

import sqlite3


def fetch_all(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()
