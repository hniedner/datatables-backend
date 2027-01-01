"""What each value of a statement means at the place where SQLAlchemy writes it (PRD-F31)."""

from __future__ import annotations

from collections.abc import Mapping
from functools import cache
import sys
from typing import TYPE_CHECKING
from typing import cast
from typing import override

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

    from sqlalchemy import BindParameter
    from sqlalchemy.engine import Dialect
    from sqlalchemy.sql.base import ExecutableStatement
    from sqlalchemy.sql.compiler import SQLCompiler
    from sqlalchemy.sql.elements import ClauseElement
    from sqlalchemy.sql.selectable import CTE

    _Compiler = SQLCompiler
else:
    _Compiler = object

#: The values that ``.params()`` gives, by name
type Given = Mapping[str, object]
#: A value of the statement with what the ``.params()`` around it give
type Place = tuple[BindParameter[object], Given]
#: The ``.params()`` around a place, by their numbers in the order in which SQLAlchemy comes to them
type _Around = tuple[int, ...]
type _Found = tuple[BindParameter[object], _Around]


#: Where SQLAlchemy 2.1 keeps the values ``.params()`` gives a ``text()`` or a ``select()``, for the whole statement
_PARAMS = '_params'


class Places(_Compiler):
    """Beside a dialect's compiler: it notes each value as it is written, and each ``.params()``. SQLAlchemy 2.1 keeps
    what a ``.params()`` gives for the whole statement and not where it stands, and an element does not show all that is
    in it, as a relationship's join or a construct of the app's: only the writing comes to every one."""

    def __init__(self, dialect: Dialect, statement: ClauseElement) -> None:
        self._found: list[_Found] = []
        self._params: list[tuple[Given, _Around]] = []
        self._calls: list[FrameType] = []
        self._in_ctes: dict[str, list[_Found]] = {}
        super().__init__(dialect, statement)  # the dialect's compiler, which writes the statement here
        self._calls.clear()  # which refer to this object

    def places(self) -> list[Place]:
        """Each value at each of its places."""
        return [(bind, self._given_by(around)) for bind, around in self._found]

    def given(self) -> list[Given]:
        """What each ``.params()`` gives where it stands."""
        return [{**params, **_only(params, self._given_by(around))} for params, around in self._params]

    def _given_by(self, around: _Around) -> Given:
        """The outermost one's value counts, as in SQLAlchemy, so that a request's takes the place of a default."""
        given: dict[str, object] = {}
        for number in reversed(around):
            given.update(self._params[number][0])
        return given

    def _around(self) -> _Around:
        """The ``.params()`` whose own part is being written: the call that writes it has not ended."""
        calls = _calls() if self._calls else ()
        return tuple(number for number, call in enumerate(self._calls) if call in calls)

    @override
    def _add_to_params(self, item: ExecutableStatement) -> None:
        """SQLAlchemy 2.1 calls it for all that may have a ``.params()``, before it writes what is inside."""
        params = params_of(item)
        if params:
            self._params.append((params, self._around()))
            self._calls.append(sys._getframe(1))  # pyright: ignore[reportPrivateUsage]
        super()._add_to_params(item)

    @override
    def visit_bindparam(self, bindparam: BindParameter[object], *given: object, **options: object) -> str:
        self._found.append((bindparam, self._around()))
        write = cast('Callable[..., str]', super().visit_bindparam)
        return write(bindparam, *given, **options)

    @override
    def visit_cte(self, cte: CTE, *given: object, **options: object) -> str | None:
        """SQLAlchemy writes a CTE once, and it stands wherever it is named, also by an alias or a copy."""
        name, around, before = _name_of(cte), set(self._around()), len(self._found)
        written = super().visit_cte(cte, *given, **options)  # pyright: ignore[reportArgumentType]
        self._note_a_cte(name, around, self._found[before:])
        return written

    def _note_a_cte(self, name: str, around: set[int], found: list[_Found]) -> None:
        """``found``: the values written just now for the CTE; none where it was written before."""
        known = self._in_ctes.setdefault(name, [])
        known += [(bind, tuple(sorted({*within} - around))) for bind, within in found]
        if not found:
            self._found += [(bind, (*sorted(around), *within)) for bind, within in known]


def _name_of(cte: CTE) -> str:
    """The name SQLAlchemy writes the CTE under, which its aliases and copies share."""
    aliased = cast('CTE | None', getattr(cte, '_cte_alias', None))
    return cte.name if aliased is None else _name_of(aliased)


def _only(names: Given, given: Given) -> Given:
    return {name: given[name] for name in names.keys() & given.keys()}


def _calls() -> set[FrameType]:
    call: FrameType | None = sys._getframe(2)  # pyright: ignore[reportPrivateUsage]
    calls: set[FrameType] = set()
    while call is not None:
        calls.add(call)
        call = call.f_back
    return calls


def sees_params(dialect: Dialect) -> bool:
    """Whether SQLAlchemy calls what ``Places`` notes each ``.params()`` by: a private name, which it may change."""
    return hasattr(dialect.statement_compiler, '_add_to_params')


def params_of(element: object) -> Given:
    return cast('Given', getattr(element, _PARAMS, None) or {})


@cache
def _with_places_mixed_in(compiler: type[SQLCompiler]) -> type[Places]:
    return cast('type[Places]', type(f'Noting{compiler.__name__}', (Places, compiler), {}))


def with_places(statement: ClauseElement, dialect: Dialect) -> Places:
    """``statement`` compiled anew, with this request's values, and what its values mean."""
    return _with_places_mixed_in(dialect.statement_compiler)(dialect, statement)
