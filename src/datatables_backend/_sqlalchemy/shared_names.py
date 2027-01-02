"""The names of the values in a statement: SQLAlchemy sends one value for a name, wherever it stands (PRD-F31)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from itertools import chain
import re
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BindParameter
from sqlalchemy import bindparam
from sqlalchemy.exc import CompileError
from sqlalchemy.exc import UnsupportedCompilationError
from sqlalchemy.sql.visitors import replacement_traverse

from ..protocol import SchemaError
from .compiled import asks_a_function
from .compiled import compiled_once
from .places import params_of
from .places import sees_params
from .places import with_places
from .sent import is_of_the_app
from .sent import sent_as
from .stored import python_type_of
from .stored import types_within

if TYPE_CHECKING:
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql.cache_key import CacheKey
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.sql.elements import ClauseElement
    from sqlalchemy.types import TypeEngine

    from .places import Given
    from .places import Place
    from .places import Places

#: The bound parameter of the keys of a query vector's draw that the page reads (PRD-F49); the vector's own is
#: ``pgvector.QUERY_VECTOR``
NEAREST_KEYS = 'dtb_nearest_keys'
#: The bind parameter the full-text query is built over, in place of the text (PRD-F50)
QUERY_TEXT = 'dtb_query_text'
#: The names of the library's own values, which no limit may use: these, the vector's and that of a draw's number
LIBRARY_NAMES = frozenset((NEAREST_KEYS, QUERY_TEXT, 'dtb_query_vector', 'dtb_request'))

type _Named = BindParameter[object]
#: What a name stands for at one place: its value, or the function SQLAlchemy asks when it sends the statement
type _Meant = tuple[_Named, object]
_NOBODY: frozenset[str] = frozenset()
_NOTHING: Given = {}

_NUMBERED = re.compile(r'(.+)_\d+', re.DOTALL)


type _Written = tuple[Compiled, CacheKey | None]


def named_apart[Condition: ClauseElement](condition: Condition) -> Condition:
    """``condition``, one the library wrote for a request, with a name for each of its values that no column and no
    value of the app's has. SQLAlchemy names a value after its column, and one before 2.0.56 or 2.1.6 gives those of a
    list the names of others: the list of ``team`` and the value of a column ``team_1`` both have a ``team_1_1``, and
    the user's list took the place of the limit's value."""

    def renamed(element: object, **_how: object) -> object:
        if not isinstance(element, BindParameter) or not element.unique:
            return None
        bind = cast('_Named', element)
        own = bindparam(
            'dtb_value',
            bind.value,
            type_=bind.type,
            unique=True,
            expanding=bind.expanding,
            literal_execute=bind.literal_execute,
        )
        own.expand_op = bind.expand_op  # by which an empty list is written
        return own

    return cast('Condition', replacement_traverse(condition, {}, renamed))


def refuse_shared_names(statement: ClauseElement, dialect: Dialect, own: frozenset[str] = _NOBODY) -> _Written:
    """``statement`` as ``compiled_once`` gives it. What a name means is read in every place there is: in the statement
    as SQLAlchemy shows it, with what ``.params()`` gave around each place; in what is written, to which an
    ``aliased()`` class or a construct of the app's may add; and in the statement's cache key, from which SQLAlchemy
    takes what it sends. ``own`` are the library's names in it, whose values come when it runs.

    Raises:
        SchemaError: a name stands for two values, as ``:id`` in two limits, and SQLAlchemy sends one value for a name;
            or for one value that two types send in two ways, as far as Python shows it; or two names are written
            alike for the driver; or a ``.params()`` stands where this SQLAlchemy does not tell of it.
    """
    compiled, key = _compiled(statement, dialect, own, compiled_once)
    _refuse_names_sent_alike(compiled)
    _refuse_a_list_over_a_value(statement, compiled)
    given = _given_by_params(compiled, key)
    if not (given or asks_a_function(compiled, key)) and all(bind.unique for bind in _written(compiled)):
        return compiled, key  # no name but SQLAlchemy's own; for a function's value it writes the statement anew
    places = _compiled(statement, dialect, own, with_places)
    _refuse_a_name_sqlalchemy_made(places, given)
    meant = _all_meant(chain(_shown(statement, {}), _listed(key, given), places.places()), own)
    _refuse_two_meanings(chain(meant, _given_to_all(places, given)), dialect)
    return compiled, key


def _compiled[Made](
    statement: ClauseElement, dialect: Dialect, own: frozenset[str], write: Callable[[ClauseElement, Dialect], Made]
) -> Made:
    try:
        return write(statement, dialect)
    except AssertionError as error:  # SQLAlchemy 2.0's own, which says nothing
        raise _sent_as_one('one name') from error
    except CompileError as error:
        if not _is_of_names(error):
            raise  # what the database lacks, or the app's own
        _refuse_two_meanings(_all_meant(_shown(statement, {}), own), dialect)  # one name for a list and for a value
        raise _unwritable(error) from error


def _is_of_names(error: CompileError) -> bool:
    told = not isinstance(error, UnsupportedCompilationError)
    return told and any(word in str(error).lower() for word in ('cte', 'bindparam', 'parameter'))


def _unwritable(error: CompileError) -> SchemaError:
    named = 'cte()' if 'CTE' in str(error) else 'bindparam()'
    return SchemaError(
        f'SQLAlchemy cannot write the limits and the source in one statement: {error}. Give each {named} a name of its '
        'own there, or none.'
    )


def _all_meant(places: Iterable[Place], own: frozenset[str]) -> Iterator[_Meant]:
    """What each name means at each of ``places``, but for those SQLAlchemy made and the library's ``own``."""
    return (_meant(bind, given) for bind, given in places if not bind.unique and bind.key not in own)


def _listed(key: CacheKey | None, given: Given) -> Iterator[Place]:
    """The values that SQLAlchemy sends from the statement's cache key: all but those of a ``given`` name."""
    listed = cast('Iterable[_Named]', getattr(key, 'bindparams', ()))
    return ((bind, _NOTHING) for bind in listed if bind.key not in given)


def _given_by_params(compiled: Compiled, key: CacheKey | None) -> Given:
    """What the statement's ``.params()`` give, wherever they stand: SQLAlchemy 2.1 sends it for every value of the
    name, and 2.0 gives it to the value itself. Of two for one name SQLAlchemy takes one.

    Raises:
        SchemaError: there is one, and this SQLAlchemy does not tell where it stands (``sees_params``).
    """
    given = cast('Given', getattr(key, 'params', None) or getattr(compiled, '_collected_params', None) or _NOTHING)
    if given and not sees_params(compiled.dialect):
        raise SchemaError(
            'A .params() in the limits or the source gives a value, and this version of SQLAlchemy does not tell the '
            'library which other value of that name it changes. Write the value itself, owner == user.id, or give it '
            'by bindparam(name, value).'
        )
    return given


def _refuse_a_name_sqlalchemy_made(places: Places, given: Given) -> None:
    """Raise ``SchemaError`` where a ``.params()`` gives a value to a name that SQLAlchemy made, as ``id_1`` for
    ``id == 1``: it takes the value, and which value has the name depends on what stands before it in the statement."""
    names = set(chain(given, *places.given()))
    name = next((name for bind, name in _written(places).items() if bind.unique and name in names), None)
    if name is not None:
        raise SchemaError(
            f'A .params() in the limits or the source gives a value for "{name}", a name that SQLAlchemy made for a '
            'value of the statement, as id_1 for id == 1. Give .params() only names of your own bindparam(), none that '
            'ends in an underscore and a number.'
        )


def _given_to_all(places: Places, given: Given) -> Iterator[_Meant]:
    """Each value that a ``.params()`` gives, as the meaning of its name everywhere, beside what a value of that name
    has at its own place."""
    named = {bind.key: bind for bind, _ in places.places() if not bind.unique}
    for params in (given, *places.given()):
        yield from ((named[name], params[name]) for name in named.keys() & params.keys())


def _refuse_two_meanings(meant: Iterable[_Meant], dialect: Dialect) -> None:
    first: dict[str, _Meant] = {}
    for one in meant:
        name = one[0].key
        if name in LIBRARY_NAMES:
            raise SchemaError(
                f'A limit or the source names a value "{name}", a name of the library. Give it another name.'
            )
        _refuse(first.setdefault(name, one), one, dialect)


def _refuse(one: _Meant, other: _Meant, dialect: Dialect) -> None:
    name = other[0].key
    if not _is_one_value(one[1], other[1]):
        raise SchemaError(
            f'Two values of the limits and the source are named "{name}", and SQLAlchemy sends one value for a name. '
            'Give each a name of its own, or write the value itself: owner == user.id. In a construct of your own use '
            'bindparam(..., unique=True).'
        )
    if not _is_sent_alike(one, other, dialect) or _is_read_as_one(one[0].type, other[0].type, dialect):
        raise SchemaError(
            f'The value "{name}" of the limits and the source is compared with columns of two types, which send it to '
            'the database in two ways, and SQLAlchemy sends one value for a name. Give each a name of its own, or '
            'write the value itself: expires > now.'
        )


def _is_one_value(one: object, other: object) -> bool:
    """Whether two values are surely one to the database. Python calls more equal than it does: ``1`` and ``True``, also
    within a JSON, or one moment in two time zones, which a column without a zone gets as two times."""
    return one is other or (type(one) is type(other) and one == other and _as_written(one) == _as_written(other))


def _as_written(value: object) -> object:
    if isinstance(value, (set, frozenset)):  # in no order
        return sorted(map(repr, cast('Iterable[object]', value)))
    return repr(value)


def _is_sent_alike(one: _Meant, other: _Meant, dialect: Dialect) -> bool:
    (bind, value), (again, _) = one, other
    if bind.type is again.type:
        return True
    if callable(value):  # asked when it is sent, and not before
        return _are_of_a_kind(bind.type, again.type)
    try:
        return bool(sent_as(bind, value, dialect) == sent_as(again, value, dialect))
    except Exception:  # what one of the types does not take, or no bool, as of two arrays
        return False


def _are_of_a_kind(one: TypeEngine[object], other: TypeEngine[object]) -> bool:
    """Whether two types send any value alike, by what they are: a ``String`` and a ``Text``, no ``Date`` and
    ``DateTime``; of the app's own only two of one class."""
    own = any(map(is_of_the_app, chain(types_within(one), types_within(other))))
    return type(one) is type(other) or (not own and python_type_of(one) is python_type_of(other))


def _is_read_as_one(one: TypeEngine[object], other: TypeEngine[object], dialect: Dialect) -> bool:
    """Whether the database reads a value of two types as one of them at both places: asyncpg gives one name one number,
    which PostgreSQL reads as the type of its first place."""
    if dialect.driver != 'asyncpg' or _as_told(one, dialect) == _as_told(other, dialect):
        return False
    item, another = _item_of(one), _item_of(other)
    return _has_a_zone(item) != _has_a_zone(another) or not _are_of_a_kind(item, another)


def _item_of(kind: TypeEngine[object]) -> TypeEngine[object]:
    """The type of an array's items; ``kind`` itself where it is none."""
    return cast('TypeEngine[object]', getattr(kind, 'item_type', kind))


def _has_a_zone(kind: TypeEngine[object]) -> bool:
    return bool(getattr(kind, 'timezone', False))


def _as_told(kind: TypeEngine[object], dialect: Dialect) -> str:
    """How a statement tells the database the type of a value, ``$1::DATE``; the type's name where it tells none."""
    written = str(bindparam('told', type_=kind).compile(dialect=dialect))
    if '::' in written:
        return written
    try:
        return kind.compile(dialect=dialect)
    except CompileError:  # of no type that SQLAlchemy knows
        return written


def _refuse_names_sent_alike(compiled: Compiled) -> None:
    """Raise ``SchemaError`` where a driver's own signs in names (``org.id``) make two of them one (``org_id``)."""
    twice = next(_written_twice(compiled), None)
    if twice is not None:
        raise _sent_as_one(f'"{twice}"')


def _refuse_a_list_over_a_value(statement: ClauseElement, compiled: Compiled) -> None:
    """The same where SQLAlchemy gives a value of a list the name of another value (``named_apart``)."""
    binds = cast('Mapping[_Named, str]', getattr(compiled, 'bind_names', {}))
    lists = {name for bind, name in binds.items() if bind.expanding}
    sent = _as_sent(compiled)
    if set(map(sent, lists)).isdisjoint(chain.from_iterable(map(_stems, map(sent, set(binds.values()))))):
        return
    if _loses_a_value(cast('SQLCompiler', statement.compile(dialect=compiled.dialect)), lists):
        raise _sent_as_one('one name')


def _loses_a_value(fresh: SQLCompiler, lists: set[str]) -> bool:
    names = set(cast('Mapping[_Named, str]', fresh.bind_names).values())
    # the library's own names have their values when the statement runs
    given = {name: [None] if name in lists else None for name in LIBRARY_NAMES & names}
    try:
        state = fresh.construct_expanded_state(given, escape_names=False)
    except (TypeError, KeyError):  # a number that took the place of a list, or a list whose name another took
        return True
    listed = chain.from_iterable(state.parameter_expansion.values())
    every = [*map(_as_sent(fresh), _sent_or_expanded(fresh)), *listed]
    return len(set(every)) < len(every)


def _as_sent(compiled: Compiled) -> Callable[[str], str]:
    """What the driver gets for a name, of which SQLAlchemy 2.0 replaces some signs, as the point of ``org.id_1``; the
    names of a list's values are made of the replaced one."""
    escaped = cast('Mapping[str, str]', getattr(compiled, 'escaped_bind_names', {}))
    return lambda name: escaped.get(name, name)


def _sent_or_expanded(fresh: SQLCompiler) -> set[str]:
    """The names but those of values written into the SQL, as Oracle's numbers of a page; also of lists, by which
    SQLAlchemy asks for the list once the values of another are there."""
    binds = cast('Mapping[_Named, str]', fresh.bind_names).items()
    return {name for bind, name in binds if bind not in fresh.literal_execute_params}


def _stems(name: str) -> Iterator[str]:
    """The lists whose values SQLAlchemy may call ``name``: ``a_1`` and ``a`` for ``a_1_2``."""
    while (stem := _NUMBERED.fullmatch(name)) is not None:
        name = stem[1]
        yield name


def _sent_as_one(name: str) -> SchemaError:
    return SchemaError(
        f'Two values of a statement are both sent as {name}: SQLAlchemy names a value after its column and writes "_" '
        'for a sign that the driver reads itself, as the point of "org.id". Declare one of the columns with a key of '
        "its own, Column('org.id', key='organisation'), and use that key; give one of two bindparam() another name. "
        'SQLAlchemy before 2.0.56, and 2.1 before 2.1.6, also gives a list of values of "team" the name of a value of '
        '"team_1". SQLAlchemy 2.1.6 or later mixes up none of these.'
    )


def _written_twice(compiled: Compiled) -> Iterator[str]:
    names = set(cast('Mapping[_Named, str]', getattr(compiled, 'bind_names', {})).values())
    written = Counter(map(_as_sent(compiled), names))
    return (name for name, times in written.items() if times > 1)


def _shown(element: ClauseElement, given: Given) -> Iterator[Place]:
    """Each named value in ``element``, with the values that ``.params()`` gave around it: the outermost one's counts,
    as in SQLAlchemy, so that a request's value takes the place of a default."""
    own = params_of(element)
    given = {**own, **given} if own else given
    if isinstance(element, BindParameter) and not element.unique:
        yield cast('_Named', element), given
    for child in element.get_children():
        yield from _shown(child, given)


def _meant(bind: _Named, given: Given) -> _Meant:
    """The name of ``bind`` and what it stands for.

    Raises:
        SchemaError: it has no value, which SQLAlchemy sends as NULL where it kept the statement of a request that had
            one.
    """
    if bind.key in given:
        return bind, given[bind.key]
    if bind.required:
        raise SchemaError(
            f'A limit names the value "{bind.key}" and gives none. Give it one with the condition, as in '
            f'text(...).bindparams({bind.key}=user.id).'
        )
    return bind, bind.callable or bind.value


def _written(compiled: Compiled) -> Mapping[_Named, str]:
    return cast('Mapping[_Named, str]', getattr(compiled, 'bind_names', {}))
