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
    """One combination: ``engine`` is SQLAlchemy's dialect name, or ``opensearch`` or ``elasticsearch`` (both answered
    by the ``opensearch`` platform's backend), or ``mongodb``, or on the ``django`` platform the database under
    Django's own backend (``other`` for any the list does not name); ``driver`` is the dialect's driver name, or None
    where the platform has one client; ``label`` is how the README names the driver and its mode."""

    platform: Literal['sqlalchemy', 'opensearch', 'mongodb', 'django']
    engine: str
    driver: str | None
    status: Status
    label: str
    versions: tuple[str, ...] = ()
    note: str = ''


def _supported_sql(
    engine: str, versions: tuple[str, ...], *drivers: tuple[str, str], note: str = ''
) -> tuple[Entry, ...]:
    return tuple(Entry('sqlalchemy', engine, driver, 'supported', label, versions, note) for driver, label in drivers)


ENTRIES: tuple[Entry, ...] = (
    # The default `tests` job of ci.yml
    *_supported_sql(
        'sqlite',
        ('the one Python ships',),
        ('pysqlite', 'sqlite3'),
        ('aiosqlite', 'aiosqlite'),
        note='3.40.1 is the oldest tested',
    ),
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
    # The `mariadb` and `mariadb-mysqlclient` jobs
    *_supported_sql(
        'mariadb',
        ('12.3',),
        ('pymysql', 'pymysql'),
        ('aiomysql', 'aiomysql'),
        ('mysqldb', 'mysqlclient 2.3 (sync only)'),
        note='A search by meaning needs MariaDB 11.7 or later.',
    ),
    # The `sqlserver` job's matrix
    *_supported_sql(
        'mssql',
        ('2025', '2022'),
        ('pyodbc', 'pyodbc (ODBC Driver 18)'),
        ('aioodbc', 'aioodbc (ODBC Driver 18)'),
        note='A search by meaning needs SQL Server 2025 or later, Azure SQL or Fabric (the last two not tested).',
    ),
    # The `oracle` job
    Entry(
        'sqlalchemy',
        'oracle',
        'oracledb',
        'supported',
        'python-oracledb (sync and async)',
        ('23.26.4',),
        note='A search by meaning needs Oracle Database 23.4 or later.',
    ),
    # The `opensearch` job's matrix
    Entry('opensearch', 'opensearch', None, 'supported', 'opensearch-py (sync and async)', ('3.10.0', '2.19.7')),
    # The `elasticsearch` job's matrix: the OpenSearch backend with elasticsearch-py (SPEC-L1.1 to L1.7)
    Entry(
        'opensearch',
        'elasticsearch',
        None,
        'supported',
        'elasticsearch-py (sync and async)',
        ('9.5.7', '8.19.26'),
        note='An 8.x server needs elasticsearch-py 8.19 (`elasticsearch<9`); client 9 refuses it.',
    ),
    # The `mongodb` job's matrix
    Entry('mongodb', 'mongodb', None, 'supported', 'pymongo (sync and async)', ('9.0.9', '8.0.40')),
    # The `duckdb` job; the version is the `duckdb` package of uv.lock, as the database runs in the process
    Entry(
        'sqlalchemy',
        'duckdb',
        'duckdb_engine',
        'supported',
        'duckdb-engine (sync only)',
        ('2.0.1',),
        note='A search by meaning needs DuckDB 1.1 or later; before 2.0 a zero vector ranks farthest under cosine.',
    ),
    Entry(
        'sqlalchemy',
        'duckdb',
        None,
        'unsupported',
        'async (none exists)',
        note="DuckDB has no async driver; SQLAlchemy's `create_async_engine` refuses it (`InvalidRequestError`).",
    ),
    # DjangoTable, on Django's own connection: the locked Django on the `tests`, `postgresql`, `mysql-mysqlclient` and
    # `mariadb-mysqlclient` jobs, Django 5.2 on `minimum-versions`, `postgresql-psycopg2-asyncpg` and the two
    # mysqlclient jobs; the versions are Django's
    Entry('django', 'sqlite', 'pysqlite', 'supported', 'sqlite3', ('Django 6.1', 'Django 5.2')),
    Entry(
        'django',
        'postgresql',
        'psycopg',
        'supported',
        'psycopg 3 (PostgreSQL 18)',
        ('Django 6.1', 'Django 5.2'),
    ),
    Entry(
        'django',
        'postgresql',
        'psycopg2',
        'supported',
        'psycopg2 (PostgreSQL 18)',
        ('Django 6.1', 'Django 5.2'),
    ),
    Entry(
        'django',
        'mysql',
        'mysqldb',
        'supported',
        'mysqlclient (MySQL 8.4)',
        ('Django 6.1', 'Django 5.2'),
    ),
    Entry(
        'django',
        'mariadb',
        'mysqldb',
        'supported',
        'mysqlclient (MariaDB 12.3)',
        ('Django 6.1', 'Django 5.2'),
    ),
    Entry(
        'django',
        'other',
        None,
        'unsupported',
        "Django's Oracle backend, and third-party ones",
        note='Refused (`SchemaError`) when a request is answered: answer them with `SQLTable` over SQLAlchemy.',
    ),
)


def supported(platform: str, engine: str, driver: str | None) -> bool:
    """Whether CI runs the whole suite on this combination."""
    return any(
        (entry.platform, entry.engine, entry.driver, entry.status) == (platform, engine, driver, 'supported')
        for entry in ENTRIES
    )
