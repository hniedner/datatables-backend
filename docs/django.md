# A DataTables server-side view in Django

`DjangoTable` answers a DataTable from a Django model. Each request is answered from the QuerySet the view passes, so
the app's managers, filters and permission checks decide which rows the table shows. The table pages, searches,
orders and counts those rows by the library's SQL rules, on Django's own database connection. The view reads the
request, hands it to `parse_request`, and answers with what `fetch_sync` returns. This page is the whole view.
[A route without FastAPI](usage.md#a-route-without-fastapi) describes the same steps for any framework.

`Member` below is a model of your app, in an app listed in `INSTALLED_APPS`, with the fields `email`, `joined` and
`is_active`; import it as you import any model (`from members.models import Member`). The view needs no setting
beyond the `DATABASES` Django already uses and no middleware of its own; a POST still needs Django's CSRF token
under its default middleware (the CSRF item below). It answers anybody who can reach it: put your app's sign-in on it, as `login_required`, and filter
the QuerySet by the user.

```python
import json
from typing import Any

from django.http import HttpRequest, HttpResponse, JsonResponse, QueryDict
from django.views.decorators.http import require_http_methods

from datatables_backend import Column, DTParams, DTResponse, MalformedRequestError, parse_request
from datatables_backend.django import DjangoTable

users = DjangoTable(Member, [Column('id'), Column('email'), Column('joined')])
MALFORMED = 'The table request is malformed: send it as a JSON object or as a form.'


def answer(params: DTParams) -> DTResponse:
    """The rows the request asks for, out of those the view lets it see."""
    return users.fetch_sync(params, Member.objects.filter(is_active=True))


@require_http_methods(['GET', 'POST'])
def users_table_view(request: HttpRequest) -> HttpResponse:
    try:
        params = parse_request(request_data(request))
    except MalformedRequestError as exc:  # not a request the library can read: its message names no value
        detail: dict[str, Any] = {'message': str(exc), 'event': exc.event}
        if exc.parameter is not None:  # the request parameter the message names
            detail['parameter'] = exc.parameter
        if exc.draw is not None:  # the request's own draw, when that part could be read
            detail['draw'] = exc.draw
        return JsonResponse({'detail': detail}, status=422)
    except RecursionError:  # a JSON body nested too deep to decode
        return JsonResponse({'detail': {'message': MALFORMED, 'event': MalformedRequestError.event}}, status=422)
    return HttpResponse(answer(params).model_dump_json(), content_type='application/json')


def request_data(request: HttpRequest) -> dict[str, Any] | QueryDict:
    """The body when there is one, else the query string. A body that is a JSON object is read as JSON whatever its
    Content-Type, since DataTables' `submitAs: 'json'` keeps the form's; any other body is the form Django parsed."""
    if not request.body.strip():
        return request.GET
    try:
        data = json.loads(request.body)
    except ValueError:  # not JSON: a form
        data = None
    return data if isinstance(data, dict) else request.POST
```

A form that is posted as `multipart/form-data` fails in this view with Django's `RawPostDataException` where the CSRF
middleware has read it before. DataTables posts `application/x-www-form-urlencoded`, which works; keep that for a request
of your own.

`json.loads` keeps the last value of a key that a JSON body holds twice, where the FastAPI dependency answers 422.
DataTables never sends one.

Install the extra (`pip install 'datatables-backend[django]'`, Django 5.2 or later), route the view in `urls.py` as any other, for
example `path('users/table', users_table_view)`, and point a DataTable at it as the
[README's quickstart](../README.md#quickstart) does.

- **The columns.** A column's `field`, or its name, is a field of the model or a path across forward relations
  (`Column('author', field='author__name')`). An expression goes into `annotations`, under the name a column reads:
  `DjangoTable(Book, [Column('title'), Column('title_len')], annotations={'title_len': Length('title')})`. The
  column's type comes from the model field or the annotation's output field. Everything else a column declares works
  as on `SQLTable` ([the usage guide](usage.md)), and so do the table's options (`unique_key`, `row_hooks`,
  `total_cache`, `options_cache`, `max_filtered_count` and the others).
- **Search by meaning.** On PostgreSQL with pgvector, `vector_search=VectorSearch('embedding', 1536)` names the
  vector field as a column's `field` names its own (a field, a forward path or an annotation), and `fetch_sync(...,
  query_vector=...)` ranks the rows by it, as on `SQLTable`; on any other database a query vector raises
  `SchemaError` (`SQLTable` runs the search on several of them). Leave `max_exact_rows` unset where requests are filtered, the
  QuerySet's own `filter()` and its manager's included: above 10,000 matching rows a filtered request then takes the filter's rows
  among the 1,000 nearest of the model's table, or every matching one, and a page is not filled with wrong rows
  ([the entry](databases.md#a-filter-far-from-the-query-can-fill-the-page-with-wrong-rows)). Under a forward path, an
  annotation, a `distinct()` QuerySet, an aggregate in the table's `annotations`, a `nearest_child_filter`, or without an index over the whole table, every matching row is
  measured, up to 500,000. A QuerySet whose SQL joins another table by an inner join (a column across a foreign key that is not
  null, a multi-table subclass) and one whose vector is across a relation count as filtered without a `filter()` too; `max_exact_rows=10_000`
  has the index answer every request above it.
  pgvector's `VectorField` works as it is: the
  vector is read by the draw only, never as a value. Under an aggregating annotation or a `distinct()` QuerySet the draw sorts
  every row ([Databases](databases.md#under-an-aggregating-annotation-or-distinct-djangotables-draw-sorts-every-row)).
  `check_vector_search_sync(queryset)` (`await check_vector_search(queryset)` from async code) checks the declaration on
  the QuerySet's database as `SQLTable`'s check does ([the usage
  guide](usage.md#rows-found-by-meaning-the-table-runs-the-search)); a field of the model itself is looked up in its
  table, and a forward path, an annotation or a `db_table` that names a schema (`'reports"."document'`) leaves the
  column's type and index unchecked (one WARNING). Run it in a deploy step or a management command, not in
  `AppConfig.ready()`: Django warns against queries while the apps load, since `ready()` runs before every management
  command. `documents.check_vector_search_sync(Document.objects.all())` raises for what breaks a request and returns
  False after a WARNING for what costs speed.
- **Chunks, several vectors per row.** When a `Chunk` model holds the vectors, with `document = ForeignKey(Document,
  related_name='chunks')`, name them by the path across that reverse foreign key, as a QuerySet filter names it (the
  `related_query_name`, else the `related_name`, else the model's name, `chunk`): `vector_search=VectorSearch(
  'chunks__embedding', 1536)`. A document's distance is that of its nearest chunk, and the rules of a chunk table on
  `SQLTable` hold ([the usage guide](usage.md#over-a-child-table-of-chunks), PRD-D26): `max_exact_rows` counts the
  chunks with a vector, and `check_vector_search_sync` checks the chunk table's column and index. The path is exactly
  the reverse foreign key and a vector field of the chunk model's own table; a many-to-many, a `GenericRelation`, a
  foreign key to another column than the primary key or to the model itself, an inherited vector field, a hop before
  or after it, or a `unique_key` other than the primary key raises `SchemaError` when the table is built, naming the
  part and the shape that works.
- **The distance in the rows.** `VectorSearch(..., distance_column='distance')` gives every row that field, its
  distance under a query vector and `None` without one, over the model's own vector field or its chunks, as on
  `SQLTable` ([the usage guide](usage.md#the-distance-and-the-nearest-chunk-in-the-rows)).
- **The nearest chunk in the rows.** Beside chunks, `nearest_child_columns=[Column('chunk_text', field='chunks__text'),
  Column('chunk_id', field='chunks__id')]` shows fields of each row's nearest chunk, named by the same path, `None`
  without a query vector or a usable chunk; `row_hooks` see them after the distance. The chunks are read from the model's table, so a
  default manager that hides some does not hide them here: say it in `nearest_child_filter`. They are shown, never searched or
  ordered by. Of two chunks at one distance the one of the lower primary key is shown: `ChildVectors`'s `unique_key`
  has no counterpart on Django. A field Django converts in Python (a `JSONField`, a custom field with
  `from_db_value`) or of a type the table does not read (`GenericIPAddressField`, `FileField`, `DurationField`)
  raises `SchemaError` when the table is built: show the chunk's key and load the rest in the view, as does a chunk
  model whose primary key is several columns. `nearest_child_filter=Q(hidden=False)`, a fixed filter of the chunk
  model, keeps the chunks a row is ranked by and the chunk it shows alike, so a hidden chunk never ranks a row nor is
  shown; a row whose usable chunks it all removes takes no part in the nearest rows.
- **Words in the chunks.** `full_text_search=FullTextSearch(by_chunk_words), child_text='chunks'` ranks a query text
  by the chunks' own fields, a reverse foreign key or a many-to-many named as a QuerySet filter names it: a row scores
  as its best-matching chunk ([the usage guide](usage.md#over-a-child-tables-texts-on-django)). The chunks are those
  the chunk model's default manager gives, on the request QuerySet's database, without its `Meta.ordering`: a manager
  that hides deleted chunks hides them from the ranking. The ranking is the same for every request; what must differ
  per request has to follow from the row's own visibility, which the QuerySet decides, as no request narrows the
  chunks. Without `child_text`, a pair that reads across a many-valued relation raises `SchemaError`.
- **The QuerySet.** Pass a QuerySet of the table's model, as the view would list it: filtered, through a manager,
  with `select_related` or `defer` if you like. The table selects the declared columns itself and pages, orders and
  counts the rows, so pass the QuerySet whole: not sliced, not combined (`union`) and not `values()`. A QuerySet that
  joins over a many-valued relation (`filter(tags__name='x')`) gives a row once for each related row; add
  `.distinct()`, or filter by the keys: `filter(pk__in=Tag.objects.filter(name='x').values('book'))`, whose `values()` names the field that leads to this model
  (without it the tags' own keys are compared). An `Exists()` does the same only where it compares with
  the outer row, `Exists(Tag.objects.filter(book=OuterRef('pk'), name='x'))`; without `OuterRef` it holds for every row or for none, and nothing refuses it. A QuerySet grouped by an aggregate
  (`annotate(n=Count('tags')).filter(n__gt=0)`) gives each row once and is answered as it is, also where an annotation of
  its own makes the groups smaller (`annotate(tag=F('tags__name'), n=Count('tags'))` counts within each tag, as in Django). Its keys are read first, in a subquery. A filter on a window function joined by `|` to another fails in Django (`NotImplementedError`) where the table's `annotations` aggregate. The QuerySet only selects
  the rows: an aggregate in the table's `annotations` counts each row's own related values, whatever relation the
  QuerySet filters across, and a `distinct('author')` QuerySet (PostgreSQL's `DISTINCT ON`) answers the row its
  `order_by` picks. A window function in `annotations` beside a filter on another one numbers the rows before that filter, as Django does, so its numbers can have gaps. A model
  with a `CompositePrimaryKey` is refused: the table needs a key of one column. In both cases, and for `.distinct()` on such a join beside a window function, in a filter or in the
  table's `annotations`, the table reads the model's rows whose keys the QuerySet selects (`pk__in`): there, other than beside a filter on a window function alone, a window function in the table's `annotations` counts the selected rows alone, without gaps, and an annotation there cannot refer to one the
  model's manager adds: write that one out in `annotations` too. SQL text in `annotations`
  (`RawSQL`) may name the columns of the model's own table alone: which relation another table's name means there depends on the joins of each request's QuerySet.
- **The connection.** Every statement runs through Django's own cursor on the QuerySet's database (`using()`
  included). Inside `transaction.atomic()` a fetch sees the block's writes, a database error reaches the app as
  Django's `DatabaseError`, and Django's query log (`connection.queries` under `DEBUG`, which `TestCase.assertNumQueries`
  reads) and `connection.execute_wrapper` see the statements. The table never commits, rolls back or closes Django's connection.
- **Async views.** `await users.fetch(params, queryset)` runs `fetch_sync` in a worker thread, as Django runs its ORM
  from async code. A `total_cache` must then be a `TotalStore` (such as `TotalCache`); an `AsyncTotalStore` is refused
  when the table is built.
- **What Django's request gives, and what `parse_request` takes.** `request.POST` holds the pairs of a form body
  (Django parses it only when the Content-Type is a form's), `request.GET` the pairs of the query string, and
  `request.body` the raw body, which the view decodes as JSON itself. `parse_request` takes each of them as it is: a
  dict, or anything with a `getlist` method such as Django's `QueryDict`.
- **CSRF.** Django's CSRF middleware refuses a POST without the token. Send it with DataTables' `ajax.headers`
  (`headers: { 'X-CSRFToken': csrftoken }`), as
  [Django's guide to CSRF with AJAX](https://docs.djangoproject.com/en/stable/howto/csrf/#using-csrf-protection-with-ajax)
  shows.
- **The answer.** A user's mistake (`invalid_filter` and the other codes) is a 200 with `error` and `errorCode`, as with
  the FastAPI dependency; only a request the library cannot read is a 422, with the message, its event, the parameter it
  names and the request's `draw` in `{"detail": {...}}`. Put nothing else of the request into the 422: its message
  names at most a parameter, never a value. `model_dump_json()` writes a date as ISO 8601 text (`2026-12-08`).
- **Size.** Django refuses a form or query string of more than `DATA_UPLOAD_MAX_NUMBER_FIELDS` fields (1,000 by
  default) with a 400, where the FastAPI dependency answers 422 beyond 32,768, and a body over
  `DATA_UPLOAD_MAX_MEMORY_SIZE` (2.5 MB by default) with a 400 too. DataTables posts 14 fields a column with
  ColumnControl and 6 without, so 1,000 refuses a table of about 70 such columns: set it to 32,768, the values a
  request may hold (PRD-P22).
- **Other failures.** A failure that is not the user's (a lost connection, a missing table) raises out of `fetch_sync`;
  [A failure that is not the user's](usage.md#a-failure-that-is-not-the-users) says how to answer it to the page too.

## What the table refuses

Each refusal raises `SchemaError` (`TypeError` where noted), with the fix in its message: when the table is built for a
mistake in its declaration, and when a request is answered for one in the QuerySet or the database.

- When the table is built:
  - a column path that is unknown, or that crosses a many-valued relation (`tags__name`): show such values through
    `RowHooks`, or an aggregate in `annotations`;
  - a field or annotation whose values Django converts in Python (a `JSONField`, a custom or encrypted field with
    `from_db_value`): the table's SQL does not run the converter, so annotate the field with a `Cast` to a plain type,
    or shape the value in `RowHooks`;
  - a foreign key to a field with a `from_db_value` (a model's key, or the field that `to_field` names) is not refused in 2.8. **It shows the key as it is
    stored, not as your field makes it,** so an app that hides its ids shows them there, and the table logs the WARNING
    `datatables_stored_key` when it is built. [What to do](#a-foreign-key-to-a-key-that-django-converts). The next
    minor release refuses it;
  - a field type the table has no SQL type for (`DurationField`, `BinaryField`): annotate it with a `Cast`;
  - an annotation across a many-valued relation that does not aggregate it (`F('tags__name')`, also inside an
    expression or beside an aggregate), which repeats rows even with `.distinct()`: aggregate it (`Count`, `Max`,
    `StringAgg`, but no `ArrayAgg`, whose list is no type the table reads) or select one value with a `Subquery`;
  - an `AsyncTotalStore` (`TypeError`).
- When a request is answered:
  - an argument that is no QuerySet (`TypeError`), or a QuerySet of another model;
  - a sliced, combined or `values()` QuerySet, and one that joins over a many-valued relation without `.distinct()`;
  - on MariaDB, a QuerySet that filters on an aggregate and has a window function too: MariaDB 12.3 can leave that filter out, in Django alone too. Filter by the keys, `pk__in=[row.pk for row in counted]`;
  - a QuerySet with SQL text or an aggregate whose own `annotate()` or `extra(select=...)` names a column `col1`, `col2` and so on, as Django does itself: give it another name;
  - a database other than SQLite, PostgreSQL, MySQL and MariaDB: answer the table from SQLAlchemy as below.

### A foreign key to a key that Django converts

A model may keep `7` as its key and show `h7919`, by a key field with a `from_db_value`. `Column('owner')` over a
foreign key to it shows the 7, and a client can filter and sort by it. If your app hides the stored key, leave the
column out, or shape it and close it to searches and sorts:

```python
orders = DjangoTable(
    Order,
    [Column('id'), Column('owner_key', searchable=False, orderable=False)],
    annotations={'owner_key': Cast('owner', BigIntegerField())},
    row_hooks=RowHooks(shape=lambda row: {**row, 'owner_key': hidden(row['owner_key'])}),
)
```

Cast to the plain type that the key is stored as. `hidden` stands for your field's own conversion: it is given the
stored value, and `None` where the foreign key is empty. A column of `nearest_child_columns` takes no annotation and
no search or sort: shape it in `RowHooks`, or leave it out. If the stored key may be seen, as a ULID kept as text, the
`Cast` alone says so: `Column('owner_key')` beside the annotation shows it, filters and sorts by it, and logs nothing.

## Limits

- **The databases.** SQLite, PostgreSQL (through psycopg 3 or psycopg2, whichever Django uses), and MySQL and MariaDB
  (through mysqlclient, the driver of Django's MySQL backend), on Django 5.2 and later. Django's Oracle backend and
  third-party ones are refused.
- **Values as the database holds them.** Rows skip Django's converters (`from_db_value`), which is why such fields are
  refused. On SQLite, MySQL and MariaDB a datetime comes back naive, in UTC, as `SQLTable` gives it, where the ORM
  gives it aware; on PostgreSQL it is aware when `USE_TZ` is true. A database with a `TIME_ZONE` of its own in
  `DATABASES` is another matter on SQLite, MySQL and MariaDB: Django stores the times of that zone there, so the table
  shows them and reads a searched day in that zone, not in UTC.
- **A QuerySet with an `order_by()` over a many-valued relation** is refused, as one that repeats rows, once Django has run it or written its SQL (`list(rows)`, `str(rows.query)`): pass `rows.order_by()`, as the request orders the rows.
- **The primary key breaks ties.** Every order ends on the model's primary key, or on `unique_key`. A model whose
  primary key is not unique in its rows (over a view) needs `managed = False` in its `Meta` and a `unique_key` that
  names stored columns of the view, whose values together are unique. Such a table
  tells its rows apart by both keys, also where the QuerySet groups or holds SQL text, and in a full-text search, which
  needs a `unique_key` of one column. **Nothing checks what you declare:** where two rows of the view share both keys,
  such a QuerySet can bring back the one that it leaves out, without an error, and a row with `NULL` in either key is
  missing from it.
- **A computed `unique_key` of an unmanaged model,** as an annotation by `Max('tags__id')` or `RowNumber()`, **and a
  proxy of an unmanaged model with a `unique_key`** raise `SchemaError` for a QuerySet whose rows the table reads a second
  time: one that groups, one that holds SQL text, one with `distinct('code')` (PostgreSQL), and one that is `distinct()`
  over a many-valued relation where it filters on a window function or the table's annotations have one or aggregate. Give the view a stored column (an annotation by
  a plain `F()` counts as one if it names a field, not another annotation), build the table on the model of the view
  itself, or leave `unique_key` out where the primary key is unique. A full-text search beside a computed key goes by
  the primary key alone, so it finds each row that shares it.
- **One database for each request.** A database router is asked once in a request, and all its queries go to the
  database that it names.
- **The caches.** A `cache_namespace` names one database for each alias, so two aliases share nothing. While an `execute_wrapper` is on the connection nothing is kept in a cache, as it may add a condition to each statement. A shared `TotalCache` or `OptionsCache` tells two databases apart by the alias's settings (its
  engine, host, port, name, user and options; never its password). Processes share under a `cache_namespace` while its `OPTIONS` hold plain settings, as `sslmode`, `charset` or `isolation_level`; with another, as an `init_command`, which may hold a secret, and with a database in memory each process keeps its own. Where the same settings see other rows from one request to the next (a
  schema search path or row-level-security variables set per request), put that into the `cache_namespace`, as
  [the usage guide](usage.md#a-shared-total-cache) says. Without a `cache_namespace` nothing is kept.

## Answering from SQLAlchemy instead

A table on a database `DjangoTable` does not answer from, or one Django does not model, is answered by `SQLTable`
over SQLAlchemy, on the database Django uses or any other. Keep the view above and replace `users` and `answer`; the rows the QuerySet left out are now the `base_filter`'s:

```python
from sqlalchemy.orm import Session

from datatables_backend.sqlalchemy import SQLTable

users = SQLTable(
    users_table,
    [Column('id'), Column('email'), Column('joined')],
    base_filter=users_table.c.is_active == True,
)


def answer(params: DTParams) -> DTResponse:
    with Session(engine) as session:
        return users.fetch_sync(params, session)
```

`users_table` is a SQLAlchemy `Table` and `engine` a SQLAlchemy `Engine`. For a table Django created, SQLAlchemy can
read the table's columns from the database (`Table('app_user', MetaData(), autoload_with=engine)`); give the engine
the database Django's `DATABASES` setting names. Such a table reads its own connection, not Django's, so it does not
see the writes of an open `atomic()` block.

`tests/test_recipes.py` runs the view with Django's test client on SQLite, through `DjangoTable` and through
`SQLTable`.
