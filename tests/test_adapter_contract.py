"""The contract tests an adapter's author runs (PRD-X11), over the `sqlite3` adapters of `tests/adapter_sqlite.py`, which
pass, and over adapters with one mistake each, of which every one must fail a test. The rows in a list they compare with
are held to the reference evaluator in `tests/test_reference_adapters.py`.
"""

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
import sqlite3
from typing import Any
from typing import cast
from typing import override

import pytest

from datatables_backend._adapters import And
from datatables_backend._adapters import FilterNode
from datatables_backend._adapters import InList
from datatables_backend._adapters import Missing
from datatables_backend._adapters import Not
from datatables_backend._adapters import Or
from datatables_backend._adapters import Range
from datatables_backend._adapters import SourceField
from datatables_backend._adapters import TextMatch
from datatables_backend._adapters import ValueCounts
from datatables_backend._adapters.testing import AdapterContractTests

from .adapter_sqlite import AsyncSqliteAdapter
from .adapter_sqlite import Clause
from .adapter_sqlite import SqliteAdapter
from .adapter_sqlite import quoted

STORED = {'id': 'INTEGER PRIMARY KEY', 'title': 'TEXT', 'amount': 'NUMERIC', 'day': 'TEXT', 'open': 'INTEGER', 'order': 'TEXT',
          'tenant': 'TEXT', 'owner': 'INTEGER'}  # fmt: skip


def cell(value: object) -> object:
    if isinstance(value, Decimal):
        return float(value)
    return value.isoformat() if isinstance(value, date) else value


def loaded(rows: Sequence[Mapping[str, object]]) -> sqlite3.Connection:
    connection = sqlite3.connect(':memory:')
    names = ', '.join(f'"{name}" {kind}' for name, kind in STORED.items())
    connection.execute(f'CREATE TABLE things ({names})')
    marks = ', '.join('?' * len(STORED))
    connection.executemany(
        f'INSERT INTO things VALUES ({marks})',  # noqa: S608  # question marks alone
        [[cell(row[name]) for name in STORED] for row in rows],
    )
    return connection


class TestSqlite(AdapterContractTests):
    @override
    def adapter(self) -> Any:
        return SqliteAdapter('memory', 'things', integers=('id', 'owner'))

    @override
    def load(self, rows: Sequence[Mapping[str, object]]) -> object:
        return loaded(rows)


class WithoutLists:
    """The adapter without the part an author may leave out."""

    supports: frozenset[str] = frozenset()

    def __init__(self, whole: SqliteAdapter) -> None:
        self.source = whole.source
        self.compile, self.page, self.count, self.check = whole.compile, whole.page, whole.count, whole.check


class TestSqliteWithoutLists(TestSqlite):
    @override
    def adapter(self) -> Any:
        return WithoutLists(super().adapter())


class TestAsyncSqlite(TestSqlite):
    @override
    def adapter(self) -> Any:
        return AsyncSqliteAdapter(super().adapter())


# -- each mistake an author is likely to make is found ---


class Mistaken(SqliteAdapter):
    """The adapter that is right, for the mistakes below to change."""


class CountForgetsTheFilter(Mistaken):
    @override
    def count(self, handle: Any, clause: Any, *, limit: int | None) -> int:
        return super().count(handle, None, limit=limit)


class ListsForgetTheFilter(Mistaken):
    @override
    def values(self, handle: Any, clause: Any, *, field: SourceField, limit: int) -> ValueCounts:
        return super().values(handle, None, field=field, limit=limit)


class NoParentheses(Mistaken):
    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, And | Or):
            parts = [self.compile(each) for each in node.nodes]
            word = ' AND ' if isinstance(node, And) else ' OR '
            return word.join(sql for sql, _ in parts), tuple(value for _, values in parts for value in values)
        return super().compile(node)


class ScopeInAnyCase(Mistaken):
    """A database whose `=` ignores case, as MySQL's does by default."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        texts = isinstance(node, InList) and node.field.type == 'string'
        return super().compile(replace(cast('InList', node), fold=True) if texts else node)


class ScopeWithoutBlanks(Mistaken):
    """A database whose `=` ignores blanks at the end."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        sql, values = super().compile(node)
        if isinstance(node, InList) and node.field.type == 'string':
            name = quoted(node.field.source)
            sql = sql.replace(name, f'rtrim({name})', 1)
        return sql, tuple(value.rstrip() if isinstance(value, str) else value for value in values)


class ExactText(Mistaken):
    @override
    def compile(self, node: FilterNode) -> Clause:
        return super().compile(replace(node, fold=False) if isinstance(node, InList) else node)


class WholeTextInItsCase(Mistaken):
    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, TextMatch) and node.where == 'whole':
            return f'({quoted(node.field.source)} = ?)', (node.value,)
        return super().compile(node)


class FirstValueAlone(Mistaken):
    @override
    def compile(self, node: FilterNode) -> Clause:
        return super().compile(replace(node, values=node.values[:1]) if isinstance(node, InList) else node)


class PlainNot(Mistaken):
    """`NOT (...)`, which leaves out the rows without a value."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, Not):
            sql, values = self.compile(node.node)
            return f'NOT ({sql})', values
        return super().compile(node)


class EmptyTextIsAValue(Mistaken):
    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, Missing):
            return f'({quoted(node.field.source)} IS NULL)', ()
        return super().compile(node)


class EndsIncluded(Mistaken):
    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, Range) and node.upper is not None:
            return super().compile(replace(node, upper=replace(node.upper, included=True)))
        return super().compile(node)


class Wildcards(Mistaken):
    @override
    def compile(self, node: FilterNode) -> Clause:
        sql, values = super().compile(node)
        if isinstance(node, TextMatch):
            values = tuple(str(value).replace('\\', '') for value in values)
        return sql, values


class WrittenIn(Mistaken):
    """A scope's value written into the query's text, with the one quote its author thought of."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, InList) and node.field.type == 'string' and not node.fold:
            listed = ', '.join(f"'{value}'" for value in node.values)
            return f'({quoted(node.field.source)} IN ({listed}))', ()
        return super().compile(node)


class UnknownLeftOut(Mistaken):
    @override
    def compile(self, node: FilterNode) -> Clause:
        try:
            return super().compile(node)
        except TypeError:
            return '1', ()


class NoKeyInTheOrder(Mistaken):
    @override
    def page(self, handle: Any, clause: Any, *, order: Any, **rest: Any) -> Any:
        return super().page(handle, clause, order=order[:-1] or order, **rest)


class MissingLast(Mistaken):
    @override
    def page(self, handle: Any, clause: Any, *, order: Any, **rest: Any) -> Any:
        rows = super().page(handle, clause, order=order, **rest)
        first = order[0].field.source
        return sorted(rows, key=lambda row: row.get(first) is None)


class PageFromTheStart(Mistaken):
    @override
    def page(self, handle: Any, clause: Any, *, start: int, **rest: Any) -> Any:
        return super().page(handle, clause, start=0, **rest)


class CellsAsStored(Mistaken):
    @override
    def page(self, handle: Any, clause: Any, *, fields: Any, **rest: Any) -> Any:
        return super().page(handle, clause, fields=[replace(field, type='string') for field in fields], **rest)


class DriversOwnError(Mistaken):
    """A number past 64 bits reaches the driver, which raises `OverflowError`."""

    @override
    def _number(self, field: SourceField, value: Any) -> Any:
        return value if isinstance(value, int) else float(value)


class TruncatedSaidByNobody(Mistaken):
    @override
    def values(self, handle: Any, clause: Any, *, field: SourceField, limit: int) -> ValueCounts:
        return replace(super().values(handle, clause, field=field, limit=limit), truncated=False)


class CountWithoutALimit(Mistaken):
    @override
    def count(self, handle: Any, clause: Any, *, limit: int | None) -> int:
        return super().count(handle, clause, limit=None)


class CheckOfNothing(Mistaken):
    @override
    def check(self, handle: Any, fields: Any) -> None:
        pass


#: Each adapter and the first test that must find it: who sees what wherever a user's rows are at stake
FOUND_BY = {
    CountForgetsTheFilter: 'test_a_user_sees_the_rows_of_the_scope_and_no_other',
    ListsForgetTheFilter: 'test_an_option_list_holds_the_values_of_the_scope_and_no_other',
    NoParentheses: 'test_a_user_sees_the_rows_of_the_scope_and_no_other',
    ScopeInAnyCase: 'test_a_user_sees_the_rows_of_the_scope_and_no_other',
    ScopeWithoutBlanks: 'test_a_user_sees_the_rows_of_the_scope_and_no_other',
    FirstValueAlone: 'test_a_user_sees_the_rows_of_the_scope_and_no_other',
    WrittenIn: 'test_a_user_sees_the_rows_of_the_scope_and_no_other',
    PlainNot: 'test_a_user_sees_the_rows_of_the_scope_and_no_other',
    ExactText: 'test_a_directed_request',
    WholeTextInItsCase: 'test_a_directed_request',
    EmptyTextIsAValue: 'test_a_directed_request',
    EndsIncluded: 'test_a_directed_request',
    Wildcards: 'test_a_text_is_never_a_part_of_the_query',
    UnknownLeftOut: 'test_a_kind_of_filter_it_does_not_know_raises',
    NoKeyInTheOrder: 'test_a_directed_request',
    MissingLast: 'test_a_directed_request',
    PageFromTheStart: 'test_a_directed_request',
    CellsAsStored: 'test_a_row_holds_values_of_the_declared_types',
    DriversOwnError: 'test_a_number_past_the_databases_own_is_answered_rightly_or_refused',
    TruncatedSaidByNobody: 'test_a_list_of_too_many_values_is_told',
    CountWithoutALimit: 'test_a_count_ends_at_its_limit',
    CheckOfNothing: 'test_check_finds_a_field_the_table_does_not_have',
}


class Failures:
    """The tests that failed, as class and function, as a plugin of the inner run."""

    def __init__(self) -> None:
        self.found: set[tuple[str, str]] = set()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.failed:
            kind, _, test = report.location[2].partition('.')
            self.found.add((kind, test.partition('[')[0]))


@pytest.fixture(scope='module')
def failures(tmp_path_factory: pytest.TempPathFactory) -> set[tuple[str, str]]:
    """What fails when each mistake is given the test that is about it, in one run of pytest inside this one."""
    path = tmp_path_factory.mktemp('mistakes') / 'test_mistakes_of_adapters.py'
    classes = [
        f'class Test{kind.__name__}(made.TestSqlite):\n'
        f"    def adapter(self): return made.{kind.__name__}('memory', 'things', integers=('id', 'owner'))\n"
        for kind in FOUND_BY
    ]
    path.write_text('from tests import test_adapter_contract as made\n' + ''.join(classes))
    asked = [f'{path}::Test{kind.__name__}::{test}' for kind, test in FOUND_BY.items()]
    failed = Failures()
    pytest.main(['-q', '-p', 'no:cacheprovider', '--tb=no', *asked], plugins=[failed])
    return failed.found


@pytest.mark.parametrize(('mistaken', 'test'), FOUND_BY.items(), ids=lambda each: getattr(each, '__name__', ''))
def test_an_adapter_with_a_mistake_fails(failures: set[tuple[str, str]], mistaken: type[SqliteAdapter], test: str):
    """PRD-X11: each mistake is found, without a generated request, by the test that is about it. Catches contract tests
    that pass whatever they are given."""
    assert (f'Test{mistaken.__name__}', test) in failures
