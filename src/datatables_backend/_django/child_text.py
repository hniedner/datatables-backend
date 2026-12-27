"""The child texts of ``DjangoTable`` (PRD-F50, #678): ``child_text`` names one many-valued relation of the model, a
reverse foreign key or a many-to-many, and the full-text ranking's pair is over the related model's own fields, so a
row scores as its best-matching related row, as ``SQLTable``'s ``ChildText`` scores it."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import cast

from django.core.exceptions import FieldDoesNotExist
from django.core.exceptions import FieldError
from django.db.models import BooleanField
from django.db.models import Expression
from django.db.models import ExpressionWrapper
from django.db.models import F
from django.db.models import Field
from django.db.models import ForeignObject
from django.db.models import ForeignObjectRel
from django.db.models import ManyToManyField
from django.db.models import Model
from django.db.models import QuerySet

from ..protocol import SchemaError
from .declaration import check_child_key
from .declaration import other_key
from .declaration import shares_key
from .source import KEY
from .source import REFUSED
from .source import TEXT_MATCH
from .source import TEXT_SCORE
from .source import DjangoQuery
from .source import selectable

if TYPE_CHECKING:
    from sqlalchemy import FromClause

    from ..columns import Column

#: The shape of a child text, which each refusal of another names
_SHAPE = (
    'name one reverse foreign key or many-to-many of the model, as a QuerySet filter names it, such as '
    "child_text='chunks', and rank by the related model's own fields"
)


def matched_rows(rows: QuerySet[Model], selected: Mapping[str, object]) -> QuerySet[Model]:
    """``rows`` with the app's match and score among what is ``selected``.

    Raises:
        FieldError: they name an unknown field.
        TypeError: Django refuses a value in them, which is the user's text: no message shows it.
    """
    try:
        return cast('QuerySet[Model]', cast('object', rows.values(**selected)))
    except FieldError:  # Django's message would show the name, which may be the text, and every field of the model
        raise FieldError(
            f"full_text_search's query names a field that {rows.model.__name__} does not have: check each F() and Q() "
            'of it, and give the text as a value, never as a name.'
        ) from None
    except REFUSED as error:
        raise TypeError(
            f"full_text_search's query gave a condition that Django refuses with {type(error).__name__} for this text: "
            'build it so that it takes every text a user can type.'
        ) from None


@dataclass(frozen=True)
class ChildTexts:
    """The related rows of ``child_text``: their model, and the path from it to the row's primary key."""

    name: str
    related: type[Model]
    back: str

    def texts(self, alias: str, pair: tuple[object, object]) -> FromClause:
        """The related rows' match and score, ``pair``, each beside the key of its row, as the related model's default
        manager selects them on Django's database ``alias``, without its order: a row with several related rows comes
        once for each, and ``SQLTable``'s ``ChildText`` keeps its best.

        Raises:
            SchemaError: the pair reads no field of the related model, or aggregates.
        """
        match, score = pair
        wrapped = ExpressionWrapper(cast('Expression', match), output_field=BooleanField())
        rows = self.related._default_manager.db_manager(alias).all().order_by()
        try:
            values = matched_rows(rows, {KEY: F(f'{self.back}__pk'), TEXT_MATCH: wrapped, TEXT_SCORE: score})
        except FieldError:  # Django's message would show the pair's expressions, whose values hold the text
            raise SchemaError(
                f"full_text_search's query reads no field of {self.related.__name__} beside "
                f'child_text={self.name!r}: {_SHAPE}.'
            ) from None
        query = cast('DjangoQuery', cast('object', values.query))
        if any(getattr(query.annotations[name], 'contains_aggregate', False) for name in (TEXT_MATCH, TEXT_SCORE)):
            raise SchemaError(
                f"full_text_search's query aggregates beside child_text={self.name!r}, and the table keeps each row's "
                "best related row itself: return the related row's own match and score, such as "
                "(Q(search_vector=query), SearchRank(F('search_vector'), query))."
            )
        return selectable(values, name='dtb_text', binds='dtb_t')


def child_texts(
    model: type[Model],
    declared: tuple[object, object],
    columns: Sequence[Column],
    keyed: tuple[str | Sequence[str] | None, Mapping[str, Field[object, object]]],
) -> ChildTexts | None:
    """The related rows ``declared``'s ``child_text`` names beside its ``full_text_search``, None for no
    ``child_text``, beside the table's ``unique_key`` and the annotations' fields, ``keyed``.

    Raises:
        TypeError: ``child_text`` is no ``str``, or it is declared without ``full_text_search``.
        SchemaError: it names no reverse foreign key or many-to-many of the model, or the key is refused beside it.
    """
    child_text, full_text_search = declared
    if child_text is None:
        return None
    if not isinstance(child_text, str):
        raise TypeError(
            f"child_text must be a str, not {type(child_text).__name__}: pass child_text='chunks', the name of the "
            'relation as a QuerySet filter names it.'
        )
    if full_text_search is None:
        raise TypeError(
            'child_text names the related rows whose texts full_text_search ranks, and full_text_search is not set: '
            "pass full_text_search=FullTextSearch(query) with its pair over the related model's own fields."
        )
    related, back = _relation(model, child_text)
    unique_key, annotated = keyed
    check_child_key(model, columns, unique_key, annotated, f'child_text names {child_text!r}')
    return ChildTexts(child_text, related, back)


def _relation(model: type[Model], name: str) -> tuple[type[Model], str]:
    """The model ``name`` reaches and the path from it back to ``model``.

    Raises:
        SchemaError: ``name`` is a path, no field, no many-valued relation, a GenericRelation, or a relation of a parent
            whose key ``model`` does not share.
    """
    field = _named(model, name)
    found = _not_a_child(field) if '__' not in name else 'a path of several hops'
    if found is not None:
        raise SchemaError(f'child_text names {name!r}, which is {found} of {model.__name__}: {_SHAPE}.')
    held = cast('Field[object, object] | ForeignObjectRel', field)
    # an inherited relation holds the parent's key; the rows are joined to their related rows on ``model``'s own
    owner = cast('type[Model]', held.model)
    if not shares_key(model, owner):
        raise SchemaError(f'child_text names {name!r}, which is {other_key(model, owner)}.')
    return cast('type[Model]', held.related_model), _back(held)


def _named(model: type[Model], name: str) -> object:
    """The field ``name`` of ``model``, None for none."""
    try:
        return model._meta.get_field(name)
    except FieldDoesNotExist:
        return None


def _not_a_child(field: object) -> str | None:
    """What ``field`` is when it is no relation a child text reads, else None."""
    if field is None:
        return 'no field'
    if not (getattr(field, 'one_to_many', False) or getattr(field, 'many_to_many', False)):
        return 'no many-valued relation'
    if isinstance(field, ForeignObject):
        return 'a GenericRelation, whose join would leave out its content type'
    return None


def _back(field: Field[object, object] | ForeignObjectRel) -> str:
    """The name the related model gives the relation back to the model: a reverse relation's field, or a forward
    many-to-many's query name."""
    if isinstance(field, ManyToManyField):
        return cast('Callable[[], str]', cast('object', field.related_query_name))()
    return cast('ForeignObjectRel', field).field.name
