# Versioning

datatables-backend is stable from 1.0.0 (PyPI classifier "Development Status :: 5 - Production/Stable"). Releases
follow semantic versioning: a patch release (1.x.y) only fixes, a minor release (1.x.0) may add features and never
breaks, and a major release may break the Python API and lists each such change in
[CHANGELOG.md](https://github.com/hniedner/datatables-backend/blob/main/CHANGELOG.md). An application can pin `>=2.8.4,<3`
to take every feature and fix and no break but the [exceptions](#exceptions) below; a security fix goes into the current major version alone, and 0.x and 1.x get none. A minor release may raise the minimum version of Python or of a dependency,
and its notes say so.

## The wire

The same holds for what a client sees:

- A minor release may answer a request that an earlier one refused.
- What an accepted request means, the shape of the answer (the 422 and 400 bodies included) and the set of error codes
  change only in a major release whose notes say so. So do the names of the OpenAPI document's components (such as
  `DataTablesMalformedRequest`) and the log event names ([usage](usage.md)).
- Adding a key to an answer or to the 422 or 400 body is not a change of shape: a minor release may add one, and its
  notes name it. A key is removed, renamed or given another type only in a major release.

## Exceptions

Each is stated in the notes of the release that makes it:

- A patch or minor release may refuse a request or a declaration to close a security hole.
- It may correct an answer that was wrong, or refuse a declaration it can only answer wrongly or a number that the
  database or the library cannot represent, since such an answer was never promised.
- Where a callable the app passed fails, the library may raise an exception of its own in place of the callable's, and a
  minor release may start to. The library's own exception types and what a client is answered stay as they are.
- Where the documentation says a case is not supported, its answer is not promised, and a minor release may define it;
  its notes say so.

## Other backends

Other backends are not a supported extension point: a backend outside this repository would have to import the plan's
nodes (`datatables_backend._plan`), which are private and may change in any release.
[A database the library does not list](other-databases.md) says what works today without them.
