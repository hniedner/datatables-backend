"""check_api.py: a break of the public API in BASE..HEAD fails unless a commit of the range declares it (#476,
decision 009).

Each test builds a scratch repository whose first commit holds a small `datatables_backend` package (API of
test_check_release.py), commits a change to it, and calls the script's `main` the way the workflow does.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

import check_api
from test_check_release import API
from test_check_release import KEYWORD_ONLY
from test_check_release import PUBLIC
from test_check_release import REMOVED
from test_check_release import TABLES
from test_check_release import commit
from test_cliff_config import build_repo


def changed(tmp_path: Path, message: str, files: dict[str, str | None]) -> Path:
    """The package of API, then one commit with `message` that writes `files`."""
    repo = build_repo(tmp_path, 'v0.1.0', files={n: t for n, t in API.items() if t is not None})
    commit(repo, message, files)
    return repo


def run(repo: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.chdir(repo)
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    for name in [n for n in os.environ if n in ('GIT_DIR', 'GIT_WORK_TREE')]:
        monkeypatch.delenv(name)
    return check_api.main(list(args))


@pytest.mark.parametrize('base', ['HEAD~1', '', '0' * 40], ids=['base', 'no base', 'base not in the clone'])
def test_an_undeclared_break_fails_naming_each_break_and_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], base: str
) -> None:
    """#455: a parameter made keyword-only and a public method removed in a `fix:` commit. Each break gets its own
    line, so the author sees every one; griffe colours its explanation by default, and an escape sequence reaches the
    CI log as it is. Without a usable base the check runs on HEAD~1..HEAD, not on nothing."""
    tables = PUBLIC.replace('page(self, start)', 'page(self, *, start)').replace('    def put(self, key): ...\n', '')
    repo = changed(tmp_path, 'fix: tidy Table', {TABLES: tables})
    assert run(repo, monkeypatch, 'HEAD', *([base] if base else [])) == 1
    error = capsys.readouterr().err
    named = [('Table.page' in line, 'Table.put' in line) for line in error.splitlines()]
    assert named.count((True, False)) == 1
    assert named.count((False, True)) == 1
    assert 'fix!:' in error
    assert 'BREAKING CHANGE:' in error
    assert not re.search(r'\[[0-9;]*m', error)  # an escape sequence, with or without its ESC


@pytest.mark.parametrize(
    'message',
    [
        'fix!: make Table.page keyword-only',
        'fix(tables)!: make Table.page keyword-only',
        'fix: make Table.page keyword-only\n\nBREAKING CHANGE: pass start by keyword',
        'fix: make Table.page keyword-only\n\nBREAKING-CHANGE: pass start by keyword',
        'fix: make Table.page keyword-only\n\nRefs: #1\nBREAKING CHANGE: pass start by keyword\nCo-Authored-By: a',
        'fix: make Table.page keyword-only\n\nCloses #12\nBREAKING CHANGE: pass start by keyword',
        'fix: make Table.page keyword-only\n\nRefs: a long value\nwrapped on\nBREAKING CHANGE: pass start by keyword',
        'fix: make Table.page keyword-only\n\nWhy it changes.\n\nBREAKING CHANGE: pass start by keyword',
    ],
    ids=[
        'bang',
        'bang after a scope',
        'footer',
        'hyphenated footer',
        'footer among trailers',
        'footer after a Token #value line',
        'footer after a wrapped value',
        'footer after a prose paragraph',
    ],
)
def test_a_declared_break_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    """The declaration git-cliff reads (decision 009) is the way through; a check that misses one of its forms blocks
    a correctly marked change."""
    repo = changed(tmp_path, message, KEYWORD_ONLY)
    assert run(repo, monkeypatch, 'HEAD', 'HEAD~1') == 0


@pytest.mark.parametrize(
    'message',
    [
        'fix: make Table.page keyword-only\n\nThis is no BREAKING CHANGE: for callers, we hope.',
        'fix: make Table.page keyword-only\n\nWe drop the old form.\nBREAKING CHANGE: pass start by keyword',
        'fix: make Table.page keyword-only\nBREAKING CHANGE: pass start by keyword',
    ],
    ids=['inside a sentence', 'a line after prose', 'no blank line after the header'],
)
def test_breaking_change_outside_a_footer_is_no_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    """git-cliff reads only a footer, a paragraph after the header's blank line that opens with a `Token: value` line
    (seen with git-cliff 2.14.2), so a message that has the words elsewhere, even at the start of a line, leaves the
    version a patch: a search of the lines would pass it."""
    repo = changed(tmp_path, message, KEYWORD_ONLY)
    assert run(repo, monkeypatch, 'HEAD', 'HEAD~1') == 1


@pytest.mark.parametrize(
    'files',
    [
        {TABLES: PUBLIC.replace('    def _cache(self, key): ...\n', '')},
        {'src/datatables_backend/_plan.py': 'def plan(*, request): ...\n'},
        {TABLES: PUBLIC + '\n\ndef count(table): ...\n', 'src/datatables_backend/extra.py': 'def more(x): ...\n'},
    ],
    ids=['private method removed', 'private module changed', 'public names added'],
)
def test_a_change_that_breaks_no_public_name_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str | None]
) -> None:
    """Private names and modules are free to change and an addition breaks nobody: refusing them would make every
    refactor declare a break, and the version would climb for nothing."""
    repo = changed(tmp_path, 'fix: x', files)
    assert run(repo, monkeypatch, 'HEAD', 'HEAD~1') == 0


def test_the_break_is_read_from_the_commits_not_the_working_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A break committed and then undone in the working tree is still in HEAD: reading the files misses it."""
    repo = changed(tmp_path, 'fix: drop Table.put', REMOVED)
    (repo / TABLES).write_text(PUBLIC)
    assert run(repo, monkeypatch, 'HEAD', 'HEAD~1') == 1


def test_a_break_declared_by_an_earlier_commit_of_the_range_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reviewed pull request often adds `fix: address review` after its `fix!:` commit: a check that reads only the
    newest commit's header refuses the correctly marked change."""
    repo = changed(tmp_path, 'fix!: make Table.page keyword-only', KEYWORD_ONLY)
    commit(repo, 'fix: address review', {'src/datatables_backend/extra.py': 'def more(x): ...\n'})
    assert run(repo, monkeypatch, 'HEAD', 'HEAD~2') == 0


def test_a_pull_request_behind_its_base_is_compared_from_where_it_forked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The base gained a public name after the branch forked: comparing the base's tip with the head reports the name
    as removed, and tells the author to declare a break the change never made."""
    repo = changed(tmp_path, 'feat: add count', {TABLES: PUBLIC + '\n\ndef count(table): ...\n'})
    base = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True, text=True, check=True).stdout
    subprocess.run(['git', 'checkout', '-q', '-b', 'topic', 'HEAD~1'], cwd=repo, capture_output=True, check=True)
    commit(repo, 'fix: x', {'src/datatables_backend/extra.py': 'def more(x): ...\n'})
    assert run(repo, monkeypatch, 'HEAD', base.strip()) == 0


def test_the_script_run_as_ci_runs_it_fails_on_an_undeclared_break(tmp_path: Path) -> None:
    """CI runs the file, not `main`: a lost `sys.exit(main())` would let every break through with exit status 0."""
    repo = changed(tmp_path, 'fix: drop Table.put', REMOVED)
    script = Path(check_api.__file__)
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
    run = subprocess.run(
        [sys.executable, script, 'HEAD', 'HEAD~1'], cwd=repo, env=env, capture_output=True, check=False
    )
    assert run.returncode == 1
    assert b'Table.put' in run.stderr


PRIVATE = 'src/datatables_backend/_tables.py'
FETCH = 'src/datatables_backend/_fetch.py'
TABLE = PUBLIC.split('\n\n\n')[0] + '\n'
# Table and fetch defined in private modules and offered by the public one, as opensearch offers IndexColumn (#617)
MOVED: dict[str, str | None] = {
    TABLES: "from ._fetch import fetch\nfrom ._tables import Table\n\n__all__ = ['Table', 'fetch']\n",
    PRIVATE: TABLE,
    FETCH: 'def fetch(request): ...\n',
}


@pytest.mark.parametrize(
    ('head', 'status'),
    [
        ({**MOVED, PRIVATE: TABLE.replace('    def put(self, key): ...\n', '')}, 1),
        ({**MOVED, FETCH: 'def fetch(request, *, extra): ...\n'}, 1),
        (MOVED, 0),
    ],
    ids=['class moved and broken', 'function moved and broken', 'both moved unchanged'],
)
def test_an_object_that_moves_to_a_private_module_is_compared_with_what_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: dict[str, str | None], status: int
) -> None:
    """griffe marks a name seen before it follows an alias, so a public class or function that moves to a private
    module and is offered from its old place, as `IndexColumn` moved to `_opensearch.columns`, was never compared with
    what it was: a break made with the move passed (MEASURED with griffelib 2.4, #617). A move alone breaks nothing."""
    repo = changed(tmp_path, 'fix: x', head)
    assert run(repo, monkeypatch, 'HEAD', 'HEAD~1') == status


def test_a_name_that_named_another_librarys_object_is_left_to_griffe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A public name that offered another library's class, which griffe cannot load, and now names one of ours has no
    old object to compare with: following its alias raised `AliasResolutionError`, so the check crashed instead of
    answering."""
    base = {
        TABLES: "from json import JSONDecoder as Table\n\n__all__ = ['Table', 'fetch']\n\n\ndef fetch(request): ...\n"
    }
    repo = build_repo(tmp_path, 'v0.1.0', files={'src/datatables_backend/__init__.py': '', **base})
    commit(repo, 'fix: x', {**MOVED, FETCH: 'def fetch(request): ...\n'})
    assert run(repo, monkeypatch, 'HEAD', 'HEAD~1') == 0


STORE = 'src/datatables_backend/cache.py'
PROTOCOLS = (
    'class TotalStore:\n    def get(self, key): ...\n    def put(self, key, total): ...\n\n\n'
    'class OtherStore:\n    def get(self, key): ...\n'
)


@pytest.mark.parametrize(
    ('change', 'status'),
    [
        (('class TotalStore:\n    def get(self, key)', 'class TotalStore:\n    def get(self, key, /)'), 0),
        (('def put(self, key, total)', 'def put(self, key, total, /)'), 0),
        (('class OtherStore:\n    def get(self, key)', 'class OtherStore:\n    def get(self, key, /)'), 1),
        (('    def put(self, key, total): ...\n', ''), 1),
        (('class TotalStore:\n    def get(self, key)', 'class TotalStore:\n    def get(self, *, key)'), 1),
    ],
    ids=[
        'accepted: get positional-only',
        'accepted: put positional-only',
        'same change elsewhere',
        'put removed',
        'get keyword-only',
    ],
)
def test_only_the_accepted_change_passes_undeclared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: tuple[str, str], status: int
) -> None:
    """#456 made `TotalStore`'s `get` and `put` take their parameters by position only, which relaxes a Protocol the
    library calls by position (owner 2026-12-17): the check accepts that change by name, and nothing wider, so the same
    change on another class or any other break of the class still fails."""
    repo = build_repo(tmp_path, 'v0.1.0', files={'src/datatables_backend/__init__.py': '', STORE: PROTOCOLS})
    commit(repo, 'feat: x', {STORE: PROTOCOLS.replace(*change)})
    assert run(repo, monkeypatch, 'HEAD', 'HEAD~1') == status
