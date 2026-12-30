"""mutation.py (#714): every mutant is planned, run on the tests that cover it, and told as what it was.

The tests give the tool a tiny package with tests of its own and drive it through its command line: ``plan``, a real
coverage run as its docstring asks for, ``run`` and ``report``. ``plan`` needs cosmic-ray, which the dependency group
``mutation`` installs; without it every test that plans skips.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from contextlib import suppress
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING
from typing import Any

from coverage import CoverageData
import pytest

import mutation

if TYPE_CHECKING:
    from pathlib import Path

type Mutant = dict[str, Any]

SHOP = '''"""The labels of a shop."""

LIMIT = 2
UNIT = 'cm'
HALF = LIMIT // 1


def doubled(function):
    return lambda *args: function(*args) * 2


def joined(*parts, sep=' '):
    return sep.join(parts)


def label(name, count):
    if count > LIMIT and name:
        return joined(name, 'many', sep='-')
    return name


@doubled
def masks(first: 'int | None', second: int | None):
    return first | second


def scaled(first, second):
    return first * -second


def stored(text):
    return text or 'none'


def unused():
    return 'never run'
'''
SLOW = """import subprocess


def nap(brief=True):
    seconds = '0' if brief else '20'
    return subprocess.Popen(['sleep', seconds], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""
TESTS = {
    # Names the tests a run really runs, for the test that reads it
    'conftest.py': """import os


def pytest_runtest_call(item):
    if 'RAN' in os.environ:
        with open(os.environ['RAN'], 'a') as log:
            log.write(item.nodeid + '\\n')
""",
    'test_public_names.py': """import datatables_backend.shop


def test_names():
    assert datatables_backend.__all__ == ['shop']
    assert datatables_backend.shop.UNIT == 'cm'
""",
    'test_shop.py': """from datatables_backend import shop


def test_many():
    assert shop.label('pen', 3) == 'pen-many'


def test_few():
    assert shop.label('pen', 2) == 'pen'


def test_masks():
    assert shop.masks(1, 1) == 2


def test_weak():
    assert shop.joined('a', 'b')
    assert shop.scaled(1, 1)
""",
    # test_unit alone sees UNIT change, and it runs no row of the module
    'test_unit.py': """from datatables_backend import shop


def test_unit():
    assert shop.UNIT == 'cm'


def test_joined():
    assert shop.joined('a') == 'a'
""",
    # A server that keeps what a run left there
    'test_server.py': """import os
from pathlib import Path

from datatables_backend import shop


def test_stored():
    assert shop.stored('x')
    if 'SERVER' in os.environ:
        server = Path(os.environ['SERVER'])
        assert not server.exists()
        server.touch()
""",
    'test_slow.py': """import os
from pathlib import Path

from datatables_backend import slow


def test_nap():
    child = slow.nap()
    if 'CHILD' in os.environ:
        Path(os.environ['CHILD']).write_text(str(child.pid))
    child.wait()
""",
}


def package(root: Path, files: dict[str, str]) -> Path:
    home = root / 'src/datatables_backend'
    home.mkdir(parents=True)
    for name, text in files.items():
        (home / name).write_text(text)
    return root


def environment(patch: pytest.MonkeyPatch) -> None:
    """The runs inside a test take nothing from the run around it, its coverage above all."""
    for name in [n for n in os.environ if n.startswith(('COVERAGE_', 'COV_CORE_', 'PYTEST_ADDOPTS', 'MUTATION_'))]:
        patch.delenv(name)
    patch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', '1')


def tool(root: Path, *args: object) -> str:
    """What the command line prints, for the package under ``root``."""
    out = io.StringIO()
    with pytest.MonkeyPatch.context() as patch, redirect_stdout(out):
        environment(patch)
        patch.setattr(mutation, 'ROOT', root)
        patch.setattr(sys, 'argv', ['mutation.py', *map(str, args)])
        mutation.statements.cache_clear()  # it knows a module by its name alone, and every root has its own
        mutation.main()
    return out.getvalue()


def read(path: Path) -> list[Mutant]:
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def write(path: Path, mutants: list[Mutant]) -> Path:
    path.write_text(''.join(json.dumps(each) + '\n' for each in mutants))
    return path


def planned(tmp_path: Path, code: str) -> list[Mutant]:
    pytest.importorskip('cosmic_ray', reason='the plan needs cosmic-ray: uv sync --group mutation')
    tool(package(tmp_path / 'root', {'a.py': code}), 'plan', tmp_path / 'mutants.jsonl')
    return read(tmp_path / 'mutants.jsonl')


@pytest.fixture(scope='module')
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The tiny package, its plan in ``mutants.jsonl`` and its coverage in ``.coverage``."""
    pytest.importorskip('cosmic_ray', reason='the plan needs cosmic-ray: uv sync --group mutation')
    files = {'__init__.py': "__all__ = ['shop']\nKIND = 'label'\n", 'shop.py': SHOP, 'slow.py': SLOW}
    root = package(tmp_path_factory.mktemp('shop'), files)
    for folder in ('tests', 'scripts'):
        (root / folder).mkdir()
    for name, text in TESTS.items():
        (root / 'tests' / name).write_text(text)
    shutil.copy(mutation.__file__, root / 'scripts')
    (root / 'pyproject.toml').write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    tool(root, 'plan', root / 'mutants.jsonl')
    with pytest.MonkeyPatch.context() as patch:
        environment(patch)
        patch.setenv('COVERAGE_CORE', 'ctrace')
        patch.setenv('PYTHONPATH', str(root / 'src'))
        covered = ['--cov=datatables_backend', '--cov-context=test', '--cov-report=']
        command = [sys.executable, '-m', 'pytest', '-q', '-p', 'pytest_cov', *covered]
        subprocess.run(command, cwd=root, check=True, capture_output=True)
    return root


def chosen(shop: Path, *whats: str) -> list[Mutant]:
    """The planned mutants of these ``what``s, in their order; a plan names cosmic-ray's by their kind alone."""
    plan = read(shop / 'mutants.jsonl')
    return [next(each for each in plan if what in (each['what'], each['kind'])) for what in whats]


def ran(shop: Path, tmp_path: Path, mutants: list[Mutant], *args: object) -> list[Mutant]:
    plan, results = write(tmp_path / 'mutants.jsonl', mutants), tmp_path / 'results.jsonl'
    try:
        tool(shop, 'run', plan, shop / '.coverage', results, '--work', tmp_path / 'work', *args)
    except SystemExit as stopped:
        if 'were not judged' not in str(stopped):  # the results tell which, and a test of its own that the run fails
            raise
    return read(results)


# -- the plan ---


@pytest.mark.parametrize(
    ('code', 'whats'),
    [
        ("save(name, mode='w', **rest)", ["drop mode='w'", "'w' -> 'wx'"]),
        ('query.where(a).where(b, c)', ['drop condition a', 'drop condition b', 'drop condition c']),
        ('or_(a, b)', ['drop condition a', 'drop condition b']),
        ('and_(a)', []),  # what is left would be no condition at all
        ('a and b or c', ['drop operand a', 'drop operand a and b', 'drop operand b', 'drop operand c']),
        ("x = 'one two three four'", ["'one two three four' -> 'one two three fourx'"]),
        ("x = 'one two three four five'", []),
        ("def f():\n    'short text'\n    return 'a'", ["'a' -> 'ax'"]),
        ("raise ValueError('too many')", []),
        ("def f(a: 'A' = 'b') -> 'C': ...", ["'b' -> 'bx'"]),
        ("x: 'A' = 'b'", ["'b' -> 'bx'"]),
        ("type T = Literal['a']", []),
        ("x = cast('A', get('b'))", ["'b' -> 'bx'"]),
        ("T = TypeVar('T')", []),
        ("if TYPE_CHECKING:\n    x = 'a'\ny = 'b'", ["'b' -> 'bx'"]),
    ],
)
def test_the_plan_drops_keywords_and_conditions_and_changes_strings(
    tmp_path: Path, code: str, whats: list[str]
) -> None:
    """The tool's own three kinds, with nothing in annotations, type aliases, ``TYPE_CHECKING``, docstrings, raised
    messages and prose. A mutant not planned is a gap nobody is told of; one in a text or a type survives always."""
    own = [each['what'] for each in planned(tmp_path, code) if '/' not in each['kind']]
    assert sorted(own) == sorted(whats)


@pytest.mark.parametrize(
    ('code', 'kinds'),
    [
        ('x = a * b', {'ReplaceBinaryOperator_Mul'}),
        ('x = a | b', {'ReplaceBinaryOperator_BitOr'}),
        ('def f(a, /, *b, c, **k): return g(*b, **{**k})', set[str]()),
        ('def f(a, *, b): ...', set[str]()),
        ('def f(a: int | None, b: Literal[3]) -> int | None: ...', set[str]()),
        ('x: int | None = a', set[str]()),
        ('type T = int | None', set[str]()),
        ('if TYPE_CHECKING:\n    x = 3', set[str]()),
        (
            '@a\ndef f():\n    for x in -b:\n        if x > 1:\n            break\n        continue\n    return True',
            {
                'RemoveDecorator',
                'ZeroIterationForLoop',
                'ReplaceUnaryOperator',
                'AddNot',
                'ReplaceComparisonOperator_Gt',
                'NumberReplacer',
                'ReplaceBreakWithContinue',
                'ReplaceContinueWithBreak',
                'ReplaceTrueWithFalse',
            },
        ),
        (
            'try:\n    x = a and b\nexcept KeyError:\n    x = a or False',
            {'ReplaceAndWithOr', 'ExceptionReplacer', 'ReplaceOrWithAnd', 'ReplaceFalseWithTrue'},
        ),
    ],
)
def test_the_plan_holds_cosmic_rays_operators_where_there_is_one(tmp_path: Path, code: str, kinds: set[str]) -> None:
    """Every kind of cosmic-ray's but those that need a variable named, and none on a ``*`` or a ``|`` that is no
    operator, on an annotation or under ``TYPE_CHECKING``."""
    found = {each['kind'] for each in planned(tmp_path, code) if '/' in each['kind']}
    assert {re.sub(r'(Unary|_[A-Za-z]+)(Operator)?_.*', r'\1\2', kind.removeprefix('core/')) for kind in found} == kinds


# -- the run ---

FEW, MANY, MASKS = (f'tests/test_shop.py::test_{name}' for name in ('few', 'many', 'masks'))
#: Of the kinds KINDS finds, what became of each mutant of shop.py and __init__.py: the test that killed it, or its
#: result
OUTCOMES = [
    ("'shop' -> 'shopx'", 'tests/test_public_names.py::test_names'),  # no test runs a row of __init__.py
    ("'label' -> 'labelx'", 'survived'),
    ('LIMIT = 3', MANY),
    ('LIMIT = 1', FEW),
    ("'cm' -> 'cmx'", 'tests/test_unit.py::test_unit'),  # a test that never runs the row
    ('HALF = LIMIT // 2', 'survived'),
    ('HALF = LIMIT // 0', 'tests/test_server.py'),  # the module no longer imports
    ('return lambda *args: function(*args) * 3', MASKS),
    ('return lambda *args: function(*args) * 1', MASKS),
    ("' ' -> ' x'", 'survived'),
    ('if count >= LIMIT and name:', FEW),
    ('if count != LIMIT and name:', 'survived'),
    ('drop operand count > LIMIT', FEW),
    ('drop operand name', 'survived'),
    ("drop sep='-'", MANY),
    ("'many' -> 'manyx'", MANY),
    ("'-' -> '-x'", MANY),
    ("def masks(first: 'int | None', second: int | None):", MASKS),  # the decorator above it removed
    ('return first + second', MASKS),
    ('return first * not second', 'no change'),  # no Python
    ('drop operand text', 'survived'),
    ("drop operand 'none'", 'survived'),
    ("'none' -> 'nonex'", 'survived'),
    ("'never run' -> 'never runx'", 'uncovered'),
]
KINDS = r'keyword|condition|string|NumberReplacer|RemoveDecorator|Gt_(GtE|NotEq)|BitOr_Add|USub_Not'


@pytest.fixture(scope='module')
def checked(shop: Path, tmp_path_factory: pytest.TempPathFactory) -> tuple[list[Mutant], str]:
    """The results of every mutant of ``OUTCOMES``, and what the run printed."""
    folder = tmp_path_factory.mktemp('checked')
    mutants = [each for each in read(shop / 'mutants.jsonl') if re.search(KINDS, each['kind'])]
    plan, results = write(folder / 'mutants.jsonl', mutants), folder / 'results.jsonl'
    where = ('--work', folder / 'work', '--workers', 2, '--modules', '^(shop|__init__)')
    out = tool(shop, 'run', plan, shop / '.coverage', results, *where)
    return read(results), out


def outcome(result: Mutant) -> str:
    """The test a killed mutant's result names, or the result of any other."""
    failed = re.match(r'(?:FAILED|ERROR) (\S+)', result.get('why', ''))
    return failed.group(1) if result['result'] == 'killed' and failed else result['result']


def test_a_mutant_is_killed_by_the_test_that_sees_it_and_by_no_other(checked: tuple[list[Mutant], str]) -> None:
    """Each mutant of a tiny package, with the test that notices it or the reason none does. Catches a mutant told as
    killed that no test noticed: one left in the copy for the next, a change made at another place than planned, a
    fault of the run; and one told as surviving that a test would notice, as one on a constant, which the test that
    reads it never runs."""
    results, _ = checked
    assert sorted((each['what'], outcome(each)) for each in results) == sorted(OUTCOMES)


def test_the_report_lists_every_mutant_no_test_killed(checked: tuple[list[Mutant], str]) -> None:
    """The survivors and the uncovered, each with its place and its change, and nothing of the killed: what is left out
    here is never looked at."""
    _, out = checked
    listed = [line for line in out.splitlines() if re.match(r'\w[\w ]* \d+ \S+:\d+ ', line)]
    left = [(what, told) for what, told in OUTCOMES if told in ('survived', 'uncovered')]
    assert sorted((line.split(': ', 1)[1], line.split()[0]) for line in listed) == sorted(left)
    row = SHOP[: SHOP.index('if count')].count('\n') + 1
    assert re.search(rf'^survived \d+ shop\.py:{row} condition: drop operand name$', out, re.MULTILINE)
    assert out.startswith(f"{len(OUTCOMES)} mutants {{'")
    assert '  shop.py survived: 7\n' in out


def test_a_mutant_runs_on_the_tests_that_cover_its_row_alone(
    shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One test of its file, the third of four: a kill then names a test that ran the change, and a run of the library
    stays in its hours."""
    monkeypatch.setenv('RAN', str(tmp_path / 'ran'))
    ran(shop, tmp_path, chosen(shop, 'core/ReplaceBinaryOperator_BitOr_Add'))
    assert (tmp_path / 'ran').read_text().splitlines() == [MASKS]


def test_the_slowest_tests_run_last(shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """By the seconds that pytest printed for the coverage run: a quick test that kills spares the slow ones, which
    else run first on nearly every mutant and take the run past its hours."""
    slow = tmp_path / 'slow.txt'
    slow.write_text(f'....\n== slowest durations ==\n9.50s call     {FEW}\n2.00s setup    {MANY}\n4 passed in 12s\n')
    monkeypatch.setenv('RAN', str(tmp_path / 'ran'))
    ran(shop, tmp_path, chosen(shop, "' ' -> ' x'"), '--slow', slow)
    names = (tmp_path / 'ran').read_text().splitlines()
    assert names[-2:] == [MANY, FEW]
    assert len(names) > 2


def test_a_mutant_leaves_nothing_for_the_next(shop: Path, tmp_path: Path) -> None:
    """A killed mutant of shop.py, then one of __init__.py that no test sees, though its test reads shop.py too: with
    the first still in the copy it would be called killed."""
    results = ran(shop, tmp_path, chosen(shop, "'cm' -> 'cmx'", "'label' -> 'labelx'"))
    assert [each['result'] for each in results] == ['killed', 'survived']


def test_a_mutant_no_test_ran_on_is_not_killed(shop: Path, tmp_path: Path) -> None:
    """A coverage file of another commit: the one test it names is gone, so pytest runs none and fails. That is told
    and listed, and is neither a kill nor a survivor."""
    root = shutil.copytree(shop, tmp_path / 'root')
    tests = root / 'tests/test_shop.py'
    tests.write_text(tests.read_text().replace('test_many', 'test_lots'))
    results = ran(root, tmp_path, chosen(shop, "'many' -> 'manyx'"))
    assert [each['result'] for each in results] == ['exit 5']
    assert '\nexit 5 ' in tool(root, 'report', tmp_path / 'results.jsonl')


def test_a_mutant_that_never_ends_is_stopped_with_all_it_started(
    shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mutant's test waits for a child of 20 seconds: a timeout, told and listed, and the child is gone too, or the
    processes of hundreds of mutants pile up on the machine."""
    monkeypatch.setenv('CHILD', str(tmp_path / 'child'))
    results = ran(shop, tmp_path, chosen(shop, 'core/ReplaceTrueWithFalse'), '--limit', 3)
    assert [each['result'] for each in results] == ['timeout']
    with pytest.raises(SystemExit, match='1 mutants were not judged'):
        mutation.check_judged(results)
    assert '\ntimeout ' in tool(shop, 'report', tmp_path / 'results.jsonl')
    assert gone(int((tmp_path / 'child').read_text()))


def gone(process: int) -> bool:
    for _ in range(100):  # the system reaps it a moment after the kill
        try:
            os.kill(process, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


SURVIVORS = ('drop operand text', "drop operand 'none'")


def test_the_server_is_emptied_before_each_mutant(shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests leave a file that fails their next run: without the reset the second mutant would be killed by what
    the first left."""
    monkeypatch.setenv('SERVER', str(tmp_path / 'server'))
    results = ran(shop, tmp_path, chosen(shop, *SURVIVORS), '--reset', 'rm -f "$SERVER"')
    assert [each['result'] for each in results] == ['survived', 'survived']


def test_a_failed_reset_is_told_and_the_next_mutant_runs(shop: Path, tmp_path: Path) -> None:
    """The first reset alone fails: its mutant is listed as not judged, and the rest of the run is not lost."""
    reset = f'[ -e "{tmp_path}/once" ] || {{ touch "{tmp_path}/once"; exit 1; }}'
    results = ran(shop, tmp_path, chosen(shop, *SURVIVORS), '--reset', reset)
    assert [each['result'] for each in results] == ['reset failed', 'survived']
    assert '\nreset failed ' in tool(shop, 'report', tmp_path / 'results.jsonl')


def test_a_killed_run_keeps_the_results_it_had(shop: Path, tmp_path: Path) -> None:
    """The reset of the second mutant kills the tool, once the first result is in the file or after 5 seconds: a runner
    that is lost after hours leaves what it found."""
    plan, results = write(tmp_path / 'mutants.jsonl', chosen(shop, *SURVIVORS)), tmp_path / 'results.jsonl'
    kill = f'for _ in $(seq 100); do [ -s "{results}" ] && break; sleep 0.05; done; kill -9 $PPID'
    reset = f'if [ -e "{tmp_path}/once" ]; then {kill}; fi; touch "{tmp_path}/once"'
    command = [sys.executable, shop / 'scripts/mutation.py', 'run', plan, shop / '.coverage', results]
    with pytest.MonkeyPatch.context() as patch:
        environment(patch)
        stopped = subprocess.run([*command, '--work', tmp_path / 'work', '--reset', reset], check=False)
    assert stopped.returncode == -9
    assert [each['result'] for each in read(results)] == ['survived']


# -- shards and legs ---


def test_the_shards_together_tell_every_mutant_once(shop: Path, tmp_path: Path) -> None:
    """Three shards out of time before their first mutant, so each tells its share as not run: every mutant of the plan
    is in one of them, those no test covers included."""
    plan = read(shop / 'mutants.jsonl')
    told: list[Mutant] = []
    for shard in range(3):
        folder = tmp_path / str(shard)
        folder.mkdir()
        told += ran(shop, folder, plan, '--minutes', 0, '--shard', shard, '--shards', 3)
    assert sorted(each['id'] for each in told) == [each['id'] for each in plan]
    assert {each['result'] for each in told} == {'not run', 'uncovered'}


def test_shards_whose_coverage_differs_tell_every_mutant_once(shop: Path, tmp_path: Path) -> None:
    """Each shard on a server measures a coverage of its own, and a test may cover a row in one and not in the other:
    here the second shard's covers nothing. A share taken of the covered mutants loses some of them."""
    plan, told = read(shop / 'mutants.jsonl'), []
    coverages = [shop / '.coverage', tmp_path / 'nothing']
    empty = CoverageData(str(coverages[1]))
    empty.add_lines({})
    empty.write()
    for shard, coverage in enumerate(coverages):
        results = tmp_path / f'{shard}.jsonl'
        mutants, share = shop / 'mutants.jsonl', ('--shard', shard, '--shards', 2, '--minutes', 0)
        with suppress(SystemExit):  # none was judged, as each ran out of time
            tool(shop, 'run', mutants, coverage, results, '--work', tmp_path / 'work', *share)
        told += read(results)
    assert sorted(each['id'] for each in told) == [each['id'] for each in plan]


def test_a_later_leg_takes_what_the_first_did_not_run(shop: Path, tmp_path: Path) -> None:
    """A mutant whose first leg failed to run it (its reset, its tests, its time) is not killed: the next takes it."""
    mutants = chosen(shop, 'drop operand name', "'many' -> 'manyx'", "'cm' -> 'cmx'", "'-' -> '-x'")
    results = ['reset failed', 'exit 5', 'not run', 'timeout']
    only = write(tmp_path / '0.jsonl', [{**each, 'result': r} for each, r in zip(mutants, results, strict=True)])
    told = ran(shop, tmp_path, mutants, '--minutes', 0, '--only', only)
    assert [each['id'] for each in told] == [each['id'] for each in mutants]


def test_a_later_leg_takes_what_the_first_did_not_kill(shop: Path, tmp_path: Path) -> None:
    """``--only`` with the results of two shards: the survivor and the uncovered go on, the killed does not."""
    survived, killed, uncovered = chosen(shop, 'drop operand name', "'many' -> 'manyx'", "'never run' -> 'never runx'")
    first = write(tmp_path / '0.jsonl', [{**survived, 'result': 'survived'}, {**uncovered, 'result': 'uncovered'}])
    second = write(tmp_path / '1.jsonl', [{**killed, 'result': 'killed'}])
    told = ran(shop, tmp_path, [survived, killed, uncovered], '--minutes', 0, '--only', first, second)
    assert {each['id'] for each in told} == {survived['id'], uncovered['id']}


def test_a_later_leg_takes_what_a_lost_shard_held(shop: Path, tmp_path: Path) -> None:
    """The results of one shard of two: the other's mutants would be left out of every later leg without a word."""
    here, lost = chosen(shop, 'drop operand name', "'many' -> 'manyx'")
    only = write(tmp_path / '0.jsonl', [{**here, 'result': 'killed'}])
    assert [each['id'] for each in ran(shop, tmp_path, [here, lost], '--minutes', 0, '--only', only)] == [lost['id']]


def test_a_leg_with_nothing_to_run_passes(shop: Path, tmp_path: Path) -> None:
    """Every mutant of its modules is killed already, or no test of its server covers one: the leg is green, whatever
    the tests are that it would not run."""
    root = shutil.copytree(shop, tmp_path / 'root')
    (root / 'tests/test_history.py').write_text("open('.git/config')\n")
    killed, uncovered = chosen(shop, "'many' -> 'manyx'", "'never run' -> 'never runx'")
    only = write(tmp_path / '0.jsonl', [{**killed, 'result': 'killed'}, {**uncovered, 'result': 'uncovered'}])
    told = ran(root, tmp_path, [killed, uncovered], '--only', only)
    assert [(each['id'], each['result']) for each in told] == [(uncovered['id'], 'uncovered')]


def test_a_run_repeated_into_the_same_results_passes_once_every_mutant_is_judged(shop: Path, tmp_path: Path) -> None:
    """The results are appended to, so an earlier failed reset stays in the file beside the later kill."""
    mutants, results = write(tmp_path / 'mutants.jsonl', chosen(shop, "'many' -> 'manyx'")), tmp_path / 'results.jsonl'
    command = ('run', mutants, shop / '.coverage', results, '--work', tmp_path / 'work', '--reset')
    with pytest.raises(SystemExit):
        tool(shop, *command, 'false')
    assert "'killed': 1" in tool(shop, *command, 'true')


def test_a_test_file_that_is_not_there_stops_the_run(shop: Path, tmp_path: Path) -> None:
    """A coverage file that names a file since removed: pytest refuses the path for every mutant, with the exit code it
    has for a ``conftest.py`` that no longer imports, which is a kill."""
    root = shutil.copytree(shop, tmp_path / 'root')
    (root / 'tests/test_shop.py').unlink()
    with pytest.raises(SystemExit, match='collects no tests without a mutant'):
        ran(root, tmp_path, chosen(shop, "'many' -> 'manyx'"))


def test_a_test_file_the_run_does_not_need_stops_nothing(shop: Path, tmp_path: Path) -> None:
    """A test of the repository itself, which reads its git history: the copy has none, and no mutant runs it."""
    root = shutil.copytree(shop, tmp_path / 'root')
    (root / 'tests/test_history.py').write_text("open('.git/config')\n")
    assert [each['result'] for each in ran(root, tmp_path, chosen(shop, "'many' -> 'manyx'"))] == ['killed']


def test_a_run_that_judged_nothing_fails(shop: Path, tmp_path: Path) -> None:
    """A leg whose every reset fails would otherwise be green, and read as one that killed no mutant."""
    mutants, results = write(tmp_path / 'mutants.jsonl', chosen(shop, "'many' -> 'manyx'")), tmp_path / 'results.jsonl'
    with pytest.raises(SystemExit, match='1 mutants were not judged'):
        tool(shop, 'run', mutants, shop / '.coverage', results, '--work', tmp_path / 'work', '--reset', 'false; true')


def test_the_report_fails_where_a_mutant_of_the_plan_has_no_result(tmp_path: Path) -> None:
    """A share that was lost, or an artifact that was not downloaded: its mutants would be missing from the counts."""
    mutant = {'module': 'a.py', 'row': 3, 'kind': 'string', 'what': 'x'}
    plan = write(tmp_path / 'mutants.jsonl', [{'id': 1, **mutant}, {'id': 2, **mutant}])
    one = write(tmp_path / '1.jsonl', [{'id': 1, **mutant, 'result': 'killed'}])
    two = write(tmp_path / '2.jsonl', [{'id': 2, **mutant, 'result': 'survived'}])
    assert tool(tmp_path, 'report', one, two, '--plan', plan).startswith('2 mutants')
    with pytest.raises(SystemExit, match=r'^1 mutants have no result \(2 is the first\)'):
        tool(tmp_path, 'report', one, '--plan', plan)


def test_a_copy_whose_tests_do_not_import_without_a_mutant_stops_the_run(shop: Path, tmp_path: Path) -> None:
    """Something the copy lacks, such as a file it leaves out: every mutant would be told as killed."""
    root = shutil.copytree(shop, tmp_path / 'root')
    (root / 'tests/conftest.py').write_text("open('.git/config')\n")
    with pytest.raises(SystemExit, match='collects no tests without a mutant'):
        ran(root, tmp_path, chosen(shop, "'many' -> 'manyx'"))


@pytest.mark.parametrize('order', [1, -1], ids=['offline first', 'server first'])
@pytest.mark.parametrize(
    ('offline', 'server', 'told'),
    [
        ('survived', 'killed', None),
        ('uncovered', 'survived', 'survived'),
        ('survived', 'reset failed', 'survived'),
        ('uncovered', 'exit 5', 'exit 5'),
        ('survived', 'timeout', 'timeout'),
        ('timeout', 'survived', 'timeout'),
        ('timeout', 'killed', None),
    ],
)
def test_the_report_takes_the_best_result_of_all_legs(
    tmp_path: Path, order: int, offline: str, server: str, told: str | None
) -> None:
    """A mutant is counted once, as killed when any leg killed it, and a leg that failed hides no survivor; the order
    of the files does not matter."""
    mutant = {'id': 7, 'module': 'a.py', 'row': 3, 'kind': 'string', 'what': 'x'}
    paths = [write(tmp_path / f'{n}.jsonl', [{**mutant, 'result': r}]) for n, r in enumerate((offline, server))]
    out = tool(tmp_path, 'report', *paths[::order])
    assert out.startswith('1 mutants ')
    assert out.splitlines()[2:] == ([f'{told} 7 a.py:3 string: x'] if told else [''])
