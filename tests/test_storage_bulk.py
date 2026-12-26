"""Bulk raw indexing keeps row order, exact payload text and column types."""
import json

import duckdb

from grid_pipeline.storage import ingest


def test_large_batch_keeps_row_numbers_and_payload_text(tmp_path):
    # More than two 2,048-row DuckDB vectors, with text that a JSON round trip could rewrite.
    rows = [{'period': i, 'value': None if i % 7 == 0 else i / 4, 'note': 'caf\u00e9 "q" \\ {}'}
            for i in range(5000)]
    db = tmp_path / 'grid.duckdb'
    assert ingest(db, tmp_path, 'pjm', 'test', json.dumps({'items': rows}).encode()) == 5000
    with duckdb.connect(str(db)) as conn:
        stored = conn.execute('''SELECT row_number, payload::VARCHAR FROM raw.records
                                 ORDER BY row_number''').fetchall()
        kinds = conn.execute('''SELECT DISTINCT source, dataset, typeof(row_number),
                                    typeof(payload) FROM raw.records''').fetchall()
    assert stored == [(i, json.dumps(row)) for i, row in enumerate(rows)]
    assert kinds == [('pjm', 'test', 'INTEGER', 'JSON')]
