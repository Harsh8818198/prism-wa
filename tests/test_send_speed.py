"""A broadcast must not open a database connection for every message, and must have many messages with Meta at once
without taking more connections for it (the database may be shared with another service)."""
from __future__ import annotations

import threading
import time

import pytest

from prism_wa import send


class FakeConnection:
    def __init__(self, book):
        self.book, self.closed = book, False

    def rollback(self):
        if self.book.broken:
            raise RuntimeError("the server closed the connection")

    def close(self):
        self.closed = True


class Book:
    def __init__(self):
        self.opened, self.broken = [], False

    def connect(self):
        conn = FakeConnection(self)
        self.opened.append(conn)
        return conn


def test_the_pool_reuses_its_connections_and_never_opens_more_than_its_size():
    book = Book()
    pool = send._Pool(book.connect, 3)
    busy, most, lock = [0], [0], threading.Lock()

    def borrow():
        conn = pool()
        with lock:
            busy[0] += 1
            most[0] = max(most[0], busy[0])
        time.sleep(0.005)
        with lock:
            busy[0] -= 1
        conn.close()

    threads = [threading.Thread(target=borrow) for _ in range(30)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(book.opened) <= 3 and most[0] <= 3
    assert not any(c.closed for c in book.opened)          # handed back, not closed
    pool.close()
    assert all(c.closed for c in book.opened)


def test_closing_a_borrowed_connection_twice_gives_it_back_once():
    pool = send._Pool(Book().connect, 1)
    conn = pool()
    conn.close()
    conn.close()                                           # a second release would raise on a bounded semaphore
    pool().close()


def test_a_dead_connection_is_dropped_and_a_new_one_opened():
    book = Book()
    pool = send._Pool(book.connect, 2)
    conn = pool()
    book.broken = True
    conn.close()
    book.broken = False
    pool().close()
    assert len(book.opened) == 2 and book.opened[0].closed


def test_a_connection_that_cannot_be_opened_frees_its_place():
    def refuse():
        raise OSError("no route")

    pool = send._Pool(refuse, 1)
    for _ in range(3):                                     # would hang on the second try if the place were kept
        with pytest.raises(OSError):
            pool()


@pytest.mark.parametrize("value,expected", [(None, 24), ("8", 8), ("500", 64), ("0", 1), ("many", 24)])
def test_how_many_messages_are_with_meta_at_once(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("WA_SEND_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("WA_SEND_CONCURRENCY", value)
    assert send._default_concurrency() == expected


@pytest.mark.parametrize("value,expected", [(None, 4), ("1", 2), ("99", 16)])
def test_how_many_database_connections_a_pass_shares(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("WA_SEND_DB_CONNECTIONS", raising=False)
    else:
        monkeypatch.setenv("WA_SEND_DB_CONNECTIONS", value)
    assert send._default_db_connections() == expected
