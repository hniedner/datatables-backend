"""The limits an app passes to a table of documents (PRD-F31): what may stand for "no limit", and what may not."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING
from typing import cast

from .protocol import SchemaError

if TYPE_CHECKING:
    from collections.abc import Callable


def document_limit(limit: object, argument: str) -> dict[str, object] | None:
    """``limit``, the app's ``argument``, as a document of its own; None where it is None, which limits nothing.

    Raises:
        SchemaError: ``limit`` is an empty mapping, which reads as a limit that somebody forgot to fill.
        TypeError: ``limit`` is anything else, such as the ``''`` or ``False`` of ``user.tenant and {...}``, which
            would show every document if it were taken for no limit.
    """
    if limit is None:
        return None
    if not isinstance(limit, Mapping):
        raise TypeError(
            f'{argument} is a {type(limit).__name__}: pass a mapping that limits the documents, or None for no limit. '
            'An expression such as `user.tenant and {...}` gives its first part where that is empty or false, and None '
            '(no limit) for a user whose tenant is None: write what such a user sees with an if.'
        )
    if not limit:
        raise asks_for_nothing(argument)
    return cast('dict[str, object]', _copied(cast('object', limit)))


def asks_for_nothing(argument: str) -> SchemaError:
    return SchemaError(
        f'{argument} holds no condition, or an empty one as a part of its $or or should, so every document would be '
        'shown. Leave an empty part out. Pass None for a user who may see every document, and for one who may see '
        'none write what matches none.'
    )


def copied(limit: dict[str, object] | None) -> dict[str, object] | None:
    """A table's own limit for one request: what a client's hook changes in a body it sends stays in that request."""
    return cast('dict[str, object] | None', _copied(limit))


def _copied(part: object) -> object:
    """``part`` with mappings and lists of its own, so that a list the app fills or a mapping it changes while a request
    waits, or after the table is built, changes no limit. A query object of a client's own library, as
    ``Q('term', owner=7)``, is read as the mapping its ``to_dict`` gives; any other value is kept as it is."""
    if isinstance(part, Mapping):
        return {name: _copied(each) for name, each in cast('Mapping[str, object]', part).items()}
    if isinstance(part, list | tuple):
        return [_copied(each) for each in cast('list[object]', cast('object', part))]
    return _written(part)


def _written(value: object) -> object:
    """``value``, or the mapping a query object of opensearch-py or elasticsearch writes: known by the class that both
    make theirs of, as a value of the app's own may have a ``to_dict`` that means something else."""
    if not any(each.__name__ == 'DslBase' for each in type(value).__mro__):
        return value
    return _copied(cast('Callable[[], object]', getattr(value, 'to_dict'))())  # noqa: B009 - typed nowhere
