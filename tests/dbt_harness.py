"""Run a dbt_runner command line inside the test process, parsing the project once.

A `python -m grid_pipeline.dbt_runner` child spends nearly all its time importing dbt
and parsing the project; the SQL takes well under a second. `run` accepts the same
command line as subprocess.run and uses the same project, profile, adapter and SQL, but
pays for the import and the parse once per pytest process. The real child process is
still exercised by test_publish.py and by test_day_history.py's main test.
"""
from contextlib import redirect_stdout
from functools import cache
import io
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from grid_pipeline.dbt_runner import serialize_windows_notifier


_serialize_once = cache(serialize_windows_notifier)


def _invoke(arguments, env, manifest=None):
    _serialize_once()
    from dbt.cli.main import dbtRunner
    from dbt.adapters.duckdb.connections import DuckDBConnectionManager
    with patch.dict(os.environ, env, clear=True):
        try:
            return dbtRunner(manifest=manifest).invoke(arguments)
        finally:
            # The adapter keeps the database open until the process exits.
            DuckDBConnectionManager.close_all_connections()


@cache
def _parsed_project(project, profiles, database_name, variables):
    """Parse once per database name and --vars value, both of which a manifest records.

    Kept serialized because a build mutates its manifest.
    """
    with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        env = os.environ | {'GRID_DATABASE': str(Path(directory) / database_name)}
        result = _invoke(['parse', '--project-dir', project, '--profiles-dir', profiles,
                          '--target-path', directory, '--log-path', directory, *variables], env)
    assert result.success, result.exception
    return result.result.to_msgpack()


def run(command, *, env, **_):
    """Stand in for subprocess.run on a `python -m grid_pipeline.dbt_runner` command."""
    assert command[:3] == [sys.executable, '-m', 'grid_pipeline.dbt_runner']
    from dbt.contracts.graph.manifest import Manifest
    arguments = list(command[3:])

    def option(name):
        return arguments[arguments.index(name) + 1]

    variables = ('--vars', option('--vars')) if '--vars' in arguments else ()
    manifest = Manifest.from_msgpack(_parsed_project(
        option('--project-dir'), option('--profiles-dir'),
        Path(env['GRID_DATABASE']).name, variables))
    manifest.build_flat_graph()
    output = io.StringIO()
    with redirect_stdout(output):
        result = _invoke(arguments, env, manifest)
    return subprocess.CompletedProcess(
        command, 0 if result.success else 1, output.getvalue(), str(result.exception or ''))
