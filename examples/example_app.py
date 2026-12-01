"""A FastAPI application on SQLite that answers the same table, with invented data, to a page per DataTables major
(3 and 2) and extension: ColumnControl, SearchPanes and SearchBuilder.

Run it from the repository root (the uvicorn here is an overlay: it adds nothing to pyproject.toml or the lockfile):

    uv sync
    uv run --with uvicorn uvicorn example_app:app --app-dir examples

then open http://127.0.0.1:8000/, which links the six pages. Each loads DataTables and its extensions (and, for
DataTables 2, jQuery) from a CDN, so it needs the network.
Nothing in `examples/` ships in the wheel or the sdist.
"""

from collections.abc import AsyncGenerator
from collections.abc import AsyncIterator
from collections.abc import Awaitable
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import date
from datetime import timedelta
from pathlib import Path
from typing import Annotated
from typing import Any

from fastapi import Depends
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from sqlalchemy import Column as SQLColumn
from sqlalchemy import Date
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from datatables_backend import Column
from datatables_backend.fastapi import DATATABLES_OPENAPI_REQUEST
from datatables_backend.fastapi import DATATABLES_OPENAPI_RESPONSES
from datatables_backend.fastapi import DataTablesParams
from datatables_backend.sqlalchemy import SQLTable

ADJECTIVES = ('amber', 'brisk', 'calm', 'dusty', 'eager', 'fuzzy', 'gentle', 'hollow', 'ivory', 'jolly')
NOUNS = ('kite', 'lamp', 'mug', 'net', 'oar', 'pail', 'quilt', 'rope', 'sled', 'tent', 'urn', 'vase')
COLOURS = ('red', 'green', 'blue', 'yellow')  # none is part of another, so a column search for one finds only it

# 120 rows, each label unique: an adjective and a noun. The size repeats, so sorting by it has ties.
SEED: list[dict[str, Any]] = [
    {
        'id': number + 1,
        'label': f'{ADJECTIVES[number % 10]} {NOUNS[number // 10]}',
        'colour': COLOURS[number % 4],
        'size': (number * 37) % 100 + 1,
        'added': date(2026, 1, 1) + timedelta(days=(number * 11) % 300),
        'status': 'closed' if number % 3 == 0 else 'open',
    }
    for number in range(120)
]

metadata = MetaData()
items_table = Table(
    'items',
    metadata,
    SQLColumn('id', Integer, primary_key=True),
    SQLColumn('label', String),
    SQLColumn('colour', String),
    SQLColumn('size', Integer),
    SQLColumn('added', Date),
    SQLColumn('status', String),
)
# An in-memory database: one connection, shared, so every request sees the rows the lifespan wrote
engine = create_async_engine('sqlite+aiosqlite://', poolclass=StaticPool)


def declared(*listed: str) -> list[Column]:
    """The table's six columns, the `listed` ones `options=True`: each answer then lists their values for the
    extensions. The types come from the SQL columns; a name is the table's column and the page's `data`."""
    return [Column(name, options=name in listed) for name in ('id', 'label', 'colour', 'size', 'added', 'status')]


# The ColumnControl pages list nothing from the data: their status list has static options
items = SQLTable(items_table, declared())
# The SearchPanes pages show a pane for colour and one for status, built from the lists each answer carries
panes_items = SQLTable(items_table, declared('colour', 'status'))
# The SearchBuilder pages offer colour, size, added and status: each but the date (which SearchBuilder picks from a
# calendar) is listed, so `=` shows a select of its values (`searchbuilder_options=True`) instead of a text box
builder_items = SQLTable(items_table, declared('colour', 'size', 'status'), searchbuilder_options=True)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
        await connection.execute(items_table.insert(), SEED)
    yield
    await engine.dispose()


async def session() -> AsyncIterator[AsyncSession]:
    async with AsyncSession(engine) as opened:
        yield opened


SessionDep = Annotated[AsyncSession, Depends(session)]
app = FastAPI(lifespan=lifespan)


def static_page(name: str) -> str:
    return Path(__file__).with_name(name).read_text(encoding='utf-8')


# One page per extension and tested DataTables major, each a fixed file (no file name is built from the request)
PAGES = {
    '/': 'index.html',
    '/dt3/': 'dt3.html',
    '/dt2/': 'dt2.html',
    '/dt3/panes/': 'dt3_panes.html',
    '/dt2/panes/': 'dt2_panes.html',
    '/dt3/builder/': 'dt3_builder.html',
    '/dt2/builder/': 'dt2_builder.html',
}


def static_route(name: str) -> Callable[[], Awaitable[str]]:
    async def page() -> str:
        return static_page(name)

    return page


for path, name in PAGES.items():
    app.add_api_route(path, static_route(name), response_class=HTMLResponse)


# The page with ColumnControl (dt3.html, dt2.html) posts here
@app.post('/items/table', responses=DATATABLES_OPENAPI_RESPONSES, openapi_extra=DATATABLES_OPENAPI_REQUEST)
async def items_table_route(params: DataTablesParams, opened: SessionDep) -> dict[str, Any]:
    return (await items.fetch(params, opened)).to_dict()


@app.post('/items/panes', responses=DATATABLES_OPENAPI_RESPONSES, openapi_extra=DATATABLES_OPENAPI_REQUEST)
async def items_panes_route(params: DataTablesParams, opened: SessionDep) -> dict[str, Any]:
    return (await panes_items.fetch(params, opened)).to_dict()


@app.post('/items/builder', responses=DATATABLES_OPENAPI_RESPONSES, openapi_extra=DATATABLES_OPENAPI_REQUEST)
async def items_builder_route(params: DataTablesParams, opened: SessionDep) -> dict[str, Any]:
    return (await builder_items.fetch(params, opened)).to_dict()
