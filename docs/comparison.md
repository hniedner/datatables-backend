# Python servers for DataTables compared

datatables-backend beside the other Python projects that answer DataTables' server-side requests, one column per
project. Each cell about another project was read from that project's own documentation, package or source at the
version its "Last release" row names, on 2026-12-08. "not stated" means neither its documentation nor its code settles
the question. "no handling" means its code has nothing that reads that part of the request. A release's date is the
day it reached PyPI (UTC), or GitHub where the row says so.

datatables-backend is not affiliated with or endorsed by DataTables or SpryMedia.

## On SQLAlchemy

| | datatables-backend | [datatables-server][dts] (SpryMedia) | [sqlalchemy-datatables][sad] |
|---|---|---|---|
| Data source | SQLAlchemy 2 (Core tables, joins, subqueries), OpenSearch, Elasticsearch, MongoDB and Django models | SQLAlchemy 2 Core | a SQLAlchemy ORM `Query` (major not stated) |
| Async SQLAlchemy | yes (`AsyncSession`, `AsyncConnection`) | no: synchronous execution only | no: a synchronous `Query` only |
| OpenSearch or Elasticsearch | OpenSearch 2.19 and 3, Elasticsearch 8.19 and 9 (9.5.7 tested) | no | no |
| MongoDB | 8.0 and 9.0 through PyMongo, sync and async | no | no |
| SearchBuilder | yes | yes | no handling |
| SearchPanes | yes, with `cascadePanes` and `viewTotal` | yes (in the code; its manual does not name it) | no handling |
| ColumnControl | yes | yes | no handling |
| Editing (DataTables Editor) | no: read-only | yes (`Editor`; `DataTable` is its read-only form) | not stated; read-only in the code |
| A client reaches only the columns the server declares | yes, on every filter, sort and option list | to follow | yes |
| Last release | see [CHANGELOG.md](../CHANGELOG.md) | 3.0.0b1, 2026-07-13, its only release (beta); its repository's `master` says 3.1.2 | 2.0.1, 2019-03-26; last commit 2020-11-26 |
| Licence | MIT | MIT | MIT |

The cell that says "to follow" will be filled in at a later check.

## On the Django ORM

These answer from Django models, as datatables-backend's `DjangoTable` does: it answers from the QuerySet a view
passes, on Django's own connection, by the library's rules ([django.md](django.md)).

| | datatables-backend | [djangorestframework-datatables][drf] | [django-datatables-view][ddv] | [django-datatable-view][dtv] | [django-ajax-datatable][dad] |
|---|---|---|---|---|---|
| Data source | Django ORM: a QuerySet, on SQLite and PostgreSQL (psycopg 3) | Django ORM, through Django REST framework | Django ORM | Django ORM | Django ORM |
| Async | yes (`fetch`, in a worker thread, as Django runs its ORM) | no | no | no | no |
| OpenSearch or Elasticsearch | yes, through its own backend | no | no | no | no |
| MongoDB | yes, through its own backend | no | no | no | no |
| SearchBuilder, SearchPanes, ColumnControl | yes | no handling | no handling | no handling | no handling |
| Editing (DataTables Editor) | no: read-only | not stated; read-only in the code | not stated; read-only in the code | not stated (it edits single cells with x-editable) | not stated; read-only in the code |
| A client reaches only the columns the server declares | yes, on every filter, sort and option list | no: the client's `columns[i][name]` (or `[data]`) is used as an ORM lookup for search and order | no: the client's `columns[i][data]` names the field searched and the attribute path rendered | yes | yes |
| Last release | see [CHANGELOG.md](../CHANGELOG.md) | 0.7.2, 2024-06-14 | 1.20.0, 2022-04-05 | 2.1.6 on PyPI, 2021-05-28; 2.1.60 on GitHub, 2026-10-27 | 4.6.1, 2026-08-23 |
| Licence | MIT | MIT | MIT | Apache-2.0 | MIT |

Two more Django packages in use, [django-serverside-datatable][dsd] (2.1.0, 2023-03-24) and
[django-datatable][dd] (0.3.1, 2017-05-12), answer only the legacy protocol of DataTables 1.9 (`sEcho`, `aaData`).

## Which to choose

- **You need editing (DataTables Editor):** SpryMedia's `datatables-server`; datatables-backend is read-only.
- **Your data is in Django models:** datatables-backend's `DjangoTable` on SQLite or PostgreSQL through psycopg 3;
  on MySQL, MariaDB or Oracle, one of the Django packages, or datatables-backend's `SQLTable` over SQLAlchemy.
- **You need async SQLAlchemy, OpenSearch, Elasticsearch or MongoDB:** datatables-backend.
- **You need SearchBuilder, SearchPanes or ColumnControl on SQLAlchemy:** datatables-backend or datatables-server.

`sqlalchemy2-datatables` is this library's retired predecessor (0.7.0 is its last release);
[Coming from sqlalchemy2-datatables](usage.md#coming-from-sqlalchemy2-datatables) maps its API onto this one.

## Sources

Each project as read on 2026-12-08: the PyPI JSON API for releases and licences, GitHub (or Bitbucket) for the last
commit, and the source of the version named above for the code.

- datatables-server: the PyPI sdist 3.0.0b1 and [its manual](https://datatables.net/manual/server/python/); SpryMedia's
  repository [DataTables/Python](https://github.com/DataTables/Python) at `master` 8b05ec8.
- sqlalchemy-datatables: `master` e0af01f (the 2.0.1 sdist differs only in formatting): `setup.py`, `datatables.py`.
- djangorestframework-datatables: `master` 701fc29, whose `filters.py` is unchanged since 0.7.2.
- django-datatables-view: the PyPI sdist 1.20.0 (`base_datatable_view.py`, `CHANGELOG.md`).
- django-datatable-view: `master` 1cff37c, the GitHub release 2.1.60 (`datatables.py`, `views/xeditable.py`).
- django-ajax-datatable: `master` 3a2c98f, version 4.6.1 (`views.py`).
- django-serverside-datatable: `master` f4b810d, version 2.1.0 (`datatable.py`); django-datatable: `master` f20a6ed,
  version 0.3.1 (`table/views.py`).
- A project counts as "in use" with at least 5,000 PyPI downloads in the last 30 days, or 100 GitHub stars and a
  release in the last two years; datatables-server and sqlalchemy-datatables are listed in any case.

[dts]: https://pypi.org/project/datatables-server/
[sad]: https://github.com/Pegase745/sqlalchemy-datatables
[drf]: https://github.com/izimobil/django-rest-framework-datatables
[ddv]: https://bitbucket.org/pigletto/django-datatables-view
[dtv]: https://github.com/pivotal-energy-solutions/django-datatable-view
[dad]: https://github.com/morlandi/django-ajax-datatable
[dsd]: https://github.com/umesh-krishna/django-serverside-datatable
[dd]: https://github.com/shymonk/django-datatable
