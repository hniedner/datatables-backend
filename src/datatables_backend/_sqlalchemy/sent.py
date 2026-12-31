"""What the database is sent for the values of a statement (PRD-C15, PRD-F31)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy import Enum
from sqlalchemy.types import JSON
from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from ..cache import exact_json
from .stored import types_within
from .stored import variant_on

if TYPE_CHECKING:
    from sqlalchemy import BindParameter
    from sqlalchemy.engine import Compiled
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql.compiler import SQLCompiler


def written_out(compiled: Compiled) -> tuple[str, str | None]:
    """The SQL of ``compiled``, a statement compiled for this request, and all it is sent with, as one exact text. Both
    are SQLAlchemy's own last form of them (``construct_expanded_state``), taken whole and never picked out by a name: a
    name may be escaped for the driver, shared or missing, and a value left out would show one user another's total.
    Where the SQL marks a value by its place alone (``?``), the names in the order of their places say which goes where.
    What each value's type makes of it stands beside them (``_by_type``). None for the text where a value has no exact
    one."""
    # escaped names fail on SQLAlchemy 2.0, where a list's has a sign the driver reads (``org.id``)
    state = cast('SQLCompiler', compiled).construct_expanded_state(escape_names=False)
    given = cast('Mapping[str, object]', state.parameters)
    names = sorted(given)
    return state.statement, exact_json([state.positiontup, names, [given[name] for name in names], _by_type(compiled)])


def _by_type(compiled: Compiled) -> list[object]:
    """What the type of each value of ``compiled`` makes of it, in their order: an app's type may read who asks, and two
    types may send one value in two ways."""
    binds = cast('Mapping[BindParameter[object], str]', getattr(compiled, 'bind_names', {}))
    values = cast('Mapping[str, object]', compiled.construct_params(escape_names=False))
    return [[type(bind.type).__qualname__, _made(bind, values[name], compiled.dialect)] for bind, name in binds.items()]


def _made(bind: BindParameter[object], value: object, dialect: Dialect) -> object:
    """What the type of ``bind`` makes of ``value``; the bind itself, which has no exact text, where a type of the app's
    writes it into the SQL as its Python likes (``literal_execute``)."""
    written = bind.literal_execute and any(map(is_of_the_app, types_within(bind.type)))
    return bind if written else sent_as(bind, value, dialect)


def sent_as(bind: BindParameter[object], value: object, dialect: Dialect) -> object:
    """What the database is sent for ``value`` by the type of ``bind``."""
    if not bind.expanding:
        return _processed(bind.type, [value], dialect)
    listed = cast('Sequence[Sequence[object]]', value or ())
    kinds = cast('Sequence[TypeEngine[object]] | None', getattr(bind.type, 'types', None))
    return [_row(kinds, each, dialect) for each in listed] if kinds else _processed(bind.type, listed, dialect)


def _row(kinds: Sequence[TypeEngine[object]], row: Sequence[object], dialect: Dialect) -> list[object]:
    return [_processed(kind, [part], dialect) for kind, part in zip(kinds, row, strict=False)]


def _processed(kind: TypeEngine[object], values: Sequence[object], dialect: Dialect) -> object:
    """``values`` as ``kind`` sends them, asked for a list as a whole, which may be long. What SQLAlchemy's or a
    driver's own type makes of them is the same for everybody and may have no exact text (psycopg's ``Jsonb``): the
    values themselves then stand for it, beside the type's name, and what the engine's serializer makes of a JSON
    (``_serialized``)."""
    here = kind.dialect_impl(dialect)
    if isinstance(here, TypeDecorator) and type(here).bind_processor is TypeDecorator.bind_processor:  # pyright: ignore[reportUnknownMemberType]
        return _decorated(here, values, dialect)
    sent = _by_its_processor(here, values, dialect)
    return sent if _is_told_by(sent, here) else [type(here).__name__, values, _serialized(here, sent, dialect)]


def _serialized(kind: TypeEngine[object], sent: object, dialect: Dialect) -> object:
    """What the engine's ``json_serializer``, which may read who asks, makes of the objects psycopg is ``sent`` for a
    JSON column or a list of JSON: psycopg calls it itself, as it sends them. None where there is none, or no JSON."""
    write = cast('Callable[[object], object] | None', getattr(dialect, '_json_serializer', None))
    if write is None or not any(isinstance(each, JSON) for each in types_within(kind)):
        return None
    return _each_written(sent, write)


def _each_written(sent: object, write: Callable[[object], object]) -> object:
    if isinstance(sent, list | tuple):
        return [_each_written(each, write) for each in cast('Sequence[object]', sent)]
    return write(cast('object', getattr(sent, 'obj', None)))


def _by_its_processor(kind: TypeEngine[object], values: Sequence[object], dialect: Dialect) -> Sequence[object]:
    process = cast('Callable[[object], object] | None', kind.bind_processor(dialect))
    return values if process is None else [process(value) for value in values]


def _is_told_by(sent: object, kind: TypeEngine[object]) -> bool:
    return exact_json(sent) is not None or any(map(is_of_the_app, types_within(kind)))


def _decorated(kind: TypeDecorator[object], values: Sequence[object], dialect: Dialect) -> object:
    held = [cast('object', kind.process_bind_param(value, dialect)) for value in values] if _binds(kind) else values
    return _processed(kind.load_dialect_impl(dialect), held, dialect)


def bound_by_the_app(kind: TypeDecorator[object], value: object, dialect: Dialect) -> object:
    """What every ``TypeDecorator`` in ``kind`` makes of ``value`` before the type that ``dialect`` stores, which writes
    a member of an ``Enum`` as its label.

    Raises:
        NoMemberError: what the app's code makes of ``value`` is no member of the ``Enum``.
    """
    inside: TypeEngine[object] = kind
    while isinstance(inside, TypeDecorator):
        value = cast('object', inside.process_bind_param(value, dialect)) if _binds(inside) else value
        inside = variant_on(inside.load_dialect_impl(dialect), dialect)
    return _label(inside, value, dialect) if isinstance(inside, Enum) else value


class NoMemberError(LookupError):
    """An ``Enum`` refuses a value that is none of its members. What ``process_bind_param`` raises is never this one."""


def _label(kind: Enum, value: object, dialect: Dialect) -> object:
    write = cast('Callable[[object], object] | None', kind.bind_processor(dialect))
    try:
        return value if write is None else write(value)
    except LookupError as exc:
        raise NoMemberError from exc


def read_by_the_app(kind: TypeEngine[object], value: object, dialect: Dialect) -> object:
    """What every ``TypeDecorator`` in ``kind`` makes of ``value``, which the database holds, the innermost first."""
    if not isinstance(kind, TypeDecorator):
        return value
    held = read_by_the_app(variant_on(kind.load_dialect_impl(dialect), dialect), value, dialect)
    return cast('object', kind.process_result_value(held, dialect)) if _reads(kind) else held


def converts(kind: TypeDecorator[object]) -> bool:
    """Whether a ``TypeDecorator`` in ``kind`` has code of the app's for the values it is given."""
    return any(isinstance(each, TypeDecorator) and _binds(each) for each in types_within(kind))


def reads(kind: TypeDecorator[object]) -> bool:
    """Whether a ``TypeDecorator`` in ``kind`` has code of the app's for the values it reads."""
    return any(isinstance(each, TypeDecorator) and _reads(each) for each in types_within(kind))


def _reads(kind: TypeDecorator[object]) -> bool:
    return type(kind).process_result_value is not TypeDecorator.process_result_value  # pyright: ignore[reportUnknownMemberType]


def _binds(kind: TypeDecorator[object]) -> bool:
    return type(kind).process_bind_param is not TypeDecorator.process_bind_param  # pyright: ignore[reportUnknownMemberType]


def is_of_the_app(kind: TypeEngine[object]) -> bool:
    """Whether a type is a class of the app's, whose Python changes a value on its way."""
    return not type(kind).__module__.startswith('sqlalchemy.')
