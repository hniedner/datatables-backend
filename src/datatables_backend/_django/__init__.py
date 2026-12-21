"""The private parts of ``django``: the rules ``DjangoTable`` applies that need no table.

- ``declaration``: what the table allows of a model, its columns, its annotations and the QuerySet of a request.
- ``source``: a QuerySet as a SQLAlchemy source, Django's SQL of its values as a subquery of typed columns.
- ``connection``: an engine over Django's own connection, whose statements run through Django's cursor.

A module here imports the core, the public ``sqlalchemy`` module and lower modules of this package (``declaration``
reads ``source``), never ``django``.
"""
