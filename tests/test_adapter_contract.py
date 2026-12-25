"""The contract tests an adapter's author runs (PRD-X11), over the `sqlite3` adapters of `tests/adapter_sqlite.py`, which
pass, and over adapters with one mistake each, of which every one must fail a test. The rows in a list they compare with
are held to the reference evaluator in `tests/test_reference_adapters.py`.
"""

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
import re
import sqlite3
from typing import Any
from typing import ClassVar
from typing import cast
from typing import override
import unicodedata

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
    #: The adapter under test, which each mistake below takes the place of. A hook the contract tests ask for later, such
    #: as one for a second table, is to build its adapter from it too, or a mistake there is never seen
    kind: ClassVar[type[SqliteAdapter]] = SqliteAdapter

    @override
    def adapter(self) -> Any:
        return self.kind('memory', 'things', integers=('id', 'owner'))

    @override
    def other_adapter(self) -> Any:
        return self.kind('memory', 'others')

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


# -- mistakes that show one user another's rows, or another's numbers, and passed every contract test ---


def exact_text(node: FilterNode) -> bool:
    """Whether a list is compared exactly over a text, as a scope on a tenant is."""
    return isinstance(node, InList) and node.field.type == 'string' and not node.fold


class Changed(Mistaken):
    """An adapter that changes the connection or the clause it is given before each query."""

    def given(self, handle: Any, clause: Any) -> tuple[Any, Any]:
        return handle, clause

    @override
    def page(self, handle: Any, clause: Any, **rest: Any) -> Any:
        return super().page(*self.given(handle, clause), **rest)

    @override
    def count(self, handle: Any, clause: Any, *, limit: int | None) -> int:
        return super().count(*self.given(handle, clause), limit=limit)

    @override
    def values(self, handle: Any, clause: Any, *, field: SourceField, limit: int) -> ValueCounts:
        return super().values(*self.given(handle, clause), field=field, limit=limit)


class LooseText(Changed):
    """A database that compares two texts by a part of what they hold: `key` says which part."""

    key: ClassVar[Callable[[str], object]]

    @override
    def compile(self, node: FilterNode) -> Clause:
        if not exact_text(node):
            return super().compile(node)
        listed = cast('InList', node)
        values = tuple(type(self).key(str(value)) for value in listed.values)
        return f'(loose({quoted(listed.field.source)}) IN ({", ".join("?" * len(values))}))', values

    @override
    def given(self, handle: Any, clause: Any) -> tuple[Any, Any]:
        key = type(self).key
        handle.create_function('loose', 1, lambda text: None if text is None else key(text))
        return handle, clause


def without_accents(text: str) -> str:
    return ''.join(each for each in unicodedata.normalize('NFKD', text) if not unicodedata.combining(each))


class AccentsIgnored(LooseText):
    """A collation in which `Müller` is `Muller`, as MySQL's default is."""

    key = staticmethod(without_accents)


class DigitsAsANumber(LooseText):
    """A text of digits compared as a number, so `7` is `007`."""

    key = staticmethod(lambda text: float(text) if re.fullmatch(r'[0-9]+', text) else text)


class LongTextCut(LooseText):
    """A key of 64 characters, which cuts a longer text."""

    key = staticmethod(lambda text: text[:64])


class LastNewlineIgnored(LooseText):
    """A pattern whose `$` matches before a last newline."""

    key = staticmethod(lambda text: text.removesuffix('\n'))


class ValueEndsAtANul(Mistaken):
    """A driver that takes a text as a C string: the scope's value ends at its NUL, the stored one does not."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        if exact_text(node):
            listed = cast('InList', node)
            node = replace(listed, values=tuple(str(value).split('\0')[0] for value in listed.values))
        return super().compile(node)


class NumbersAsFloats(Mistaken):
    """Whole numbers compared as floats, in which 2^53 and 2^53 + 1 are one."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        sql, values = super().compile(node)
        if isinstance(node, InList) and node.field.type == 'number':
            name = quoted(node.field.source)
            return sql.replace(name, f'CAST({name} AS REAL)', 1), tuple(float(cast('Any', each)) for each in values)
        return sql, values


class FalsyValuesLeftOut(Mistaken):
    """`if value:` leaves 0 and False out, and a list with nothing left is no condition."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, InList):
            values = tuple(value for value in node.values if value)
            return super().compile(replace(node, values=values)) if values else ('1', ())
        return super().compile(node)


class NameForSource(Mistaken):
    """The column's name read where the database's own name for the field is meant."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, TextMatch | InList | Range | Missing):
            node = replace(node, field=replace(node.field, source=node.field.name))
        return super().compile(node)


class LongListWithoutParentheses(Mistaken):
    """A list of over 1,000 values cut into several joined by OR, their common parentheses forgotten."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        if not isinstance(node, InList) or not 1_000 < len(node.values) <= self._most_values:
            return super().compile(node)
        cuts = range(0, len(node.values), 1_000)
        parts = [super(LongListWithoutParentheses, self).compile(replace(node, values=node.values[at : at + 1_000]))
                 for at in cuts]  # fmt: skip
        return ' OR '.join(sql for sql, _ in parts), tuple(value for _, values in parts for value in values)


class KeysOfTheListBefore(Changed):
    """A list of over 50 values goes to a temporary table, which nobody empties."""

    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, InList) and len(node.values) > 50 and not node.fold:
            return f'({quoted(node.field.source)} IN (SELECT value FROM temp.keys))', (node.values,)  # noqa: S608  # a quoted name
        return super().compile(node)

    @override
    def given(self, handle: Any, clause: Any) -> tuple[Any, Any]:
        if clause is None:
            return handle, None
        sql, values = clause
        for keys in (value for value in values if isinstance(value, tuple)):
            handle.execute('CREATE TEMP TABLE IF NOT EXISTS keys (value)')
            handle.executemany('INSERT INTO temp.keys VALUES (?)', [(key,) for key in keys])
        return handle, (sql, tuple(value for value in values if not isinstance(value, tuple)))


class LongFilterLeftOutOfLists(Mistaken):
    """An option list is read without a filter of more than 200 values."""

    @override
    def values(self, handle: Any, clause: Any, *, field: SourceField, limit: int) -> ValueCounts:
        kept = None if clause is not None and len(clause[1]) > 200 else clause
        return super().values(handle, kept, field=field, limit=limit)


class DeepFilterLeftOut(Mistaken):
    """What is nested more than 5 deep is no condition."""

    depth = 0

    @override
    def compile(self, node: FilterNode) -> Clause:
        if self.depth > 5:
            return '1', ()
        self.depth += 1
        try:
            return super().compile(node)
        finally:
            self.depth -= 1


class OneConditionPerField(Mistaken):
    """An AND kept as a mapping by field, as a MongoDB filter is: a second condition on a field replaces the first, so a
    user who filters by the scope's own field chooses whose rows they see."""

    @staticmethod
    def merges(node: FilterNode) -> bool:
        return isinstance(node, TextMatch | InList | Range)

    @override
    def compile(self, node: FilterNode) -> Clause:
        if isinstance(node, And):
            kept = {
                cast('InList', each).field.source if self.merges(each) else at: each
                for at, each in enumerate(node.nodes)
            }
            node = And(nodes=tuple(kept.values()))
        return super().compile(node)


class OneListPerField(OneConditionPerField):
    """The same for exact lists alone, so a text search of the field is right and a number's `=` is not."""

    @staticmethod
    @override
    def merges(node: FilterNode) -> bool:
        return isinstance(node, InList) and not node.fold


class OneNameForTwoValues(Mistaken):
    """Each value of a list bound by the name of its field and its place, so two lists on one field share names."""

    _bound_names = 0

    @override
    def compile(self, node: FilterNode) -> Any:
        if isinstance(node, And | Or):
            parts = cast('list[tuple[str, dict[str, object]]]', [self.compile(each) for each in node.nodes])
            word = ' AND ' if isinstance(node, And) else ' OR '
            return f'({word.join(sql for sql, _ in parts)})', {k: v for _, named in parts for k, v in named.items()}
        if isinstance(node, Not):
            sql, named = self.compile(node.node)
            return f'NOT coalesce({sql}, 0)', named
        sql, values = super().compile(node)
        listed = isinstance(node, InList) and not node.fold
        return self._named(sql, values, cast('InList', node).field.source if listed else None)

    def _named(self, sql: str, values: Any, field: str | None) -> tuple[str, dict[str, object]]:
        named: dict[str, object] = {}
        for at, value in enumerate(values):
            self._bound_names += 1
            name = f'{field}_{at}' if field else f'value{self._bound_names}'
            named[name] = value
            sql = sql.replace('?', f':{name} ', 1)
        return sql, named

    @override
    def _from_where(self, clause: Any) -> Clause:
        if clause is None:
            return super()._from_where(None)
        sql, named = clause
        values = tuple(named[name] for name in re.findall(r':(\w+) ', sql))
        return super()._from_where((re.sub(r':\w+ ', '?', sql), values))


class BoundedCountForgetsTheFilter(Mistaken):
    """Only a count with a limit, which a table with `max_filtered_count` asks for, is of every row."""

    @override
    def count(self, handle: Any, clause: Any, *, limit: int | None) -> int:
        return super().count(handle, clause if limit is None else None, limit=limit)


class TruncatedByEveryRow(Mistaken):
    """Whether a list is cut is looked up over every row, so a user is told that others hold more values."""

    @override
    def values(self, handle: Any, clause: Any, *, field: SourceField, limit: int) -> ValueCounts:
        cut = super().values(handle, None, field=field, limit=limit).truncated
        return replace(super().values(handle, clause, field=field, limit=limit), truncated=cut)


class FirstConnectionKept(Changed):
    """The first connection it is given answers every later request."""

    first: Any = None

    @override
    def given(self, handle: Any, clause: Any) -> tuple[Any, Any]:
        self.first = handle if self.first is None else self.first
        return self.first, clause


class CountsKeptByClause(Mistaken):
    """Counts kept on the adapter by their clause, and not by the connection."""

    @override
    def count(self, handle: Any, clause: Any, *, limit: int | None) -> int:
        kept: dict[object, int] = self.__dict__.setdefault('kept', {})
        if (clause, limit) not in kept:
            kept[clause, limit] = super().count(handle, clause, limit=limit)
        return kept[clause, limit]


class ClauseKeptOnTheAdapter(Mistaken):
    """`page` reads the clause `compile` made last, which is another request's once two are answered at a time."""

    last: Any = None

    @override
    def compile(self, node: FilterNode) -> Clause:
        self.last = super().compile(node)
        return self.last

    @override
    def page(self, handle: Any, clause: Any, **rest: Any) -> Any:
        return super().page(handle, None if clause is None else self.last, **rest)


class SourceOfEveryTable(Mistaken):
    """`source` names the database alone, so two tables on one cache share their totals and lists."""

    def __init__(self, database: str, table: str, **options: Any) -> None:
        super().__init__(database, table, **options)
        self.source: str = database


#: Each adapter and the first test that must find it: who sees what wherever a user's rows are at stake. One mistake is
#: left out: a page that reads its keys under the filter and then the rows by key alone is right wherever the key is
#: unique, as `unique_key` says it is and as the tests' own table makes it. The table finds it where the key is not
#: (`tests/test_adapter_scopes.py`)
FOUND_BY: dict[type[SqliteAdapter], str] = {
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
    AccentsIgnored: 'test_a_tenant_is_told_from_one_that_looks_alike',
    BoundedCountForgetsTheFilter: 'test_a_bounded_count_and_a_cut_list_are_of_the_scope',
    ClauseKeptOnTheAdapter: 'test_an_adapter_keeps_nothing_of_a_request',
    CountsKeptByClause: 'test_an_adapter_keeps_nothing_of_a_request',
    DeepFilterLeftOut: 'test_a_scope_of_many_parts_loses_none',
    DigitsAsANumber: 'test_a_tenant_is_told_from_one_that_looks_alike',
    FalsyValuesLeftOut: 'test_a_user_sees_the_rows_of_the_scope_and_no_other',
    FirstConnectionKept: 'test_an_adapter_keeps_nothing_of_a_request',
    KeysOfTheListBefore: 'test_a_long_scope_is_beside_the_base_filter_and_forgets_the_one_before',
    LastNewlineIgnored: 'test_a_tenant_is_told_from_one_that_looks_alike',
    LongFilterLeftOutOfLists: 'test_a_long_scope_is_beside_the_base_filter_and_forgets_the_one_before',
    LongListWithoutParentheses: 'test_a_long_scope_is_beside_the_base_filter_and_forgets_the_one_before',
    LongTextCut: 'test_a_tenant_is_told_from_one_that_looks_alike',
    NameForSource: 'test_a_field_is_read_by_the_databases_name',
    NumbersAsFloats: 'test_an_owner_is_told_from_the_number_beside_it',
    OneConditionPerField: 'test_a_user_who_filters_by_the_scopes_own_field_sees_no_more',
    OneListPerField: 'test_a_user_who_filters_by_the_scopes_own_field_sees_no_more',
    OneNameForTwoValues: 'test_a_user_who_filters_by_the_scopes_own_field_sees_no_more',
    SourceOfEveryTable: 'test_it_says_what_it_reads',
    TruncatedByEveryRow: 'test_a_bounded_count_and_a_cut_list_are_of_the_scope',
    ValueEndsAtANul: 'test_a_tenant_with_a_nul_is_not_the_one_before_it',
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
    classes = [f'class Test{kind.__name__}(made.TestSqlite):\n    kind = made.{kind.__name__}\n' for kind in FOUND_BY]
    path.write_text('from tests import test_adapter_contract as made\n' + ''.join(classes))
    asked = [f'{path}::Test{kind.__name__}::{test}' for kind, test in FOUND_BY.items()]
    failed = Failures()
    pytest.main(['-q', '-p', 'no:cacheprovider', '--tb=no', '-m', 'not hypothesis', *asked], plugins=[failed])
    return failed.found


@pytest.mark.parametrize(('mistaken', 'test'), FOUND_BY.items(), ids=lambda each: getattr(each, '__name__', ''))
def test_an_adapter_with_a_mistake_fails(failures: set[tuple[str, str]], mistaken: type[SqliteAdapter], test: str):
    """PRD-X11: each mistake is found, without a generated request, by the test that is about it. Catches contract tests
    that pass whatever they are given."""
    assert (f'Test{mistaken.__name__}', test) in failures, mistaken.__doc__
