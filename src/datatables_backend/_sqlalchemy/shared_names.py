"""The names of the values in a statement: SQLAlchemy sends one value for a name, wherever it stands (PRD-F31)."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from itertools import chain
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BindParameter
from sqlalchemy.exc import CompileError
from sqlalchemy.sql.visitors import iterate

from ..protocol import SchemaError
from .compiled import compiled_once

if TYPE_CHECKING:
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql.elements import ClauseElement

#: The bound parameter of the keys of a query vector's draw that the page reads (PRD-F49); the vector's own is
#: ``pgvector.QUERY_VECTOR``
NEAREST_KEYS = 'dtb_nearest_keys'
#: The bind parameter the full-text query is built over, in place of the text (PRD-F50)
QUERY_TEXT = 'dtb_query_text'
#: The names of the library's own values, which no limit may use: these, the vector's and that of a draw's number
LIBRARY_NAMES = frozenset((NEAREST_KEYS, QUERY_TEXT, 'dtb_query_vector', 'dtb_request'))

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
