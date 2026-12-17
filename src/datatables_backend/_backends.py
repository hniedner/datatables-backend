"""The backend combinations the library knows, each with a status (PRD-A14, decision 024).

The SQL backend logs ``datatables_untested_backend`` for a dialect and driver that is not a supported entry, and
``scripts/backends_table.py`` renders the README's backend table from ``ENTRIES``. A combination that is not listed
is untested. Versions are shown, never matched.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type Status = Literal['supported', 'untested', 'unsupported']


@dataclass(frozen=True)
class Entry:
    """One combination: ``engine`` is SQLAlchemy's dialect name or ``opensearch``; ``driver`` is the dialect's driver
    name, or None where the platform has one client; ``label`` is how the README names the driver and its mode."""

    platform: Literal['sqlalchemy', 'opensearch']
    engine: str
    driver: str | None
    status: Status
    label: str
    versions: tuple[str, ...] = ()
    note: str = ''


def _supported_sql(engine: str, versions: tuple[str, ...], *drivers: tuple[str, str]) -> tuple[Entry, ...]:
    return tuple(Entry('sqlalchemy', engine, driver, 'supported', label, versions) for driver, label in drivers)


ENTRIES: tuple[Entry, ...] = (
    # The default `tests` job of ci.yml
    *_supported_sql('sqlite', ('the one Python ships',), ('pysqlite', 'sqlite3'), ('aiosqlite', 'aiosqlite')),
    # The `postgresql` and `postgresql-psycopg2-asyncpg` jobs
    *_supported_sql(
        'postgresql',
        ('18',),
        ('psycopg', 'psycopg 3 (sync and async)'),
        ('psycopg2', 'psycopg2'),
        ('asyncpg', 'asyncpg'),
    ),
    # The `mysql` and `mysql-mysqlclient` jobs
    *_supported_sql(
        'mysql', ('8.4',), ('pymysql', 'pymysql'), ('aiomysql', 'aiomysql'), ('mysqldb', 'mysqlclient 2.3 (sync only)')
    ),
    # The `mariadb` job
    *_supported_sql('mariadb', ('12.3',), ('pymysql', 'pymysql'), ('aiomysql', 'aiomysql')),
    # The `sqlserver` job's matrix
    *_supported_sql(
        'mssql', ('2025', '2022'), ('pyodbc', 'pyodbc (ODBC Driver 18)'), ('aioodbc', 'aioodbc (ODBC Driver 18)')
    ),
    # The `opensearch` job's matrix
    Entry('opensearch', 'opensearch', None, 'supported', 'opensearch-py (sync and async)', ('3.10.0', '2.19.7')),
    # The discovery run of 2026-12-15, issue #440
    Entry(
        'sqlalchemy',
        'duckdb',
        'duckdb_engine',
        'untested',
        'duckdb-engine',
        note='A search by day finds a `DateTime` row by its time and reads a `TIMESTAMPTZ` in the session zone '
        '([#440](https://github.com/hniedner/datatables-backend/issues/440)).',
    ),
    Entry(
        'sqlalchemy',
        'duckdb',
        None,
        'unsupported',
        'async (none exists)',
        note="DuckDB has no async driver; SQLAlchemy's `create_async_engine` refuses it (`InvalidRequestError`).",
    ),
)


def supported(platform: str, engine: str, driver: str | None) -> bool:
    """Whether CI runs the whole suite on this combination."""
    return any(
        (entry.platform, entry.engine, entry.driver, entry.status) == (platform, engine, driver, 'supported')
        for entry in ENTRIES
    )
