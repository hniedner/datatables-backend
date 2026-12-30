"""The limits' invariant on Django (PRD-J1, PRD-F31, PRD-C15, PRD-C19): `DjangoTable` answers a request over the QuerySet
a view passes, whatever limits it, exactly as over all rows of a store that holds the QuerySet's alone.

Which rows a QuerySet has is asked of Django's ORM itself, which runs the QuerySet as the view would; the others are
then deleted in a transaction that is rolled back. The second table has the same columns and annotations, so an
aggregate, a window function and a subquery of the table count over the allowed rows alone in both. A QuerySet that gives a row twice is refused (PRD-J1) and is then passed with
``.distinct()``, as the message says. The rows are the reference property's, as books: `s` is the title, `t` the
author's name, `n` the pages, `d` the day of publication, `b` whether it is in print and `m` the price.
"""

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st
import pytest

from datatables_backend import Column
from datatables_backend import OptionsCache
from datatables_backend import SchemaError
from datatables_backend import TotalCache

from .conftest import DJANGO_VENDOR
from .conftest import server_examples
from .limit_kinds import EACH_PART
from .limit_kinds import Asked
from .limit_kinds import Limit
from .limit_kinds import LimitKind
from .limit_kinds import Reached
from .limit_kinds import Row
from .limit_kinds import ask
from .limit_kinds import asked
from .limit_kinds import limits
from .limit_kinds import names_of
from .limit_kinds import spread
from .limit_kinds import with_likes
from .limit_kinds import written
from .test_django import app
from .test_django import atomic
from .test_django import django_table
from .test_django import recreate_tables

# -- the store ---

FIELDS = {'s': 'title', 't': 'author__name', 'n': 'pages', 'd': 'published', 'b': 'in_print', 'm': 'price'}
AUTHORS = ['ann', 'Bob', '100% red']
TAGS = ['red', 'blue', 'x']


@pytest.fixture(scope='module')
def library(django_configured: None) -> None:
    """The app's tables with three authors, two of them with a profile, three tags and two shelves, and no book."""
    models = app()
    recreate_tables('default')
    for key, name in enumerate(AUTHORS, 1):
        models.Author.objects.create(id=key, name=name)
    for key, city in ((1, 'Oslo'), (2, 'Cork')):
        models.Profile.objects.create(author_id=key, city=city)
    for key, name in enumerate(TAGS, 1):
        models.Tag.objects.create(id=key, name=name)
    for key in (1, 2):
        models.Shelf.objects.create(id=key, name=f'shelf {key}')


def filled(rows: list[Row], seeds: list[int]) -> None:
    """The books of ``rows`` and their likes, each with what one number of ``seeds`` says belongs to it: an author or
    none, tags, places on shelves and notes."""
    from django.contrib.contenttypes.models import ContentType

    models = app()
    numbered = [(row, seeds[place % len(seeds)] + 5 * place) for place, row in enumerate(with_likes(rows))]
    kind = ContentType.objects.get_for_model(models.Book)
    with atomic():
        for each in (models.Note, models.Placement, models.Book.tags.through, models.Book):
            each.objects.all().delete()
        models.Book.objects.bulk_create([_book(models.Book, row, seed) for row, seed in numbered])
        models.Book.tags.through.objects.bulk_create(
            models.Book.tags.through(book_id=row['id'], tag_id=tag)
            for row, seed in numbered
            for tag in (1, 2, 3)
            if seed // tag % 2
        )
        models.Placement.objects.bulk_create(
            models.Placement(book_id=row['id'], shelf_id=1 + place % 2, position=(seed + place) % 4)
            for row, seed in numbered
            for place in range(seed % 4)
        )
        models.Note.objects.bulk_create(
            models.Note(text=f'note {(seed + place) % 3}', content_type=kind, object_id=row['id'])
            for row, seed in numbered
            for place in range(seed // 2 % 3)
        )


def _book(model: Any, row: Row, seed: int) -> Any:
    """``row`` as a book. The reference property's largest numbers do not fit the model's fields."""
    pages, price = row['n'], row['m']
    return model(
        id=row['id'],
        title=row['s'] or '',
        author_id=(1, 2, 3, None)[seed % 4],
        pages=pages if pages is None else min(pages, 2**31 - 1),
        published=row['d'],
        in_print=row['b'],
        price=price if price is None else min(price, Decimal('99999999.99')),
        code='kept' if seed % 5 < 3 else None,
    )


# -- the limits ---


def orm() -> Any:
    """Django's expressions; importable at any time, and typed as anything, since Django ships no stubs."""
    from django.db import models

    return models


def _q(**conditions: Any) -> LimitKind:
    return LimitKind(lambda _: orm().Q(**conditions))


def _exists(related: str, **conditions: Any) -> Any:
    m = orm()
    return m.Q(m.Exists(getattr(app(), related).objects.filter(book=m.OuterRef('pk'), **conditions)))


def _same_author(**conditions: Any) -> Any:
    """The books whose author has a book under ``conditions``: a subquery over the books inside one over the authors."""
    m, models = orm(), app()
    books = models.Book.objects.filter(author=m.OuterRef('pk'), **conditions)
    return m.Q(m.Exists(models.Author.objects.filter(m.Exists(books), pk=m.OuterRef('author'))))


def _raw(sql: str, *params: Any) -> Any:
    from django.db.models.expressions import RawSQL

    return RawSQL(sql, params)  # noqa: S611  # the tests' own SQL


def _function(name: str, *args: Any) -> Any:
    from django.db.models import functions

    return getattr(functions, name)(*args)


def _lookup(name: str, *args: Any) -> Any:
    from django.db.models import lookups

    return orm().Q(getattr(lookups, name)(*args))


#: The conditions of a filter: each is one `Q`, and `limits` joins them with `&`, `|` and `~`
CONDITIONS = {
    'a boolean': _q(in_print=True),
    'a number': _q(pages__gt=5),
    'no number': _q(pages__isnull=True),
    'a list': _q(pages__in=[7, 17]),
    'text': _q(title__icontains='re'),
    'a percent sign': _q(author__name__contains='%'),
    'two fields': LimitKind(lambda _: orm().Q(pages__lt=orm().F('id') * 2)),
    'a function': LimitKind(lambda _: _lookup('Exact', _function('Lower', 'title'), 'red')),
    'an author': _q(author__name='ann'),
    'no author': _q(author__isnull=True),
    'a profile': _q(author__profile__city='Oslo'),
    'no profile': _q(author__profile__isnull=True),
    'authors': LimitKind(lambda _: orm().Q(author__in=app().Author.objects.filter(name__startswith='B'))),
    # across a many-valued relation, which can give a book twice
    'a tag': _q(tags__name='red'),
    'a tag of two': _q(tags__name__in=['red', 'blue']),
    'a place': _q(placement__position=1),
    'a shelf': _q(shelves__name='shelf 2'),
    'a note': _q(notes__text='note 1'),
    'a book of the same tag': _q(tags__book__pages=7),
    'an author with a book': _q(author__book__pages=0),
    # by a subquery
    'keys of nothing': _q(pk__in=[]),
    'keys of none()': LimitKind(lambda _: orm().Q(pk__in=app().Book.objects.none())),
    'keys of a relation': LimitKind(lambda _: orm().Q(pk__in=app().Tag.objects.filter(name='x').values('book'))),
    'keys of the first books': LimitKind(lambda _: orm().Q(pk__in=app().Book.objects.order_by('-pk')[:5])),
    'exists': LimitKind(lambda _: _exists('Tag', name='blue')),
    'exists in a place': LimitKind(lambda _: _exists('Placement', shelf__name='shelf 1')),
    'exists in exists': LimitKind(lambda _: _same_author(pages=7)),
    # SQL text
    'a raw subquery': LimitKind(
        lambda _: orm().Q(pk__in=_raw('SELECT book_id FROM dtb_test_dj_placement WHERE position = %s OR position = 3', 0))
    ),
    'a raw value': LimitKind(lambda _: _lookup('LessThan', _raw('dtb_test_dj_book.id %% %s', 5), 3)),
}  # fmt: skip
if DJANGO_VENDOR == 'sqlite':  # where the test can make a function that says who asks
    CONDITIONS['who asks'] = LimitKind(lambda _: _lookup('GreaterThan', orm().F('author'), _raw('asking()')))
JOINS: dict[str, Callable[..., Any]] = {
    'and': lambda one, other: one & other,
    'or': lambda one, other: one | other,
    'not': lambda one: ~one,
}


def _window(rows: Any) -> Any:
    from django.db.models.functions import RowNumber

    m = orm()
    place = m.Window(RowNumber(), partition_by=[m.F('author')], order_by=[m.F('pages').desc(), m.F('pk').asc()])
    return rows.annotate(place=place).filter(place__lte=2)


def _first_tag(rows: Any) -> Any:
    m = orm()
    tags = app().Tag.objects.filter(book=m.OuterRef('pk')).order_by('name').values('name')[:1]
    return rows.annotate(first_tag=m.Subquery(tags)).filter(first_tag='blue')


def _case(rows: Any) -> Any:
    m = orm()
    group = m.Case(m.When(author__name='ann', then=m.Value('100%')), default=m.Value('%s'))
    return rows.annotate(group=group).filter(group='%s')


def _relation(rows: Any) -> Any:
    m = orm()
    ours = m.FilteredRelation('author', condition=m.Q(author__name__startswith='B'))
    return rows.annotate(ours=ours).filter(ours__isnull=False)


_OPEN = 'dtb_test_dj_book.pages = %s OR dtb_test_dj_book.id < 4'
#: What else a view does to a QuerySet, some of it a limit that no `Q` states
STEPS: dict[str, Callable[[Any], Any]] = {
    'extra': lambda rows: rows.extra(where=[_OPEN], params=[7]),  # noqa: S610  # the tests' own SQL
    'extra beside a join': lambda rows: rows.filter(tags__name__isnull=False).extra(
        where=['dtb_test_dj_tag.name = %s'], params=['red']),
    'extra with a column': lambda rows: rows.extra(select={'one': 'dtb_test_dj_book.id + %s'}, select_params=[1]),
    'raw beside a join': lambda rows: rows.filter(tags__name__isnull=False).annotate(
        tag=_raw('dtb_test_dj_tag.name')).filter(tag='blue'),
    'a window': _window,
    'a count': lambda rows: rows.annotate(tagged=orm().Count('tags', distinct=True)).filter(tagged__gte=2),
    'a sum': lambda rows: rows.annotate(places=orm().Sum('placement__position')).exclude(places__gt=2),
    'a subquery': _first_tag,
    'a case': _case,
    'a relation': _relation,
    'two tags': lambda rows: rows.filter(tags__name='red').filter(tags__name='blue'),
    'not a tag': lambda rows: rows.exclude(tags__name='x'),
    'distinct': lambda rows: rows.distinct(),
    'an order': lambda rows: rows.order_by('author__name', '-title'),
    'joined authors': lambda rows: rows.select_related('author__profile'),
    'pages later': lambda rows: rows.defer('pages'),
}  # fmt: skip

# -- the table's own annotations ---


def _annotated(kind: str) -> Any:
    from django.db.models.functions import RowNumber

    m = orm()
    return {
        'a length': lambda: _function('Length', 'title'),
        'a count of tags': lambda: m.Count('tags'),
        'a count of names': lambda: m.Count('tags__name'),
        'a place in the rows': lambda: m.Window(RowNumber(), order_by=m.F('pk').asc()),
        'a first note': lambda: m.Subquery(
            app().Placement.objects.filter(book=m.OuterRef('pk')).order_by('-position', 'pk').values('position')[:1]
        ),
    }[kind]()


ANNOTATIONS = ['a length', 'a count of tags', 'a count of names', 'a place in the rows', 'a first note']

# -- a case ---


@dataclass(frozen=True)
class Shown:
    """One view's QuerySet: the model or its proxy, a filter, and what else the view does, in that order."""

    limit: Limit | None = None
    steps: tuple[str, ...] = ()
    manager: str = 'objects'

    @property
    def kinds(self) -> list[str]:
        return [*names_of(self.limit), *self.steps, *(() if self.manager == 'objects' else (self.manager,))]


@dataclass(frozen=True)
class Case:
    """A request to one table by two views, who share its caches."""

    asked: Asked
    seeds: list[int]
    model: str
    annotation: str | None
    views: tuple[Shown, Shown]


def _no_text(step: str) -> bool:
    return 'beside a join' not in step


SHOWN = st.builds(
    Shown,
    limits(CONDITIONS),
    # those that name a table in SQL text first: Django names a table's second join otherwise
    st.lists(spread(list(STEPS)), max_size=2, unique=True).map(lambda steps: tuple(sorted(steps, key=_no_text))),
    spread(['objects', 'objects', 'objects', 'in_print_books']),
)


@st.composite
def limited(draw: st.DrawFn) -> Case:
    views = (draw(SHOWN), draw(SHOWN))
    # Django numbers the rows before a filter on another window function, and so does the table (docs/django.md)
    windowed = any('a window' in view.steps for view in views)
    annotation = draw(spread([None, *(name for name in ANNOTATIONS if not windowed or name != 'a place in the rows')]))
    seeds = draw(st.lists(st.integers(0, 119), min_size=1, max_size=5))
    return Case(draw(asked()), seeds, draw(spread(['Book', 'TitledBook'])), annotation, views)


def columns_of(given: Case) -> list[Column]:
    columns = given.asked.columns(lambda name: FIELDS.get(name, name))
    return columns if given.annotation is None else [*columns, Column('extra', orderable=False, searchable=False)]


def queryset(given: Case, view: Shown) -> Any:
    model = getattr(app(), given.model)
    rows = getattr(model, view.manager).all()
    if view.limit is not None:
        rows = rows.filter(written(view.limit, CONDITIONS, JOINS, None))
    for step in view.steps:
        rows = STEPS[step](rows)
    return rows


# -- the property ---

ASKS = [0]


def table_of(given: Case, **caches: Any) -> Any:
    annotations = {} if given.annotation is None else {'extra': _annotated(given.annotation)}
    return django_table(
        getattr(app(), given.model),
        columns_of(given),
        annotations=annotations,
        max_filtered_count=given.asked.bound,
        searchbuilder_options=True,
        **caches,
    )


def sent(table: Any, given: Case, rows: Any) -> dict[str, Any]:
    listing = {} if given.asked.ranked is None else {'ranked': given.asked.ranked}
    return table.fetch_sync(given.asked.params, rows, cache_namespace='app', **listing).to_dict()


def answered(table: Any, given: Case, view: Shown, reached: Reached) -> tuple[dict[str, Any], list[int]]:
    """The answer over the view's QuerySet, and the keys the ORM reads from it."""
    rows = queryset(given, view)
    keys = [book.pk for book in rows]
    try:
        return sent(table, given, rows), sorted(set(keys))
    except SchemaError as refused:
        assert '.distinct()' in str(refused), refused
        reached.see('refused for what may repeat a row' + (', and does' if len(set(keys)) < len(keys) else ''))
        return sent(table, given, rows.distinct()), sorted(set(keys))


def alone(plain: Any, given: Case, keys: list[int]) -> dict[str, Any]:
    """What the table answers over every row of a store that holds the books of ``keys`` alone."""
    from django.db import transaction

    model = getattr(app(), given.model)
    with atomic():
        app().Book.objects.exclude(pk__in=keys).delete()
        expected = sent(plain, given, model.objects.all())
        transaction.set_rollback(True)
    return expected


def check(given: Case, reached: Reached) -> None:
    from django.db import connection

    connection.ensure_connection()
    if DJANGO_VENDOR == 'sqlite':
        connection.connection.create_function('asking', 0, lambda: ASKS[0])
    filled(given.asked.rows, given.seeds)
    table = table_of(given, total_cache=TotalCache(600), options_cache=OptionsCache(600))
    plain = table_of(given)
    for asks, view in ((0, given.views[0]), (1, given.views[1]), (0, given.views[0])):
        ASKS[0] = asks
        answer, keys = answered(table, given, view, reached)
        expected = alone(plain, given, keys)
        assert answer == expected, f'{view}, asked by {asks}'
        if answer.get('error') is None and len(keys) < 2 * len(given.asked.rows):
            reached.see('answered with rows left out', *_changed_by(given, view, answer, keys))


def _changed_by(given: Case, view: Shown, answer: dict[str, Any], keys: list[int]) -> Iterator[str]:
    if keys:
        yield from sorted({f'limit: {name}' for name in view.kinds})
        yield f'table: {given.annotation}'
        yield f'model: {given.model}'
    if answer.get('searchPanes'):
        yield 'asked: panes'
    if 0 < answer['recordsFiltered'] < answer['recordsTotal']:
        yield 'asked: a filter'
    if given.asked.ranked:
        yield 'asked: ranked'


#: The kinds that show no book, or that hold every one
KEEP_NONE = {'keys of nothing', 'keys of none()'}
CHANGED_BY = [*(f'limit: {name}' for name in [*CONDITIONS, *STEPS, 'in_print_books'] if name not in KEEP_NONE),
              *(f'table: {name}' for name in [None, *ANNOTATIONS]), 'model: Book', 'model: TitledBook',
              'asked: panes', 'asked: a filter', 'asked: ranked']  # fmt: skip


def pinned(cases: Iterable[Case]) -> Callable[[Callable[..., None]], Callable[..., None]]:
    def decorate(test: Callable[..., None]) -> Callable[..., None]:
        for each in reversed(list(cases)):
            test = example(each)(test)
        return test

    return decorate


SEEDS = [1, 22, 40, 58, 83]
_LISTS = {'searchPanes_options': {'viewCount': True, 'viewTotal': True}, 'searchPanes': {'b': ['true']}}
SEARCHED = ask('id', 's', 't', 'n', 'b', search={'value': 're'}, **_LISTS)
UNFILTERED = ask('id', 's', 't', 'n', 'b')
#: The faults of 2.8.2, each a case of the property
FAULTS = [
    Case(UNFILTERED, SEEDS, 'Book', 'a count of names', (Shown(None, (step, 'distinct')), Shown('a number', (step,))))
    for step in ('extra beside a join', 'raw beside a join')
]
if DJANGO_VENDOR == 'sqlite':
    FAULTS.append(Case(SEARCHED, SEEDS, 'Book', None, (Shown('who asks'), Shown('who asks'))))


def each_kind() -> Iterator[Case]:
    """Each kind of limit once, over each annotation of the table in turn, so that none waits for a draw."""
    tables = [None, *ANNOTATIONS]
    shown = [*(Shown(name) for name in CONDITIONS), *(Shown('a boolean', (name,)) for name in STEPS)]
    for turn, view in enumerate([*shown, Shown(manager='in_print_books')]):
        other = Shown(('not', 'a number'), view.steps)
        model = ('Book', 'TitledBook')[turn % 2]
        yield Case(SEARCHED, SEEDS, model, tables[turn % len(tables)], (view, other))
        yield Case(UNFILTERED, [turn, 7 * turn + 3], model, None, (view, other))
    for part in EACH_PART:
        yield Case(part, SEEDS, 'Book', None, (Shown('a boolean'), Shown(('not', 'a tag'))))


def test_a_table_answers_over_a_queryset_as_over_a_store_of_its_rows_alone(library: None):
    """PRD-J1, PRD-F31, PRD-C15, PRD-C19: the invariant of the module's docstring for filters across every relation,
    subqueries, SQL text, windows, aggregates and managers, under a table that annotates each kind of value, through
    caches two views share. Catches a condition whose SQL text reads the table's own join, an aggregate or a window of
    the table that counts over other rows than the view's, and a total or a list of one user shown to another."""
    reached = Reached()

    @server_examples(300)
    @given(limited())
    @pinned([*FAULTS, *each_kind()])
    def holds(case: Case) -> None:
        check(case, reached)

    holds()
    assert reached.lacks(CHANGED_BY) == []
    assert reached.lacks(['answered with rows left out'], least=100) == []
