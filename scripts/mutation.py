"""Mutation testing of the library (#714): change one thing at a time and see whether a test fails.

``plan MUTANTS`` writes every mutant of ``src`` as a JSON line: cosmic-ray's, and three kinds of its own (a dropped
keyword argument, a dropped condition, a changed string). ``run MUTANTS COVERAGE RESULTS`` runs a share of them, each on
the tests that cover its statement, and appends a JSON line for each in their order, so a stopped run keeps what it has.
``report RESULTS...`` counts them and lists what no test killed; with ``--plan MUTANTS`` it fails where one has no
result.

``COVERAGE`` is a coverage file of the same commit with ``--cov-context=test`` and ``COVERAGE_CORE=ctrace``: the default
core on Python 3.14 keeps one test a line. That run is the control too: every test of it must have passed.

Left out: annotations, ``TYPE_CHECKING`` blocks, ``*`` and ``|`` that are no operators, docstrings, every string in a
``raise`` or inside an f-string, and strings of five words or more. Cosmic-ray has no mutant of ``in`` or ``not in``.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import copy
from functools import cache
from itertools import chain
import json
import os
from pathlib import Path
from queue import Queue
import re
import resource
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

from coverage import CoverageData

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = 'src/datatables_backend/'
MEMORY = 3 * 2**30  # bytes the tests of one mutant may take
WORDS = 4  # a string of more spaces than this is prose
#: The tests that read a module's data and run none of its rows
READERS = {
    '__init__.py': {'tests/test_public_names.py'},
    '_backends.py': {'scripts/test_backends_table.py', 'tests/test_public_names.py'},
    'fastapi.py': {'tests/test_public_names.py'},
}
type Mutant = dict[str, Any]
type Span = tuple[tuple[int, int], tuple[int, int]]
type Change = Callable[[Any], object]


def modules() -> list[str]:
    return sorted(str(p.relative_to(ROOT / PACKAGE)) for p in (ROOT / PACKAGE).rglob('*.py'))


# -- the mutants ---


def span(node: Any) -> Span:
    return (node.lineno, node.col_offset), (node.end_lineno, node.end_col_offset)


def types_of(node: ast.AST) -> list[ast.AST]:
    found = [getattr(node, 'annotation', None), getattr(node, 'returns', None)]
    if isinstance(node, ast.TypeAlias):
        found.append(node.value)
    return [each for each in found if each is not None]


def typing_only(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and 'TYPE_CHECKING' in ast.dump(node.test)


def skipped_spans(tree: ast.AST) -> list[Span]:
    nodes = list(ast.walk(tree))
    spans = [span(sub) for node in nodes for sub in types_of(node)]
    return spans + [span(node) for node in nodes if typing_only(node)]


def operator_spans(tree: ast.AST) -> list[Span]:
    pairs = [(node.left, node.right) for node in ast.walk(tree) if isinstance(node, ast.BinOp)]
    return [(span(left)[1], span(right)[0]) for left, right in pairs]


def inside(at: tuple[int, int], spans: Iterable[Span]) -> bool:
    return any(start <= at <= end for start, end in spans)


def called(node: ast.Call) -> str:
    return getattr(node.func, 'attr', getattr(node.func, 'id', ''))


def prose(node: ast.AST) -> list[ast.AST]:
    """What holds text for a reader, or names a type, below ``node``."""
    if isinstance(node, ast.Raise | ast.JoinedStr):
        return [node]
    return [*docstring(node), *named_type(node), *types_of(node)]


def docstring(node: ast.AST) -> list[ast.AST]:
    return [node.value] if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) else []


def named_type(node: ast.AST) -> list[ast.AST]:
    return [node.args[0]] if isinstance(node, ast.Call) and called(node) in ('cast', 'TypeVar') else []


def keyword_changes(node: ast.AST) -> Iterator[tuple[ast.AST, str, str, Change]]:
    for k, keyword in enumerate(node.keywords if isinstance(node, ast.Call) else []):
        if keyword.arg:
            what = f'drop {keyword.arg}={ast.unparse(keyword.value)}'
            yield keyword.value, 'keyword', what, lambda n, k=k: n.keywords.pop(k)


def conditions(node: ast.AST) -> list[ast.expr]:
    """The conditions a call joins, each of which can be dropped: the last of ``and_`` or ``or_`` cannot."""
    if not isinstance(node, ast.Call) or called(node) not in ('where', 'and_', 'or_'):
        return []
    return node.args if len(node.args) > 1 or called(node) == 'where' else []


def argument_changes(node: ast.AST) -> Iterator[tuple[ast.AST, str, str, Change]]:
    for k, arg in enumerate(conditions(node)):
        yield arg, 'condition', f'drop condition {ast.unparse(arg)}', lambda n, k=k: n.args.pop(k)


def operand_changes(node: ast.AST) -> Iterator[tuple[ast.AST, str, str, Change]]:
    for k, value in enumerate(node.values if isinstance(node, ast.BoolOp) else []):
        yield value, 'condition', f'drop operand {ast.unparse(value)}', lambda n, k=k: n.values.pop(k)


def string_changes(node: ast.AST, reader: set[int]) -> Iterator[tuple[ast.AST, str, str, Change]]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in reader:
        text = node.value
        if text.count(' ') < WORDS:
            yield node, 'string', f'{text!r} -> {text + "x"!r}', lambda n: setattr(n, 'value', n.value + 'x')


def own_changes(tree: ast.AST) -> list[tuple[int, int, str, str, Change]]:
    """(index of the node in the walk, row, kind, what, change); the change is made to a copy's node of that index."""
    nodes, skipped = list(ast.walk(tree)), skipped_spans(tree)
    reader = below(chain.from_iterable(map(prose, nodes)))
    found: list[tuple[int, int, str, str, Change]] = []
    for index, node in enumerate(nodes):
        for at, kind, what, change in changes_of(node, reader):
            if not inside(span(at)[0], skipped):
                found.append((index, span(at)[0][0], kind, what, change))
    return found


def below(nodes: Iterable[ast.AST]) -> set[int]:
    return {id(sub) for node in nodes for sub in ast.walk(node)}


def changes_of(node: ast.AST, reader: set[int]) -> Iterator[tuple[ast.AST, str, str, Change]]:
    yield from keyword_changes(node)
    yield from argument_changes(node)
    yield from operand_changes(node)
    yield from string_changes(node, reader)


def own_mutants(module: str, text: str) -> Iterator[Mutant]:
    for number, (_, row, kind, what, _) in enumerate(own_changes(ast.parse(text))):
        yield {'module': module, 'row': row, 'kind': kind, 'what': what, 'number': number}


def cosmic_mutants(module: str, text: str) -> Iterator[Mutant]:
    from cosmic_ray.ast import get_ast  # noqa: PLC0415  # pyright: ignore[reportMissingImports, reportMissingTypeStubs]
    from cosmic_ray.plugins import operator_names  # noqa: PLC0415  # pyright: ignore[reportMissingImports, reportMissingTypeStubs]

    tree, nodes = ast.parse(text), list(walk(get_ast(text)))
    skipped, operators = skipped_spans(tree), operator_spans(tree)
    for name in operator_names():
        for number, start in enumerate(places(name, nodes)):
            if mutable(name, start, skipped, operators):
                yield {'module': module, 'row': start[0], 'kind': name, 'what': '', 'number': number}


def mutable(name: str, start: tuple[int, int], skipped: list[Span], operators: list[Span]) -> bool:
    return not inside(start, skipped) and ('BinaryOperator' not in name or inside(start, operators))


def places(name: str, nodes: list[Any]) -> list[tuple[int, int]]:
    from cosmic_ray.plugins import get_operator  # noqa: PLC0415  # pyright: ignore[reportMissingImports, reportMissingTypeStubs]

    if 'Variable' in name:  # these operators need a variable named in their settings
        return []
    operator = get_operator(name)()
    return [start for node in nodes for start, _ in operator.mutation_positions(node)]


def walk(node: Any) -> Iterator[Any]:
    """In the order cosmic-ray's visitor numbers the places: a node, then its children."""
    yield node
    for child in getattr(node, 'children', ()):
        yield from walk(child)


def mutated(mutant: Mutant) -> str | None:
    """The module's text with the mutant's change; None where it is no Python any more, or changes nothing."""
    text = (ROOT / PACKAGE / mutant['module']).read_text()
    code = changed_by_own(text, mutant['number']) if '/' not in mutant['kind'] else changed_by_cosmic(text, mutant)
    try:
        same = code is None or ast.dump(ast.parse(code)) == ast.dump(ast.parse(text))
    except SyntaxError:
        return None
    return None if same else code


def changed_by_own(text: str, number: int) -> str:
    tree = ast.parse(text)
    index, _, _, _, change = own_changes(tree)[number]
    fresh = copy.deepcopy(tree)
    change(list(ast.walk(fresh))[index])
    return ast.unparse(fresh)


def changed_by_cosmic(text: str, mutant: Mutant) -> str | None:
    from cosmic_ray.mutating import mutate_code  # noqa: PLC0415  # pyright: ignore[reportMissingImports, reportMissingTypeStubs]
    from cosmic_ray.plugins import get_operator  # noqa: PLC0415  # pyright: ignore[reportMissingImports, reportMissingTypeStubs]

    code = mutate_code(text, get_operator(mutant['kind'])(), mutant['number'])
    if code is not None:
        pairs = zip(text.splitlines(), code.splitlines(), strict=False)
        mutant['what'] = next((new.strip() for old, new in pairs if old != new), 'a line removed')
    return code


def plan(args: argparse.Namespace) -> None:
    found: list[Mutant] = []
    for module in modules():
        text = (ROOT / PACKAGE / module).read_text()
        found += [*cosmic_mutants(module, text), *own_mutants(module, text)]
    lines = [json.dumps({'id': number, **mutant}) for number, mutant in enumerate(found)]
    Path(args.mutants).write_text('\n'.join(lines) + '\n')
    print(len(found), 'mutants', dict(Counter(m['kind'] if '/' not in m['kind'] else 'cosmic-ray' for m in found)))


# -- the tests of a mutant ---


@cache
def statements(module: str) -> list[tuple[int, int, int]]:
    """(first row, last row of its own, last row) of each statement: a block's own rows end before its body."""
    out = []
    for node in ast.walk(ast.parse((ROOT / PACKAGE / module).read_text())):
        if isinstance(node, ast.stmt | ast.excepthandler):
            body = getattr(node, 'body', None)
            end = span(node)[1][0]
            out.append((node.lineno, max(node.lineno, body[0].lineno - 1) if body else end, end))
    return out


def rows_of(module: str, row: int) -> range:
    held = [each for each in statements(module) if each[0] <= row <= each[2]]
    # On a decorator's row nothing starts yet: its statement is the next
    first, last, _ = min(held, key=lambda each: each[2] - each[0]) if held else next_after(module, row)
    return range(first, last + 1)


def next_after(module: str, row: int) -> tuple[int, int, int]:
    return min(each for each in statements(module) if each[0] > row)


class Covering:
    """Which tests ran which row, by a coverage file with a context for each test."""

    def __init__(self, path: str) -> None:
        self.data = CoverageData(path)
        self.data.read()
        self.files = {file.split(PACKAGE)[1]: file for file in self.data.measured_files() if PACKAGE in file}

    @cache  # noqa: B019  # one object for the whole run
    def contexts(self, module: str) -> tuple[set[int], dict[int, list[str]]]:
        file = self.files.get(module, '')
        return set(self.data.lines(file) or ()), self.data.contexts_by_lineno(file)

    def tests(self, module: str, row: int) -> list[str]:
        """The tests that run the statement at ``row``, none where nothing runs it. One that runs at the import, such as
        a constant or a default, is read by tests that never run its row: then whole files, each that has a test which
        runs any of the module, and ``READERS``."""
        rows = rows_of(module, row)
        ran, contexts = self.contexts(module)
        if ran.isdisjoint(rows):
            return []
        ran_by = [contexts.get(each, []) for each in rows]
        return files_of(module, named(contexts.values())) if at_import(ran_by) else named(ran_by)


def at_import(contexts: Iterable[list[str]]) -> bool:
    return '' in chain.from_iterable(contexts)


def files_of(module: str, tests: list[str]) -> list[str]:
    return sorted({test.split('::')[0] for test in tests} | READERS.get(module, set()))


def named(contexts: Iterable[list[str]]) -> list[str]:
    return sorted({context.rsplit('|', 1)[0] for each in contexts for context in each if context})


def pytest_configure() -> None:
    """A mutant that never stops collecting ends in a ``MemoryError`` of its own, not in the loss of the machine with
    every result."""
    if 'MUTATION_TESTS' in os.environ and sys.platform == 'linux':
        resource.setrlimit(resource.RLIMIT_DATA, (MEMORY, MEMORY))


def pytest_collection_modifyitems(items: list[Any]) -> None:
    """This file is a pytest plugin in the runs of ``run``: only the tests and the whole files ``$MUTATION_TESTS``
    lists, those of ``$MUTATION_SLOW`` last."""
    if listed := os.environ.get('MUTATION_TESTS'):
        wanted = set(Path(listed).read_text().splitlines())
        slow = seconds(os.environ.get('MUTATION_SLOW', ''))
        items[:] = [item for item in items if wanted & {item.nodeid, item.nodeid.split('::')[0]}]
        items.sort(key=lambda item: slow.get(item.nodeid, 0.0))


def seconds(printed: str) -> dict[str, float]:
    """The seconds of each test that pytest printed with ``--durations``: with ``-x`` a quick test that kills a mutant
    spares it the slow ones."""
    rows = re.findall(r'^([\d.]+)s \w+ +(.+)$', Path(printed).read_text(), re.MULTILINE) if printed else []
    return {test: float(took) for took, test in rows}


# -- the run ---

PYTEST = [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider']


def paths_of(tests: Iterable[str]) -> list[str]:
    """The files of ``tests``, the property tests last: they are the slowest, and the others kill most mutants."""
    return sorted({test.split('::')[0] for test in tests}, key=lambda name: ('reference' in name, name))


class Runner:
    """Runs one mutant at a time in a copy of the checkout of its own."""

    def __init__(self, args: argparse.Namespace, number: int, files: list[str]) -> None:
        self.home = Path(args.work) / f'w{number}'
        self.limit = args.limit
        self.reset = args.reset
        self.slow = str(Path(args.slow).resolve()) if args.slow else ''
        shutil.rmtree(self.home, ignore_errors=True)
        ignored = shutil.ignore_patterns('.venv', '.git', '__pycache__', '.*_cache', 'local')
        shutil.copytree(ROOT, self.home, ignore=ignored)
        control = subprocess.run(
            [*PYTEST, '--collect-only', *files],
            cwd=self.home,
            env=self.env(),
            capture_output=True,
            check=False,
            text=True,
        )
        if control.returncode:  # each mutant would be told as killed
            raise SystemExit(f'the copy of the checkout collects no tests without a mutant:\n{control.stdout[-2000:]}')

    def env(self) -> dict[str, str]:
        paths = f'{self.home / "src"}{os.pathsep}{self.home / "scripts"}'
        return {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': paths, 'MUTATION_SLOW': self.slow}

    def result(self, mutant: Mutant, tests: list[str]) -> Mutant:
        started = time.monotonic()
        code = mutated(mutant)
        told = self.tried(mutant, code, tests) if code is not None else {'result': 'no change'}
        return {**mutant, 'tests': len(tests), 'seconds': round(time.monotonic() - started, 1), **told}

    def tried(self, mutant: Mutant, code: str, tests: list[str]) -> Mutant:
        path = self.home / PACKAGE / mutant['module']
        original = path.read_text()
        path.write_text(code)
        try:
            return self.pytest(tests)
        finally:
            path.write_text(original)

    def emptied(self) -> bool:
        """Whether ``--reset`` succeeded, in two minutes at most: a server that hangs is as good as a dead one."""
        try:
            subprocess.run(
                ['bash', '-e', '-c', self.reset], cwd=self.home, capture_output=True, check=True, timeout=120
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False
        return True

    def pytest(self, tests: list[str]) -> Mutant:
        if not self.emptied():
            return {'result': 'reset failed'}  # told as not run, and the others go on
        listed = self.home / 'mutation-tests.txt'
        listed.write_text('\n'.join(tests))
        process = subprocess.Popen(
            [*PYTEST, '-x', '-rfE', '-p', 'mutation', *paths_of(tests)],
            cwd=self.home,
            env={**self.env(), 'MUTATION_TESTS': str(listed)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            out, _ = process.communicate(timeout=self.limit)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            return {'result': 'timeout'}
        return verdict(process.returncode, out)


def verdict(code: int, out: str) -> Mutant:
    """0: every test passed; 5: no test ran, which is a fault of the run. Any other is a failed test, a module that no
    longer imports or a process that died: a file that is not there has stopped the run before (``Runner``)."""
    why = re.findall(r'^(?:FAILED|ERROR) .*$', out, re.MULTILINE)[:1] or out.strip().splitlines()[-1:]
    result = {0: 'survived', 5: 'exit 5'}.get(code, 'killed')
    return {'result': result, 'why': why[0][:300] if why else ''}


def wanted(args: argparse.Namespace) -> list[Mutant]:
    """Every mutant of ``--modules`` but those the results in ``--only`` have done with: one without a result there, as
    its share was lost, is wanted too."""
    mutants = [each for each in read([args.mutants]) if re.search(args.modules, each['module'])]
    done = done_with(args.only)
    return [each for each in mutants if each['id'] not in done]


def done_with(results: Iterable[str]) -> set[int]:
    return {each['id'] for each in read(results) if each['result'] in DONE}


def run(args: argparse.Namespace) -> None:
    covering = Covering(args.coverage)
    # The share is taken of the mutants, not of the covered ones: each share measures a coverage of its own
    share = wanted(args)[args.shard :: args.shards]
    chosen = [(mutant, covering.tests(mutant['module'], mutant['row'])) for mutant in share]
    with Path(args.results[0]).open('a') as log:
        for result in chain(untested(chosen), run_all(args, [each for each in chosen if each[1]])):
            log.write(json.dumps({**result, 'leg': args.leg}) + '\n')
            log.flush()  # a stopped run keeps what it has
    report(args)
    check_judged(best(read(args.results)).values())


def check_judged(results: Iterable[Mutant]) -> None:
    if faults := [each for each in results if each['result'] not in JUDGED]:
        raise SystemExit(f'{len(faults)} mutants were not judged')


def untested(chosen: list[tuple[Mutant, list[str]]]) -> list[Mutant]:
    """The mutants on rows no test runs."""
    return [{**each, 'result': 'uncovered'} for each, tests in chosen if not tests]


def run_all(args: argparse.Namespace, covered: list[tuple[Mutant, list[str]]]) -> Iterator[Mutant]:
    """The results in the mutants' order; those not started after ``--minutes`` are ``not run``."""
    if not covered:
        return
    ends = time.monotonic() + args.minutes * 60
    runners: Queue[Runner] = Queue()
    for number in range(args.workers):
        runners.put(Runner(args, number, paths_of(test for _, tests in covered for test in tests)))

    def one(each: tuple[Mutant, list[str]]) -> Mutant:
        runner = runners.get()
        try:
            return runner.result(*each) if time.monotonic() < ends else {**each[0], 'result': 'not run'}
        finally:
            runners.put(runner)

    with ThreadPoolExecutor(args.workers) as pool:
        yield from pool.map(one, covered)


# -- the report ---


def read(paths: Iterable[str]) -> list[Mutant]:
    return [json.loads(line) for path in paths for line in Path(path).read_text().splitlines()]


#: The first of these a mutant has on any leg is its result
ORDER = ['killed', 'no change', 'timeout', 'survived', 'not run', 'uncovered']


#: No later leg needs to run a mutant with one of these. A timeout is none: slow tests run out of time too, so it is
#: told and listed until a person has judged it.
DONE = {'killed', 'no change'}
#: A run on which every mutant has one of these did what it was asked
JUDGED = {*DONE, 'survived', 'uncovered'}


def rank(result: Mutant) -> int:
    return ORDER.index(result['result']) if result['result'] in ORDER else ORDER.index('not run')


def best(results: Iterable[Mutant]) -> dict[int, Mutant]:
    return {each['id']: each for each in sorted(results, key=rank, reverse=True)}


def report(args: argparse.Namespace) -> None:
    results = sorted(best(read(args.results)).values(), key=lambda each: (each['module'], each['row']))
    print(len(results), 'mutants', dict(Counter(each['result'] for each in results)))
    print_modules(results)
    print('\n'.join(line(each) for each in left_over(results)))
    check_complete(args.plan, results)


def check_complete(plan: str, results: list[Mutant]) -> None:
    lost = {each['id'] for each in read([plan] if plan else [])} - {each['id'] for each in results}
    if lost:
        raise SystemExit(f'{len(lost)} mutants have no result ({min(lost)} is the first): a run was lost')


def print_modules(results: list[Mutant]) -> None:
    for (module, result), count in sorted(Counter((each['module'], each['result']) for each in results).items()):
        print(f'  {module} {result}: {count}')


def left_over(results: list[Mutant]) -> list[Mutant]:
    return [each for each in results if each['result'] not in ('killed', 'no change')]


def line(each: Mutant) -> str:
    return f'{each["result"]} {each["id"]} {each["module"]}:{each["row"]} {each["kind"]}: {each["what"]}'


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)
    planning = commands.add_parser('plan')
    planning.add_argument('mutants')
    planning.set_defaults(call=plan)
    running = commands.add_parser('run')
    running.add_argument('mutants')
    running.add_argument('coverage')
    running.add_argument('results', nargs=1)
    running.add_argument('--only', nargs='*', default=[], help='results of earlier runs: skip what they killed')
    running.add_argument('--modules', default='', help='a regular expression that finds the modules to mutate')
    running.add_argument('--shard', type=int, default=0)
    running.add_argument('--shards', type=int, default=1)
    running.add_argument('--workers', type=int, default=1)
    running.add_argument('--leg', default='offline')
    running.add_argument('--limit', type=int, default=300, help='seconds for the tests of one mutant')
    running.add_argument('--minutes', type=int, default=300, help='start no mutant after this many')
    running.add_argument('--slow', default='', help='what pytest printed with --durations: these tests run last')
    running.add_argument('--reset', default='', help='a shell command that empties the server before each mutant')
    running.add_argument('--work', default=os.environ.get('RUNNER_TEMP', '/tmp') + '/mutation')  # noqa: S108
    running.set_defaults(call=run, plan='')
    reporting = commands.add_parser('report')
    reporting.add_argument('results', nargs='+')
    reporting.add_argument('--plan', default='', help='the mutants, to fail where one has no result')
    reporting.set_defaults(call=report)
    args = parser.parse_args()
    args.call(args)


if __name__ == '__main__':
    main()
