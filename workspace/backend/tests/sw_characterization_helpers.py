"""Test helpers for observing lock ordering at real SW P1 HTTP entries."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from sqlalchemy import event

from tests.test_approval_characterization_postgres import wait_for_lock


def requests_wait_in_order(engine, fragments, first, second):
    """Hold the first request after SQL takes its lock, then observe the second wait."""
    locked, release = Event(), Event()
    holder = []

    def pause_first_statement(conn, _cursor, statement, _params, _context, _many):
        if not holder and all(fragment in statement for fragment in fragments):
            holder.append(conn.connection.driver_connection.get_backend_pid())
            locked.set()
            assert release.wait(8)

    event.listen(engine, "after_cursor_execute", pause_first_statement)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            earlier = workers.submit(first)
            try:
                assert locked.wait(5)
                later = workers.submit(second)
                wait_for_lock(engine, holder[0], "%" + "%".join(fragments) + "%", later)
            finally:
                release.set()
            return earlier.result(timeout=8), later.result(timeout=8)
    finally:
        event.remove(engine, "after_cursor_execute", pause_first_statement)
