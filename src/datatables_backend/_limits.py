"""The limits an app passes to a table of documents (PRD-F31): what may stand for "no limit", and what may not."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast


def document_limit(limit: object, argument: str) -> dict[str, object] | None:
    """``limit``, the app's ``argument``, as a document of its own; None where it is None or empty, which limit nothing.

    Raises:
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
    return cast('dict[str, object]', _copied(cast('object', limit))) or None


def _copied(part: object) -> object:
    """``part`` with mappings and lists of its own, so that a list the app fills or a mapping it changes while a request
    waits, or after the table is built, changes no limit. A value is kept as it is."""
    if isinstance(part, Mapping):
        return {name: _copied(each) for name, each in cast('Mapping[str, object]', part).items()}
    if isinstance(part, list | tuple):
        return [_copied(each) for each in cast('list[object]', cast('object', part))]
    return part
