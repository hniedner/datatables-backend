"""The private parts of ``opensearch``: the rules ``SearchTable`` applies that need no table.

- ``columns``: how a column is declared and read on an index (``IndexColumn``, re-exported by ``opensearch``).
- ``declaration``: what the constructor refuses in the columns and the key.
- ``query``: a plan's filters and order as query clauses, with each number as its field accepts it.
- ``ranked``: a ranked list of keys as named clauses, and a hit's place in it.
- ``clients``: how a client is asked, and what it answers.
- ``lists``: the option lists' search and its buckets.
- ``vector``: search by meaning, the request side.
- ``vector_check``: ``check_vector_search``'s findings.
- ``mapping``: ``check_mapping``'s findings.

A module here imports the core and other modules of this package, never ``opensearch``, and no two import each other.
"""
