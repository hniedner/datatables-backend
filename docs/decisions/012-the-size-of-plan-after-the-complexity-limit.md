# 012: The size of `_plan.py` after the complexity limit of 5

This is the record of two choices made for issue #223, which brought every function to a cyclomatic complexity of at most
5 (ruff's `C901`, with `PLR0911`, `PLR0912` and `PLR0913` on). Nothing here is a requirement. `_plan.py` is the core
module that turns a request into a plan (`plan()`) and holds what the backends share.

## What the limit did to the file

`_plan.py` had 1,163 lines and 35 functions when the issue was planned, and 1,527 lines and 78 functions after its two
parts (#243 and the second). Most of the 43 added functions are stages that were a branch of a longer one, now in
separate functions in the order they ran; a few (the number helpers) came from #221. PRD-E3's order of refusals did not
change: for each part a differential run over the old and the new source answered alike, and a mutant of each stage's
order or condition was killed by the tests.

## Decision 1: `_plan.py` stays one module

Two seams exist, and both import only the standard library, so the core rule would hold after a split:

| Seam | Functions | Size |
|---|---|---|
| the number and day parsers | `parse_number` to `_span_end` | about 190 lines, imported by both backends (`next_day`, `without_trailing_zeros`) |
| the search-text grammar | `_words`, `_idle_text`, `_alternatives` and their helpers | about 120 lines, used by `_column_search` and `_global_search` only |

They are not split now:

- A function's complexity is the only thing the limit bounds; the file's size is not what made `_plan.py` hard to read,
  the functions were. Each is now small and has one reason to change.
- A split moves names the backends import (`from ._plan import ...`), so it overlaps the backend refactors of #223 (SQL and
  OpenSearch) for no gain to the user.
- No adopter imports `_plan`; it is private, so the split can be made at any time without a deprecation.

**Revisit when** `_plan.py` passes about 2,000 lines, or when a change to one seam keeps touching the other. The parsers
go first (they have no dependence on the plan's node types).

## Decision 2: the public constructors keep their options as keywords

`SQLTable.__init__` and `SearchTable.__init__` have more than five arguments (`PLR0913`), so each carries one `noqa`.
Both take two positional arguments and every other option keyword-only with a default, which is the shape a caller needs
(`SQLTable(source, columns, unique_key=..., rows=...)`); regrouping the options into a settings object would change the
public API for a lint rule.

**Revisit when** a release adds two or more options that form one concept (for example the several knobs of one cache or
one paging mode): they get their own type, with a name the owner approves, and the constructors take that one argument.
A single new option does not trigger it.
