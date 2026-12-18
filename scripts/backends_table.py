"""Write the README's backend table from the registry, ``datatables_backend._backends.ENTRIES`` (PRD-A14).

Only the lines between the two markers are written: one row per engine and status, the drivers joined in a cell.
With ``--check`` nothing is written, and the exit status is 1 when the README's table differs from the one the
registry renders.

Usage: backends_table.py [--check] [--readme README.md]
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from datatables_backend._backends import ENTRIES
from datatables_backend._backends import Entry

ROOT = Path(__file__).parent.parent
START = '<!-- The backend table: written by scripts/backends_table.py from datatables_backend/_backends.py -->'
END = '<!-- End of the backend table -->'
NAMES = {
    'sqlite': 'SQLite',
    'postgresql': 'PostgreSQL',
    'mysql': 'MySQL',
    'mariadb': 'MariaDB',
    'mssql': 'SQL Server',
    'opensearch': 'OpenSearch',
    'elasticsearch': 'Elasticsearch',
    'duckdb': 'DuckDB',
    'oracle': 'Oracle Database',
    'mongodb': 'MongoDB',
}
#: The backend's name of a database under Django (the `django` platform)
DJANGO_NAMES = {
    'sqlite': 'Django on SQLite',
    'postgresql': 'Django on PostgreSQL',
    'mysql': 'Django on MySQL',
    'mariadb': 'Django on MariaDB',
    'other': 'Django on another database',
}


def render() -> str:
    """The table, in the order of ``ENTRIES``."""
    rows: dict[tuple[str, str, str], list[Entry]] = {}
    for entry in ENTRIES:
        rows.setdefault((entry.platform, entry.engine, entry.status), []).append(entry)
    lines = ['| Backend | Drivers | Versions CI runs | Status | Note |', '|---|---|---|---|---|']
    for (platform, engine, status), entries in rows.items():
        name = DJANGO_NAMES[engine] if platform == 'django' else NAMES[engine]
        drivers = ', '.join(entry.label for entry in entries)
        versions = ' and '.join(entries[0].versions) or '-'
        notes = ' '.join(dict.fromkeys(entry.note for entry in entries if entry.note))
        lines.append(f'| {name} | {drivers} | {versions} | {status} | {notes} |')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Write the README backend table from the registry.')
    parser.add_argument('--check', action='store_true', help='write nothing; exit 1 when the README differs')
    parser.add_argument('--readme', type=Path, default=ROOT / 'README.md')
    args = parser.parse_args(argv)
    text: str = args.readme.read_text()
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
        sys.exit(f'{args.readme} must hold each of the two markers once, the start before the end:\n{START}\n{END}')
    before, rest = text.split(START)
    after = rest.split(END)[1]
    written = f'{before}{START}\n{render()}\n{END}{after}'
    if not args.check:
        args.readme.write_text(written)
    elif written != text:
        sys.stderr.write(
            f"{args.readme}'s backend table differs from datatables_backend/_backends.py: run "
            '`uv run python scripts/backends_table.py`\n'
        )
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
