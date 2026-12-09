from tests.test_network_event_poll import check_network_poll_keeps_legacy_statements_and_cursor_order


def test_network_poll_keeps_legacy_postgres_statements_for_a_type_prefix(postgres_scratch):
    """A type prefix goes through the PostgreSQL skip scan of event types."""
    engine, _ = postgres_scratch
    check_network_poll_keeps_legacy_statements_and_cursor_order(
        engine, "workspace.agent", ["g-notice", "e-later", "d-equal"])
