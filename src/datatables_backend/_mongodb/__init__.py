"""The private parts of ``mongodb``: the rules ``MongoTable`` applies that need no table.

- ``query``: a plan's filters as a filter document, with the number rules across BSON's number types.
- ``lists``: the ``aggregate`` of an option list, and the values it groups.
- ``ranked``: a ranked list of keys as PyMongo sends them, and a row's key as PyMongo reads it.

A module here imports the core and lower modules of this package (``lists`` and ``ranked`` import ``query``), never
``mongodb``.
"""
