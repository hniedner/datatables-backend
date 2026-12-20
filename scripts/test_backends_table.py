"""The README's backend table and the CI legs agree with the registry (`datatables_backend._backends`)."""

from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Any

import pytest
from sqlalchemy.engine import make_url
import yaml

import backends_table
from datatables_backend._backends import ENTRIES

ROOT = Path(__file__).parent.parent
JOBS = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
LOCKED = {
    package['name']: package.get('version') for package in tomllib.loads((ROOT / 'uv.lock').read_text())['package']
}


def image_versions(job: dict[str, Any], engine: str) -> set[str]:
    """The server versions a job's services run: each image's tag up to its first `-` (`2025-CU11-...` is 2025), or
    for an extension's image the server version after `-pg` (pgvector's `1.0.0-pg18` is PostgreSQL 18), the images of
    a matrix included. A job without a service runs an embedded database, the package of uv.lock named as the dialect
    (`duckdb`)."""
    if 'services' not in job:
        return {LOCKED[engine]}
    images = [service['image'] for service in job['services'].values()]
    if '${{ matrix.image }}' in images:
        images.remove('${{ matrix.image }}')
        images += [leg['image'] for leg in job['strategy']['matrix']['include']]
    tags = [image.split('@')[0].split(':')[1] for image in images]
    return {tag.rpartition('-pg')[2] if '-pg' in tag else tag.split('-')[0] for tag in tags}


def sql_legs() -> dict[tuple[str, str], set[str]]:
    """Each (dialect, driver) a job's `DTB_SQL_URL` or `DTB_SQL_ASYNC_URL` names, with the versions it runs on. The
    URL is read by SQLAlchemy: `postgresql+psycopg_async` is the driver `psycopg`."""
    legs: dict[tuple[str, str], set[str]] = {}
    for job in JOBS.values():
        env = job.get('env', {})
        for url in (env[name] for name in ('DTB_SQL_URL', 'DTB_SQL_ASYNC_URL') if name in env):
            dialect = make_url(url).get_dialect()
            legs.setdefault((dialect.name, dialect.driver), set()).update(image_versions(job, dialect.name))
    return legs


def test_the_committed_readme_holds_the_table_the_registry_renders():
    """SPEC-A14.3: an entry changed without the README, or the README edited by hand, fails here."""
    assert backends_table.main(['--check', '--readme', str(ROOT / 'README.md')]) == 0


def test_the_check_fails_on_a_readme_with_one_row_changed(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """SPEC-A14.3: the check compares the rows, not only the markers."""
    readme = tmp_path / 'README.md'
    text = (ROOT / 'README.md').read_text()
    assert '| supported |' in text
    readme.write_text(text.replace('| supported |', '| untested |', 1))
    assert backends_table.main(['--check', '--readme', str(readme)]) == 1
    assert 'scripts/backends_table.py' in capsys.readouterr().err  # it names the command that fixes it


def test_writing_the_table_makes_the_check_pass(tmp_path: Path):
    readme = tmp_path / 'README.md'
    readme.write_text((ROOT / 'README.md').read_text().replace('| supported |', '| untested |', 1))
    assert backends_table.main(['--readme', str(readme)]) == 0
    assert readme.read_text() == (ROOT / 'README.md').read_text()


def test_a_readme_without_the_markers_is_an_error(tmp_path: Path):
    readme = tmp_path / 'README.md'
    readme.write_text('# A README\n')
    with pytest.raises(SystemExit, match='markers'):
        backends_table.main(['--check', '--readme', str(readme)])


def test_each_entry_is_listed_once():
    """Two entries of one combination, even with different labels, would show two statuses for it, and `supported`
    would answer True if either is supported."""
    keys = [(entry.platform, entry.engine, entry.driver) for entry in ENTRIES]
    assert len(keys) == len(set(keys))


def test_the_supported_sql_entries_are_the_ci_legs_and_run_their_versions():
    """SPEC-A14.4: a new leg, a dropped one or a new image leaves the table behind and fails here. SQLite runs on the
    default `tests` job, where no server and no URL is given, so its entries are left out."""
    pytest.importorskip('duckdb_engine', reason="the duckdb job's URL needs duckdb-engine (the duckdb group)")
    supported = {
        (entry.engine, entry.driver): set(entry.versions)
        for entry in ENTRIES
        if entry.platform == 'sqlalchemy' and entry.status == 'supported' and entry.engine != 'sqlite'
    }
    assert supported == sql_legs()


@pytest.mark.parametrize('engine', ['opensearch', 'elasticsearch', 'mongodb'])
def test_each_search_entry_runs_the_versions_of_its_job(engine: str):
    """SPEC-A14.4: the OpenSearch, the Elasticsearch and the MongoDB entry, each with the job of its name."""
    (entry,) = (entry for entry in ENTRIES if entry.engine == engine and entry.status == 'supported')
    assert set(entry.versions) == {leg['version'] for leg in JOBS[engine]['strategy']['matrix']['include']}


def test_each_supported_django_entry_runs_the_djangos_of_ci():
    """SPEC-A14.4: the locked Django (by its major and minor version, as a patch release changes no answer) and the
    oldest, which `minimum-versions` pins on every leg and `postgresql-psycopg2-asyncpg` installs. A bump of the lock's
    minor version or of the oldest leaves the table behind and fails here."""
    major, minor, *_ = str(LOCKED['django']).split('.')
    pinned = [
        [pin.removeprefix('django==') for pin in leg['pins'].split() if pin.startswith('django==')]
        for leg in JOBS['minimum-versions']['strategy']['matrix']['include']
    ]
    assert all(len(leg) == 1 for leg in pinned), pinned  # every leg pins Django once
    oldest = {version for (version,) in pinned}
    oldest |= {
        step['run'].removeprefix('uv pip install django==')
        for step in JOBS['postgresql-psycopg2-asyncpg']['steps']
        if str(step.get('run', '')).startswith('uv pip install django==')
    }
    assert len(oldest) == 1, oldest
    expected = {f'Django {major}.{minor}', *(f'Django {version}' for version in oldest)}
    entries = [entry for entry in ENTRIES if entry.platform == 'django' and entry.status == 'supported']
    assert entries
    assert all(set(entry.versions) == expected for entry in entries), entries
