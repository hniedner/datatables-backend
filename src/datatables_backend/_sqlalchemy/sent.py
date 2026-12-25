"""What the database is sent for the values of a statement (PRD-C15, PRD-F31)."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import cast

from sqlalchemy.types import TypeDecorator
from sqlalchemy.types import TypeEngine

from ..cache import exact_json
from .stored import types_within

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
    The type of each value stands beside them, and what a type of the app's makes of one now, as its Python may read who
    asks. None for the text where a value has no exact one."""
    state = cast('SQLCompiler', compiled).construct_expanded_state()
    given = cast('Mapping[str, object]', state.parameters)
    return state.statement, exact_json([state.positiontup, sorted(given.items()), _by_type(compiled)])


def _by_type(compiled: Compiled) -> list[object]:
    """The type of each value of ``compiled`` in their order, and of an app's type what it makes of the value."""
    binds = cast('Mapping[BindParameter[object], str]', getattr(compiled, 'bind_names', {}))
    values = cast('Mapping[str, object]', compiled.construct_params(escape_names=False))
    return [
        [type(bind.type).__qualname__, _made(bind, values[name], compiled.dialect)]
        if _is_the_apps(bind)
        else repr(bind.type)
        for bind, name in binds.items()
    ]


def _is_the_apps(bind: BindParameter[object]) -> bool:
    return any(map(is_of_the_app, types_within(bind.type)))


def _made(bind: BindParameter[object], value: object, dialect: Dialect) -> object:
    """What the app's type of ``bind`` makes of ``value``; the bind itself, which has no exact text, where the type
    writes it into the SQL as its Python likes (``literal_execute``)."""
    return bind if bind.literal_execute else sent_as(bind, value, dialect)


def sent_as(bind: BindParameter[object], value: object, dialect: Dialect) -> object:
    """What the database is sent for ``value`` by the type of ``bind``."""
    if not bind.expanding:
        return _processed(bind.type, value, dialect)
    listed = cast('Sequence[Sequence[object]]', value or ())
    kinds = cast('Sequence[TypeEngine[object]] | None', getattr(bind.type, 'types', None))
    return [_row(kinds, each, dialect) if kinds else _processed(bind.type, each, dialect) for each in listed]


def _row(kinds: Sequence[TypeEngine[object]], row: Sequence[object], dialect: Dialect) -> list[object]:
    return [_processed(kind, part, dialect) for kind, part in zip(kinds, row, strict=False)]


def _processed(kind: TypeEngine[object], value: object, dialect: Dialect) -> object:
    """``value`` as ``kind`` sends it. What SQLAlchemy's or a driver's own type makes of one is the same for everybody
    and may have no exact text (psycopg's ``Jsonb``): the value itself then stands for it, beside the type's name."""
    here = kind.dialect_impl(dialect)
    if isinstance(here, TypeDecorator) and type(here).bind_processor is TypeDecorator.bind_processor:  # pyright: ignore[reportUnknownMemberType]
        return _decorated(here, value, dialect)
    process = cast('Callable[[object], object] | None', here.bind_processor(dialect))
    sent = value if process is None else process(value)
    return sent if _is_told_by(sent, here) else [type(here).__name__, value]


def _is_told_by(sent: object, kind: TypeEngine[object]) -> bool:
    return exact_json([sent]) is not None or any(map(is_of_the_app, types_within(kind)))


def _decorated(kind: TypeDecorator[object], value: object, dialect: Dialect) -> object:
    own = type(kind).process_bind_param is not TypeDecorator.process_bind_param  # pyright: ignore[reportUnknownMemberType]
    held = cast('object', kind.process_bind_param(value, dialect)) if own else value
    return _processed(kind.load_dialect_impl(dialect), held, dialect)


def is_of_the_app(kind: TypeEngine[object]) -> bool:
    """Whether a type is a class of the app's, whose Python changes a value on its way."""
    return not type(kind).__module__.startswith('sqlalchemy.')
