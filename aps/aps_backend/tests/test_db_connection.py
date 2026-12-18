"""Unit tests for ConnectionManager session initialisation.

The APS backend talks to the shared repository database, where every APS
table lives in the `aps` schema. Every session must therefore set
``search_path`` (and UTC) before serving queries; a regression here makes
every unqualified query fail with "relation does not exist".
"""

import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from repository.db_connection import ConnectionManager, DatabaseConfig


def _executed_statements(mock_connect) -> list:
    """Return the SQL statements executed on the session cursor."""
    conn = mock_connect.return_value
    cursor = conn.cursor.return_value.__enter__.return_value
    return [call.args[0] for call in cursor.execute.call_args_list]


def test_get_connection_targets_aps_schema_and_utc():
    with patch("repository.db_connection.psycopg2.connect") as mock_connect:
        conn = ConnectionManager(DatabaseConfig(host="h", dbname="d")).get_connection()

    statements = _executed_statements(mock_connect)
    assert any("TIME ZONE" in statement and "UTC" in statement for statement in statements)
    assert any("search_path" in statement and "aps" in statement for statement in statements)
    # Batch operations manage their own transactions; the session itself
    # stays in autocommit (legacy contract).
    assert conn.autocommit is True
