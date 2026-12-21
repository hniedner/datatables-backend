"""The private parts of ``sqlalchemy``: the rules ``SQLTable`` applies that need no table.

- ``stored``: what a column stores on a dialect, and the expression types the other modules read.
- ``functions``: the SQL functions written for each dialect, which register on import.
- ``conditions``: a plan's filters as SQL conditions, each number as its column compares it.
- ``ranked``: a key of a ranked list or of a draw as the key column stores it.
- ``running``: how a statement runs and which database it reaches.
- ``declaration``: what the constructor refuses.
- ``vector``: search by meaning, the draw.
- ``pgvector``: search by meaning, what only PostgreSQL with pgvector reads.
- ``vector_check``: ``check_vector_search``'s catalogue findings.
- ``lists``: the option lists' statements and what is read from them.

A module here imports the core and lower modules of this package, never ``sqlalchemy``.
"""
