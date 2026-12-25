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
    from sqlalchemy.sql.cache_key import CacheKey


def values_sent(compiled: Compiled, key: CacheKey | None) -> dict[str, object]:
    """What the database is sent for each value of a statement kept as ``compiled``, by its name as SQLAlchemy has it
    before it escapes one for the driver: what its type makes now of the value in ``key``, this request's statement, as
    the Python of a type of the app's may read who asks. SQLAlchemy 2.1 keeps a value that ``.params()`` gives on the
    statement and hands it over with the key; 2.0's key has none.

    Raises:
        KeyError: a value is not found, so that nobody takes the others for all of them.
    """
    given = cast('Mapping[str, object] | None', getattr(key, 'params', None))
    listed = None if key is None else key.bindparams
    values = cast(
        'Mapping[str, object]', compiled.construct_params(given, extracted_parameters=listed, escape_names=False)
    )
    binds = cast('Mapping[BindParameter[object], str]', getattr(compiled, 'bind_names', {}))
    return {
        # the bind itself has no exact text, so nothing is kept
        name: bind if _is_written_by_the_app(bind) else sent_as(bind, values[name], compiled.dialect)
        for bind, name in binds.items()
    }


def sent_as(bind: BindParameter[object], value: object, dialect: Dialect) -> object:
    """What the database is sent for ``value`` by the type of ``bind``."""
    if not bind.expanding:
        return _processed(bind.type, value, dialect)
    listed = cast('Sequence[Sequence[object]]', value or ())
    kinds = cast('Sequence[TypeEngine[object]] | None', getattr(bind.type, 'types', None))
    return [_row(kinds, each, dialect) if kinds else _processed(bind.type, each, dialect) for each in listed]


def _is_written_by_the_app(bind: BindParameter[object]) -> bool:
    """Whether a type of the app's writes the value into the SQL itself, as its Python likes (``literal_execute``)."""
    return bind.literal_execute and any(map(is_of_the_app, types_within(bind.type)))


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
