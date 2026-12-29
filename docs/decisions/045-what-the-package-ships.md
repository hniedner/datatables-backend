# 045: What the package ships, and what it leaves out

Decided by the maintainer on 2026-12-28. The aim is to serve the common cases, and to serve them right. The rest waits
until somebody asks for it.

**Where a database belongs**

| Place | When | Today |
|---|---|---|
| In the package | CI runs the real database, and many ordinary apps use it | SQLite, PostgreSQL, MySQL, MariaDB, SQL Server, Oracle, DuckDB, OpenSearch, Elasticsearch, MongoDB, Django's ORM |
| An adapter, kept by its author | the database needs code of its own, and somebody wants to keep it | none: nobody has asked yet |
| A recipe | a SQLAlchemy dialect or a few lines do it | [other databases](../other-databases.md) |

- **Every backend that is in the package stays.**
- **Search by meaning gets no further engine.**
- **No adapter interface for now.** One was designed ([043](043-what-an-adapter-would-face-on-neo4j.md),
  [044](044-what-a-small-adapter-interface-can-carry.md)) and a first form of it was built, but is in no release. It is
  no longer on `main`, whose last commit with it is `9fb0c06`; the branch `parked/adapters` holds the furthest state, with its
  requirements (section 4.13 of its `docs/PRD.md`) and contract tests. A public interface is a promise for
  years, and nobody has asked for one. [Issue #737](https://github.com/hniedner/datatables-backend/issues/737) is the
  place to ask.

**What the library answers for**

1. It answers for what it builds and joins: each limit holds in full, for the rows, the counts, the lists and the caches. What an app's
   own expression means under its database or driver is the app's to know. The guide names the traps we have met.
2. A fault of other software that is mended there raises our minimum version in the next minor release.
3. One that is not mended there gets a way around it only where that is small, refuses nothing, and an ordinary app meets the fault.
4. Something is refused only where it is surely wrong and an ordinary app writes it by accident. A right request is not
   refused to catch a wrong one.

**What would change this:** a request with a use behind it, on #737 or in an issue of its own.
