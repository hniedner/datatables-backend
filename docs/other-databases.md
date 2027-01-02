# A database the library does not list

[The README's table](../README.md#backends) lists the databases this project tests. If yours is not in it, there are
two routes today:

- [It has a SQLAlchemy dialect](#it-has-a-sqlalchemy-dialect): use `SQLTable`, and check the answers yourself.
- [It has none](#it-has-none): answer the request from your own queries, with this library reading the request and
  writing the answer. You write most of the rest.

**Missing your database?** Tell us in [issue #737](https://github.com/hniedner/datatables-backend/issues/737) which one it
is and what you would use it for. We add a database when somebody needs it, not before. There is no interface for an
adapter of your own yet, for the same reason.

## It has a SQLAlchemy dialect

Install the dialect and declare the table as on any other database (`cities_table` is your own SQLAlchemy `Table`).
`SQLTable` has no list of permitted dialects:

```python
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from datatables_backend import Column, parse_request
from datatables_backend.sqlalchemy import SQLTable

engine = create_engine(DATABASE_URL)  # the URL your dialect documents
cities = SQLTable(cities_table, [Column('id'), Column('name'), Column('people')])


def cities_answer(request):
    with Session(engine) as session:
        return cities.fetch_sync(parse_request(request), session).to_dict()
```

The first answer logs one WARNING, `datatables_untested_backend`, with the dialect's and the driver's name
([its text, and how to silence it](usage.md#an-untested-database-or-driver)). It means two things: this project has
never run your database, and where the library writes special SQL for a database it knows, yours gets a general form.
It does not mean that something is wrong. But a general form can fail, or answer differently without an error, and the
warning cannot tell you which.

A search by meaning (`query_vector`) is not available: it raises `SchemaError` on a dialect the library has no SQL for.

### What can differ

| Rule | What the library sends to a dialect it does not list | What can go wrong |
|---|---|---|
| NULL is the lowest value | `NULLS FIRST` or `NULLS LAST` in the order of every column that can hold NULL | A database without these words refuses the order |
| Text matches in any case | An exact match: `lower()` on both sides. A search: what the dialect writes for SQLAlchemy's `ilike()`, by default `lower()` on both sides of a `LIKE` | Letters beyond ASCII match only if the database changes their case; SQLite does not |
| `%`, `_` and `[` are ordinary characters | Each with a `\` before it, and `ESCAPE '\'` | A database that reads `\` as an escape inside a text constant refuses every search, unless its dialect doubles it. One that allows no escape before `[` refuses only a search that holds a `[` |
| A number is found as the table shows it | `CAST(... AS VARCHAR)`, as the dialect writes it | The database's own spelling: `12.50` can be `12.5`, `17` can be `17.0` |
| A date is found as `YYYY-MM-DD` | `CAST(... AS VARCHAR(10))` | Another spelling of a date finds nothing. If the length is not enforced, a search also matches the time of day |
| A time with a time zone belongs to its UTC day | The column as it is | A search reads the day in the session's time zone, so near midnight it finds the day before or after. Set the session to UTC |

These are not only possibilities. With chDB 4.6.0 (ClickHouse inside the Python process) and its dialect chdb-sqlalchemy
0.2.1, tried by hand on 2026-12-23, the order, the pages, the exact matches and the comparisons of numbers and dates
were right, and every text search raised a syntax error at `ESCAPE '\'`, the search box included. With shillelagh
1.4.6, whose dialect runs on SQLite, the answers were SQLite's but for one: a search for `23:59` found a row by its time.

### Check your database

This script asks for each rule once, on a small table of its own, and prints what your database answers otherwise. It
creates the table `dtb_check` and drops it again; it stops if a table of that name exists. It needs a driver that is
not async. Run it with the session settings of your app, its time zone above all. If your dialect fails on the column
`zoned`, as chdb-sqlalchemy does, delete it from `rows` and from `NAMES`, and ignore the last check.

```python
"""python check_database.py URL"""

from datetime import UTC, date, datetime
from decimal import Decimal
import sys

import sqlalchemy as sa

from datatables_backend import Column, parse_request
from datatables_backend.sqlalchemy import SQLTable

rows = sa.Table(
    'dtb_check',
    sa.MetaData(),
    sa.Column('id', sa.Integer, primary_key=True, autoincrement=False),
    sa.Column('name', sa.String(20)),
    sa.Column('amount', sa.Numeric(10, 2)),
    sa.Column('day', sa.Date),
    sa.Column('seen', sa.DateTime),
    sa.Column('zoned', sa.DateTime(timezone=True)),
)
NAMES = ['id', 'name', 'amount', 'day', 'seen', 'zoned']
LATE, EARLY = datetime(2022, 6, 15, 23, 30, tzinfo=UTC), datetime(2022, 6, 15, 0, 30, tzinfo=UTC)
ROWS = [
    (1, 'Ann', Decimal('12.50'), date(2024, 3, 5), datetime(2024, 3, 5, 23, 59), LATE),
    (2, 'Äpfel', Decimal('7.25'), date(2024, 3, 6), datetime(2024, 3, 6, 0, 0), EARLY),
    (3, None, None, None, None, None),
    (4, '50% [a]', Decimal('-1.75'), date(2023, 1, 1), datetime(2023, 1, 1, 8, 0), None),
]


def search(text):
    return {'search': {'value': text}}


def order(name, direction):
    return {'order': [{'column': NAMES.index(name), 'dir': direction}]}


def condition(name, operator, value):
    return {'searchBuilder': {'criteria': [{'origData': name, 'condition': operator, 'value': [value]}]}}


CHECKS = {  # the rule: the request, and the ids that answer it
    'NULL comes first ascending': (order('amount', 'asc'), [3, 4, 2, 1]),
    'NULL comes last descending': (order('amount', 'desc'), [1, 2, 4, 3]),
    'a page is cut from the order': ({'start': 1, 'length': 2}, [2, 3]),
    'a search ignores case': (search('ANN'), [1]),
    'a search ignores case beyond ASCII': (search('äpfel'), [2]),
    'an exact match ignores case': (condition('name', '=', 'ANN'), [1]),
    'a % is searched as itself': (search('%'), [4]),
    'a [ is searched as itself': (search('['), [4]),
    'a decimal is found by its digits': (search('7.25'), [2]),
    'a decimal is found with its last zero': (search('12.50'), [1]),
    'a day is found by its text': (search('2024-03'), [1, 2]),
    'a time of day is not searched': (search('23:59'), []),
    'a time belongs to its day': (condition('seen', '=', '2024-03-05'), [1]),
    'a day is the UTC day': (search('2022-06-15'), [1, 2]),
}


def differences(engine):
    """Each rule the database does not keep, with what it answered."""
    table = SQLTable(rows, [Column(name) for name in NAMES])
    columns = [{'data': name} for name in NAMES]
    found = {}
    rows.create(engine)  # raises if the table exists
    try:
        with engine.begin() as connection:
            for row in ROWS:
                connection.execute(rows.insert().values(dict(zip(NAMES, row))))
        for rule, (request, expected) in CHECKS.items():
            try:
                with engine.connect() as connection:
                    answer = table.fetch_sync(parse_request({'columns': columns, **request}), connection)
                ids = [row['id'] for row in answer.data]
            except Exception as error:  # the database refused the statement
                ids = f'{type(error).__name__}: {error}'.splitlines()[0]
            if ids != expected:
                found[rule] = ids
    finally:
        try:
            rows.drop(engine)
        except Exception as error:  # the report is still worth having
            print(f'drop dtb_check yourself: {type(error).__name__}')
    return found


if __name__ == '__main__':
    for rule, answer in differences(sa.create_engine(sys.argv[1])).items():
        print(f'{rule}: {answer}')
```

SQLite prints two lines, although it is a supported database: its `lower()` changes ASCII letters only, and it stores
12.50 as 12.5. [What each database does on its own](databases.md) has such facts for the listed ones. So a line is not
always a fault. Decide whether your users can live with it:

- **An error** means that every request of that kind fails. The SQL comes from the dialect, so look for a newer version
  of it or report it there.
- **Other rows** mean that the database compares or spells values in its own way.
- In both cases `Column(..., searchable=False)` keeps every filter away from a column, and `orderable=False` every
  order. A request that asks for one all the same is refused with `invalid_filter`.

The script asks one question for each rule. The project's own tests ask far more. To run them, clone
[the repository](https://github.com/hniedner/datatables-backend), create an **empty** database called `dtb_test` (the
tests drop and create tables in it, and refuse another name), and pass both a sync and an async URL:

```sh
uv sync
uv pip install YOUR-DIALECT
export DTB_SQL_URL='yourdb+driver://user:password@host/dtb_test'
export DTB_SQL_ASYNC_URL='yourdb+asyncdriver://user:password@host/dtb_test'
export DTB_SQL_DIALECT='yourdb'  # the `dialect` the warning names
uv run --no-sync pytest tests/test_sql.py tests/test_sql_paging.py tests/test_sql_search.py tests/test_sql_ranked.py tests/test_sql_whole_numbers.py
```

- Without an async driver, leave `DTB_SQL_ASYNC_URL` out and add the dialect's name to `SYNC_ONLY` in
  `tests/conftest.py`.
- Some tests fail on any database that is not listed, because they hold what a listed one does. SQLite under a name
  the library does not know failed 16 of about 1,750 tests (2026-12-23), one of them the test that the driver is a
  supported one. Read each failure; the test's docstring says which rule it holds.
- Leave `tests/test_reference_properties.py` out: it stops at once on a database it has no description of.

When you have checked your database, [silence the warning](usage.md#an-untested-database-or-driver).

## It has none

`parse_request` reads what DataTables sends, and `DTResponse` writes what it expects. Neither needs a database. This is
a whole answer from a Python list, for the search box, the order and the pages:

```python
from typing import Any

from datatables_backend import DTColumn, DTParams, DTResponse, Search, parse_request

CITIES = [
    {'id': 1, 'name': 'Oslo', 'people': 717_710},
    {'id': 2, 'name': 'Lima', 'people': 10_092_000},
    {'id': 3, 'name': 'Bergen', 'people': None},
    {'id': 4, 'name': 'Porto', 'people': 231_800},
]
COLUMNS = ('id', 'name', 'people')


def cities_answer(request: Any) -> dict[str, Any]:
    params = parse_request(request)  # raises MalformedRequestError: answer it with a 422
    names = [column.name if column.name in COLUMNS else column.data for column in params.columns]
    order = [
        (names[entry.column], entry.dir == 'desc')
        for entry in params.order
        if names[entry.column] in COLUMNS or not only_shown(params.columns[entry.column])
    ]
    searched = [name for name, column in zip(names, params.columns) if column.searchable and name in COLUMNS]
    text = params.search.value.strip().casefold()
    if asks_for_more(params) or any(name not in COLUMNS for name, _ in order) or (text and not searched):
        refusal = 'This table answers the search box, the order and the pages only.'
        return DTResponse(draw=params.draw, error=refusal, errorCode='invalid_filter').to_dict()
    found = [row for row in CITIES if not text or any(text in shown(row[name]) for name in searched)]
    for name, descending in reversed(order):  # the first entry decides, so it sorts last; None is the lowest value
        found.sort(key=lambda row: (row[name] is not None, row[name]), reverse=descending)
    end = None if params.length == -1 else params.start + params.length  # -1: all rows
    return DTResponse(
        draw=params.draw, recordsTotal=len(CITIES), recordsFiltered=len(found), data=found[params.start : end]
    ).to_dict()


def shown(value: Any) -> str:
    return '' if value is None else str(value).casefold()


def only_shown(column: DTColumn) -> bool:
    """A column of buttons, say: DataTables sends its default order on the first column, whatever that column is."""
    return not column.orderable or column.key in ('', 'function')


def asks_for_more(params: DTParams) -> bool:
    """Whether the request holds anything this table does not read, such as a column's own search."""
    plain, paging = {'data', 'name', 'searchable', 'orderable'}, {'draw', 'start', 'length'}
    read = DTParams(
        columns=[DTColumn(**column.model_dump(include=plain)) for column in params.columns],
        order=params.order,
        search=Search(value=params.search.value),
    )
    return params.model_dump(exclude=paging) != read.model_dump(exclude=paging)
```

Keep `asks_for_more`, or something like it. A filter that is read and not applied shows the user wrong rows with no
error. It refuses more than it must: a page with SearchBuilder, SearchPanes or ColumnControl can be refused even while
the user has set no filter there.

To use a real database, replace the three steps on `CITIES` by its queries: the rows of one page, the number of rows
that match, and the number of all rows. Pass values as parameters, never as part of the query's text, and take names
only from `COLUMNS`.

**What a table class of this library does, and this does not:**

- The search box's grammar: several words in any order, `"a phrase"`, `!word`. Here the text is one piece.
- A search in one column, lists of values in a column, fixed and grouped searches.
- SearchBuilder's and ColumnControl's conditions and SearchPanes' selections, for text, numbers, dates and booleans.
- The other [error codes](rules.md#errors) and their order: a value that is too long, a control character, a number or
  a date that cannot be read, and which mistake is reported when a request holds several.
- The limits: the number of words and conditions a request may hold, and the most rows for `length` -1.
- A unique key that breaks ties, in the direction of the order, so that rows with equal values keep their place from
  page to page. The list above has a fixed order of its own; a database query has none.
- Option lists for SearchPanes, ColumnControl and SearchBuilder, with their counts.
- Caches for the total and the lists, and a bound on the filtered count.
- A filter per user (`scope`), a list of ranked keys, row hooks, and a search by meaning.

That is most of the library, and the work grows with every DataTables extension your page uses.
[What the server decides](rules.md) is the list of rules to follow if you want the same answers. If the data can also
be read through a listed database, use that one instead.

Both routes run as written in `tests/test_other_databases.py`: the first on SQLite under a dialect name the library
does not know, the second beside an `SQLTable` over the same rows.
