"""The private parts of ``opensearch``: the rules ``SearchTable`` applies that need no table.

- ``columns``: how a column is declared and read on an index (``IndexColumn``, re-exported by ``opensearch``).
- ``declaration``: what the constructor refuses in the columns and the key.
- ``query``: a plan's filters and order as query clauses, with each number as its field accepts it.
- ``ranked``: a ranked list of keys as named clauses, and a hit's place in it.
- ``clients``: what a client answers.

A module here imports the core and other modules of this package, never ``opensearch``, and no two import each other.
"""
