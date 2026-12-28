"""The names of the values in a statement: SQLAlchemy sends one value for a name, wherever it stands (PRD-F31)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from itertools import chain
from itertools import filterfalse
from operator import attrgetter
from operator import itemgetter
import re
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import BindParameter
from sqlalchemy import bindparam
from sqlalchemy.exc import CompileError
from sqlalchemy.exc import UnsupportedCompilationError
from sqlalchemy.sql.visitors import replacement_traverse

from ..protocol import SchemaError
from .compiled import compiled_once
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
#: What a name stands for at one place: its value, or the function SQLAlchemy asks when it sends the statement
type _Meant = tuple[_Named, object]
_NOBODY: frozenset[str] = frozenset()
_NOTHING: _Given = {}

#: Where SQLAlchemy 2.1 keeps the values ``.params()`` gives a ``text()`` or a ``select()``, for the whole statement
_PARAMS = '_params'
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
            or for one value that two types send in two ways, as a day and a time; or two names are written alike for
            the driver.
    """
    compiled, key = _compiled(statement, dialect, own, compiled_once)
    _refuse_names_sent_alike(compiled)
    _refuse_a_list_over_a_value(statement, compiled)
    given = _given_by_params(compiled, key)
    if not given and all(bind.unique for bind in _written(compiled)):
        return compiled, key  # no name but SQLAlchemy's own
    fresh, _ = _compiled(statement, dialect, own, _compiled_anew)  # with this request's values
    written = _written(fresh)
    _refuse_a_name_sqlalchemy_made(written, given)
    meant = _all_meant(statement, _listed_or_written(key, written), given, own)
    _refuse_two_meanings(chain(meant, _given_to_all(statement, written, given)), dialect)
    return compiled, key


def _compiled_anew(statement: ClauseElement, dialect: Dialect) -> _Written:
    return statement.compile(dialect=dialect), None


def _compiled(
    statement: ClauseElement, dialect: Dialect, own: frozenset[str], write: Callable[[ClauseElement, Dialect], _Written]
) -> _Written:
    try:
        return write(statement, dialect)
    except AssertionError as error:  # SQLAlchemy 2.0's own, which says nothing
        raise _sent_as_one('one name') from error
    except CompileError as error:
        if not _is_of_names(error):
            raise  # what the database lacks, or the app's own
        _refuse_two_meanings(_all_meant(statement, (), _NOTHING, own), dialect)  # one name for a list and for a value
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


def _all_meant(
    statement: ClauseElement, written: Iterable[_Named], given: _Given, own: frozenset[str]
) -> Iterator[_Meant]:
    """What each name but the library's ``own`` means at each place of ``statement``, and in the binds ``written`` that
    it does not show."""
    shown = list(_shown(statement, {}))
    hidden = ((bind, _NOTHING) for bind in _hidden(statement, written, given, {id(bind) for bind, _ in shown}))
    return (_meant(bind, params) for bind, params in chain(shown, hidden) if bind.key not in own)


def _listed_or_written(key: CacheKey | None, written: Mapping[_Named, str]) -> list[_Named]:
    """The values in the statement's cache key and those ``written`` beside them, but SQLAlchemy's copies of the former,
    as it makes of a relationship's join."""
    listed = list(cast('Iterable[_Named]', getattr(key, 'bindparams', ())))
    known = {(bind.key, id(bind.value)) for bind in listed}
    return [*listed, *(bind for bind in written if (bind.key, id(bind.value)) not in known)]


def _hidden(statement: ClauseElement, written: Iterable[_Named], given: _Given, seen: set[int]) -> Iterator[_Named]:
    """The named values of ``written`` that are not ``seen``, but those that get theirs by a ``.params()`` around them:
    one that ``statement`` shows, or for a name without a default one that it does not show either."""
    givers = [giver for giver, _ in _givers(statement, {})]
    unseen = given.keys() - set(chain.from_iterable(map(_params_of, givers)))
    seen = seen.union(*map(_reached_by, givers))
    named = filterfalse(attrgetter('unique'), written)
    return (bind for bind in named if id(bind) not in seen and not _is_required(bind, unseen))


def _is_required(bind: _Named, names: set[str]) -> bool:
    return bind.required and bind.key in names


def _reached_by(giver: ClauseElement) -> set[int]:
    """The values in ``giver`` that its ``.params()`` names, also those that its elements do not show."""
    names = _params_of(giver)
    return {id(bind) for bind in _read_in(giver) if bind.key in names}


def _read_in(giver: ClauseElement) -> Iterable[_Named]:
    """The values in ``giver``, also those that its elements do not show."""
    key = giver._generate_cache_key()  # pyright: ignore[reportPrivateUsage]  # as ``compiled_once``
    return cast('Iterable[_Named]', getattr(key, 'bindparams', ()))


def _given_by_params(compiled: Compiled, key: CacheKey | None) -> _Given:
    """What the statement's ``.params()`` give, wherever they stand: SQLAlchemy 2.1 sends it for every value of the
    name, and 2.0 gives it to the value itself. Of two for one name SQLAlchemy takes one."""
    return cast('_Given', getattr(key, 'params', None) or getattr(compiled, '_collected_params', None) or _NOTHING)


def _refuse_a_name_sqlalchemy_made(written: Mapping[_Named, str], given: _Given) -> None:
    """Raise ``SchemaError`` where a ``.params()`` gives a value to a name that SQLAlchemy made, as ``id_1`` for
    ``id == 1``: it takes the value, and which value has the name depends on what stands before it in the statement."""
    name = next((name for bind, name in written.items() if bind.unique and name in given), None)
    if name is not None:
        raise SchemaError(
            f'A .params() in the limits or the source gives a value for "{name}", a name that SQLAlchemy made for a '
            'value of the statement, as id_1 for id == 1. Give .params() only names of your own bindparam(), none that '
            'ends in an underscore and a number.'
        )


def _given_to_all(statement: ClauseElement, written: Iterable[_Named], given: _Given) -> Iterator[_Meant]:
    """Each value that a ``.params()`` gives, as the meaning of its name everywhere, beside what a value of that name
    has at its own place."""
    named = {bind.key: bind for bind in written if not bind.unique}
    for params in chain((given,), map(itemgetter(1), _givers(statement, {}))):
        yield from ((named[name], params[name]) for name in named.keys() & params.keys())


def _refuse_two_meanings(meant: Iterable[_Meant], dialect: Dialect) -> None:
    first: dict[str, _Meant] = {}
    for one in meant:
        _refuse(first.setdefault(one[0].key, one), one, dialect)


def _refuse(one: _Meant, other: _Meant, dialect: Dialect) -> None:
    name = other[0].key
    if name in LIBRARY_NAMES:
        raise SchemaError(f'A limit or the source names a value "{name}", a name of the library. Give it another name.')
    if one[1] is not other[1] and one[1] != other[1]:
        raise SchemaError(
            f'Two values of the limits and the source are named "{name}", and SQLAlchemy sends one value for a name. '
            'Give each a name of its own, or write the value itself: owner == user.id. In a construct of your own use '
            'bindparam(..., unique=True).'
        )
    if not _is_sent_alike(one, other, dialect):
        raise SchemaError(
            f'The value "{name}" of the limits and the source is compared with columns of two types, which send it to '
            'the database in two ways, and SQLAlchemy sends one value for a name. Give each a name of its own, or '
            'write the value itself: expires > now.'
        )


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


def _shown(element: ClauseElement, given: _Given) -> Iterator[tuple[_Named, _Given]]:
    """Each named value in ``element``, with the values that ``.params()`` gave around it: the outermost one's counts,
    as in SQLAlchemy, so that a request's value takes the place of a default."""
    own = _params_of(element)
    given = {**own, **given} if own else given
    if isinstance(element, BindParameter) and not element.unique:
        yield cast('_Named', element), given
    for child in element.get_children():
        yield from _shown(child, given)


def _givers(element: ClauseElement, given: _Given) -> Iterator[tuple[ClauseElement, _Given]]:
    """Each part of ``element`` that has a ``.params()``, with the values it gives, as ``_shown`` reads them."""
    own = _params_of(element)
    given = {**own, **given} if own else given
    if own:
        yield element, {name: given[name] for name in own}
    for child in element.get_children():
        yield from _givers(child, given)


def _meant(bind: _Named, given: _Given) -> _Meant:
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


def _params_of(element: object) -> _Given:
    return cast('_Given', getattr(element, _PARAMS, None) or {})


def _written(compiled: Compiled) -> Mapping[_Named, str]:
    return cast('Mapping[_Named, str]', getattr(compiled, 'bind_names', {}))
