# Python servers for DataTables compared

datatables-backend beside the other Python projects that answer DataTables' server-side requests, one column per
project. Each cell about another project was read from that project's own documentation, package or source at the
version its "Last release" row names, on 2026-12-24. "not stated" means neither its documentation nor its code settles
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
| Saved table states (StateRestore) | no | yes on GitHub (3.1.2, `StateRestore`); not in 3.0.0b1 | no handling |
| Editing (DataTables Editor) | no: read-only | yes (`Editor`; `DataTable` is its read-only form) | no: read-only in the code |
| Last release | see [CHANGELOG.md](../CHANGELOG.md) | 3.0.0b1 on PyPI, 2026-07-13, the only one there (beta); 3.1.2 tagged on GitHub, 2026-10-30 | 2.0.1, 2019-03-26; last commit 2020-11-26 |
| Licence | MIT | MIT | MIT |

## On the Django ORM

These answer from Django models, as datatables-backend's `DjangoTable` does: it answers from the QuerySet a view
passes, on Django's own connection, by the library's rules ([django.md](django.md)).

| | datatables-backend | [djangorestframework-datatables][drf] | [django-datatables-view][ddv] | [django-datatable-view][dtv] | [django-ajax-datatable][dad] |
|---|---|---|---|---|---|
| Data source | Django ORM: a QuerySet, on SQLite, PostgreSQL, MySQL and MariaDB | Django ORM, through Django REST framework | Django ORM | Django ORM | Django ORM |
| Async | yes (`fetch`, in a worker thread, as Django runs its ORM) | no | no | no | no |
| OpenSearch, Elasticsearch or MongoDB | yes, through backends of their own | no | no | no | no |
| Sets up the table in the page | no: the page is yours | no | no | yes (`{{ datatable }}` in the template) | yes (its JavaScript fills an empty `<table>`) |
| SearchBuilder, SearchPanes, ColumnControl | yes | no handling | no handling | no handling | no handling |
| Editing (DataTables Editor) | no: read-only | not in this package; a separate package, [djangorestframework-datatables-editor][dre] (0.3.3, 2020-05-16), supports it by its own description | no: read-only in the code | no handling of Editor's requests; it edits single cells with x-editable | no: read-only in the code |
| Last release | see [CHANGELOG.md](../CHANGELOG.md) | 0.8.0, 2026-12-15 | 1.20.0, 2022-04-05 | 2.1.6 on PyPI, 2021-05-28; 2.1.60 on GitHub, 2026-10-27 | 4.6.1, 2026-08-23 |
| Licence | MIT | MIT | MIT | Apache-2.0 | MIT |

Two more Django packages in use, [django-serverside-datatable][dsd] (2.1.0, 2023-03-24) and
[django-datatable][dd] (0.3.1, 2017-05-12), answer only the legacy protocol (`sEcho`, `aaData`), which DataTables 1.9
sends, and 1.10 to 1.13 with `sAjaxSource`; DataTables 2 no longer has that option.
[dj-datatables-view][djv] (0.1.8, 2022-02-24, MIT) is a fork of django-datatables-view, whose column holds for it too
but for the release.

## On MongoDB

| | datatables-backend | [mongo-datatables][mdt] |
|---|---|---|
| Data source | a collection, through PyMongo 4.13 or later | a collection, through PyMongo 4.6 or later (below 5), with the app's own aggregation stages (`$lookup`, …) before the filter |
| Async | yes (PyMongo's `AsyncMongoClient`) | no: synchronous PyMongo only |
| SearchBuilder | yes | yes |
| SearchPanes | yes, with `cascadePanes` and `viewTotal` | yes, with a total and a count for each value |
| ColumnControl | yes | its searches and list filters (in the code; its README does not name it) |
| Global search through MongoDB's text index | no: always a text-contains search | yes, by default where the collection has one (`use_text_index=False` turns it off) |
| Editing (DataTables Editor) | no: read-only | yes (`Editor`, with file uploads) |
| Last release | see [CHANGELOG.md](../CHANGELOG.md) | 2.2.0, 2026-04-11 |
| Licence | MIT | MIT |

## Which to choose

- **You need editing (DataTables Editor):** SpryMedia's `datatables-server` on SQL, `mongo-datatables` on MongoDB;
  datatables-backend is read-only.
- **Your data is in Django models:** any package of the Django table; datatables-backend's `DjangoTable` for
  SearchBuilder, SearchPanes or ColumnControl, on SQLite, PostgreSQL, MySQL or MariaDB. It refuses Django's Oracle
  backend and third-party ones, such as SQL Server's: there, a package that asks through the Django ORM (not tested
  here), or datatables-backend's `SQLTable` over SQLAlchemy.
- **You already have Django REST framework views and serializers for the data:** djangorestframework-datatables,
  which answers from them.
- **You want the package to set up the table in the page too:** django-datatable-view or django-ajax-datatable;
  datatables-backend answers the requests alone, and the page is yours.
- **You want table states stored on the server (StateRestore):** `datatables-server`, from its GitHub repository.
- **Your page filters with the yadcf plugin, on SQLAlchemy:** sqlalchemy-datatables has search methods for it.
- **Your MongoDB collection is large and has a text index:** mongo-datatables searches through it.
- **You need async SQLAlchemy, async PyMongo, OpenSearch or Elasticsearch:** datatables-backend.
- **You need SearchBuilder, SearchPanes or ColumnControl on SQLAlchemy:** datatables-backend or datatables-server.

`sqlalchemy2-datatables` is this library's retired predecessor (0.7.0 is its last release);
[Coming from sqlalchemy2-datatables](usage.md#coming-from-sqlalchemy2-datatables) maps its API onto this one.

## Sources

Each project as read on 2026-12-24: the PyPI JSON API for releases and licences, GitHub (or Bitbucket) for the last
commit, and the source of the version named above for the code.

- datatables-server: the PyPI sdist 3.0.0b1 and [its manual](https://datatables.net/manual/server/python/); SpryMedia's
  repository [DataTables/Python](https://github.com/DataTables/Python) at 8b05ec8, its tag 3.1.2.
- sqlalchemy-datatables: `master` e0af01f (the 2.0.1 sdist differs only in formatting): `setup.py`, `datatables.py`.
- djangorestframework-datatables: the PyPI sdist 0.8.0 (`filters.py`, `django_filters/backends.py`, the changelog in
  its description); djangorestframework-datatables-editor: its PyPI description alone.
- django-datatables-view: the PyPI sdist 1.20.0 (`base_datatable_view.py`, `CHANGELOG.md`); dj-datatables-view:
  the PyPI sdist 0.1.8 (`base_datatable_view.py`).
- django-datatable-view: `master` 1cff37c, the GitHub release 2.1.60 (`datatables.py`, `views/xeditable.py`).
- django-ajax-datatable: `master` 3a2c98f, version 4.6.1 (`views.py`).
- django-serverside-datatable: `master` f4b810d, version 2.1.0 (`datatable.py`); django-datatable: `master` f20a6ed,
  version 0.3.1 (`table/views.py`).
- mongo-datatables: the PyPI sdist 2.2.0 (`README.md`, `datatables/`, `editor/`), the same code as `main` f50f0b6.
- A project counts as "in use" with at least 5,000 PyPI downloads in the last 30 days, or 100 GitHub stars and a
  release in the last two years; datatables-server, sqlalchemy-datatables and mongo-datatables are listed in any case.
  Two smaller packages for MongoEngine, mongoengine_datatables (0.1.2, 2025-03-24) and datatables-mongoengine (0.1.7,
  2021-02-03), are not compared.

[dts]: https://pypi.org/project/datatables-server/
[sad]: https://github.com/Pegase745/sqlalchemy-datatables
[drf]: https://github.com/izimobil/django-rest-framework-datatables
[dre]: https://pypi.org/project/djangorestframework-datatables-editor/
[ddv]: https://bitbucket.org/pigletto/django-datatables-view
[djv]: https://pypi.org/project/dj-datatables-view/
[dtv]: https://github.com/pivotal-energy-solutions/django-datatable-view
[dad]: https://github.com/morlandi/django-ajax-datatable
[mdt]: https://github.com/pjosols/mongo-datatables
[dsd]: https://github.com/umesh-krishna/django-serverside-datatable
[dd]: https://github.com/shymonk/django-datatable
