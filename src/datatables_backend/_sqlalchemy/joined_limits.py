"""The app's limits as the library's statements hold them, so that each means beside the others what it means alone
(PRD-F31): each in parentheses, as the app wrote it. Nothing inside one is rewritten or copied: SQLAlchemy keeps parts
of a limit where a copy does not reach them (an ``aliased()`` class's subquery, a relationship's join), and a copy then
means something else than what the app wrote. What would mean something else beside another limit is refused."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from itertools import chain
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BindParameter
from sqlalchemy import ColumnElement
from sqlalchemy import FromClause
from sqlalchemy import SelectBase
from sqlalchemy import TextClause
from sqlalchemy import select
from sqlalchemy.exc import CompileError
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.elements import False_
from sqlalchemy.sql.elements import Grouping
from sqlalchemy.sql.elements import True_
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.visitors import iterate

from ..protocol import SchemaError
from .limits import joined_by
from .limits import name_of
from .limits import plain_element
from .open_text import is_of_the_app
from .open_text import is_text
from .running import compiled_once
from .vector import LIBRARY_NAMES

if TYPE_CHECKING:
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Dialect

type _Condition = ColumnElement[bool]


def grouped[Limit](limit: Limit) -> Limit:
    """``limit`` in parentheses. SQLAlchemy writes what it cannot read (SQL text, an operator or a construct of the
    app's) as it is, so an OR in it would let rows past every other limit. All limits get them, since a list of the
    kinds that need none was wrong before."""
    element = plain_element(limit)
    if not isinstance(element, ColumnElement | TextClause) or isinstance(element, True_ | False_):
        return limit  # a bool of either language, which SQLAlchemy writes for each database
    whole = cast('ClauseElement', element).self_group(against=operators.and_)
    return cast('Limit', whole if _stands_alone(whole) else Grouping(cast('_Condition', whole)))


def _stands_alone(element: object) -> bool:
    """Whether ``element`` has its parentheses, or is an ``and_()`` of nothing, which is not written at all."""
    return isinstance(element, Grouping) or (isinstance(element, BooleanClauseList) and not element.clauses)


# -- values ---


type _Named = BindParameter[object]
#: The values that ``.params()`` gives, by name
type _Given = Mapping[str, object]
#: What a name stands for at one place: its value, or the function SQLAlchemy asks for it when it sends the statement
type _Meant = tuple[str, object]
_NOBODY: frozenset[str] = frozenset()
_NOTHING: _Given = {}

#: Where SQLAlchemy 2.1 keeps the values ``.params()`` gives a ``text()`` or a ``select()``, for the whole statement
_PARAMS = '_params'


def refuse_shared_names(statement: ClauseElement, dialect: Dialect, own: frozenset[str] = _NOBODY) -> None:
    """Raise ``SchemaError`` where a name stands for two values in ``statement``, as ``:id`` in two limits: SQLAlchemy
    sends one value for a name. What a name means is read in every place there is: in the statement as SQLAlchemy
    shows it, with what ``.params()`` gave around each place; in what is written, to which an ``aliased()`` class or a
    construct of the app's may add; and in the statement's cache key, from which SQLAlchemy takes what it sends.
    ``own`` are the library's names in it, whose values come when it runs."""
    try:
        compiled, key = compiled_once(statement, dialect)
    except CompileError as error:
        _refuse_two_meanings(_all_meant(statement, (), own))  # one name for a list and for a value
        raise _unwritable(error) from error
    if all(bind.unique for bind in _written(compiled)):
        return  # no name but SQLAlchemy's own
    fresh = statement.compile(dialect=dialect)  # with this request's values
    listed = cast('Iterable[_Named]', getattr(key, 'bindparams', ()))
    meant = _all_meant(statement, chain(_written(fresh), listed), own)
    _refuse_two_meanings(meant)


def _unwritable(error: CompileError) -> SchemaError:
    named = 'cte()' if 'CTE' in str(error) else 'bindparam()'
    return SchemaError(
        f'SQLAlchemy cannot write the limits and the source in one statement: {error}. Give each {named} a name of its '
        'own there, or none.'
    )


def _all_meant(statement: ClauseElement, written: Iterable[_Named], own: frozenset[str]) -> Iterator[_Meant]:
    """What each name but the library's ``own`` means at each place of ``statement``, and in the binds ``written`` that
    it does not show. A ``.params()`` gives a value to these too, wherever they stand."""
    shown = list(_shown(statement, {}))
    given = own.union(chain.from_iterable(map(_params_of, iterate(statement))))
    found = [*shown, *((bind, _NOTHING) for bind in _hidden(written, shown) if bind.key not in given)]
    return (_meant(bind, params) for bind, params in found if bind.key not in own)


def _hidden(written: Iterable[_Named], shown: list[tuple[_Named, _Given]]) -> Iterator[_Named]:
    seen = {id(bind) for bind, _ in shown}
    return (bind for bind in written if not bind.unique and id(bind) not in seen)


def _refuse_two_meanings(meant: Iterable[_Meant]) -> None:
    first: dict[str, object] = {}
    for name, value in meant:
        _refuse(name, first.setdefault(name, value), value)


def _refuse(name: str, one: object, other: object) -> None:
    if name in LIBRARY_NAMES:
        raise SchemaError(f'A limit or the source names a value "{name}", a name of the library. Give it another name.')
    if one is not other and one != other:
        raise SchemaError(
            f'Two values of the limits and the source are named "{name}", and SQLAlchemy sends one value for a name. '
            'Give each a name of its own, or write the value itself: owner == user.id. In a construct of your own use '
            'bindparam(..., unique=True).'
        )


def _shown(element: ClauseElement, given: _Given) -> Iterator[tuple[_Named, _Given]]:
    """Each named value in ``element``, with the values that ``.params()`` gave around it: the outermost one's counts,
    as in SQLAlchemy, so that a request's value takes the place of a default."""
    own = _params_of(element)
    given = {**own, **given} if own else given
    if isinstance(element, BindParameter) and not element.unique:
        yield cast('_Named', element), given
    for child in element.get_children():
        yield from _shown(child, given)


def _meant(bind: _Named, given: _Given) -> _Meant:
    """The name of ``bind`` and what it stands for.

    Raises:
        SchemaError: it has no value, which SQLAlchemy sends as NULL where it kept the statement of a request that had
            one.
    """
    if bind.key in given:
        return bind.key, given[bind.key]
    if bind.required:
        raise SchemaError(
            f'A limit names the value "{bind.key}" and gives none. Give it one with the condition, as in '
            f'text(...).bindparams({bind.key}=user.id).'
        )
    return bind.key, bind.callable or bind.value


def _params_of(element: object) -> _Given:
    return cast('_Given', getattr(element, _PARAMS, None) or {})


def _written(compiled: Compiled) -> Iterable[_Named]:
    return cast('Mapping[_Named, str]', getattr(compiled, 'bind_names', {}))


# -- limits beside a table the library joins ---


def set_apart(conditions: Iterable[ClauseElement], key: ColumnElement[object], source: FromClause) -> list[_Condition]:
    """``conditions``, the app's limits and the request's on ``source``, as they stand where the library joins a child
    table to it (``ChildVectors``, ``ChildText``): beside the join if all of them only compare columns. Else all of them
    go together into a ``select()`` of its own that gives the ``key`` of each row. SQLAlchemy ties a subquery to the
    ``select()`` around it alone, so that a ``not_in()`` over the chunks in a limit does not look at the one chunk of a
    joined row and hide nothing, and SQL text (``id > 1``) names no column of the child's.

    Raises:
        SchemaError: they would go into that ``select()``, and one of them joins a table to the source: outside, where a
            query text's match or score may read it, its rows would stand under no limit.
    """
    given = cast('list[_Condition]', list(conditions))
    if all(map(_is_plain, given)):
        return given
    joined = joined_by(given, source)
    if joined:
        raise SchemaError(_told_apart(joined))
    return [key.in_(select(key).select_from(source).where(*given).correlate(None))]


def _told_apart(joined: Iterable[FromClause]) -> str:
    names = ', '.join(sorted(map(name_of, joined)))
    return (
        f'A limit joins {names} to the source, and one of the limits holds a subquery, SQL text or a construct of your '
        'own. Beside child_vectors or child_text the library cannot keep both together. Read that table in a subquery, '
        'key.in_(select(...)), make the join a part of the source, or write every limit as comparisons of columns.'
    )


def _is_plain(condition: ClauseElement) -> bool:
    """Whether ``condition`` only compares and computes with values and columns."""
    return all(map(_is_plain_part, cast('Iterable[ClauseElement]', iterate(condition))))


def _is_plain_part(element: ClauseElement) -> bool:
    if isinstance(element, FromClause | SelectBase) and not isinstance(element, FunctionElement):
        return False
    return not (is_text(cast('object', element)) or is_of_the_app(cast('object', element)))
