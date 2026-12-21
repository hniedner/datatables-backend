# 012: The size of `_plan.py` after the complexity limit of 5

This is the record of two choices made for issue #223, which brings every function to a cyclomatic complexity of at most
5 (ruff's `C901`, with `PLR0911`, `PLR0912` and `PLR0913` on). Nothing here is a requirement. `_plan.py` is the core
module that turns a request into a plan (`plan()`) and holds what the backends share.

## What the limit did to the file

`_plan.py` had 1,163 lines and 35 functions when the issue was planned, and about 1,530 lines and 78 functions after
the two parts that split it (#243 and #248). Most of the 43 added functions are stages that were a branch of a longer
one, now in separate functions in the order they ran; the others came from #221 (the number helpers) and from #227,
#231 and #238 (the declaration checks), which also added part of the lines. PRD-E3's order of refusals did not change:
for each part a differential run over the old and the new source answered alike, and a mutant of each stage's order or
condition was killed by the tests.

## Decision 1: `_plan.py` stays one module

Two seams exist. Both depend only on the standard library and on other core modules (`columns`, `protocol`, and
`mistake` from `_plan`), so the core rule would hold after a split:

| Seam | Functions | Size |
|---|---|---|
| the number and day parsers | `parse_number` to `_span_end` | about 190 lines, imported by the backends (`day_bounds` by both, `without_trailing_zeros` by SQL) |
| the search-text grammar | `_words`, `_idle_text`, `_alternatives` and their helpers | about 120 lines, used only by the global search and the column-search path (its bounds checks included) |

They are not split now:

- A function's complexity is the only thing the limit bounds; the file's size is not what made `_plan.py` hard to read,
  the functions were. Each is now small and has one reason to change.
- A split moves names the backends import (`from ._plan import ...`), so it overlaps the backend refactors of #223 (SQL and
  OpenSearch) for no gain to the user.
- `_plan` is a private module, so the split can be made at any time without a deprecation.

**Revisit when** `_plan.py` passes about 2,000 lines, or when a change to one seam keeps touching the other. The parsers
go first (they have no dependence on the plan's node types).

**Revisited (2026-12-05).** `_plan.py` has 2,013 lines and stays one module (owner, 2026-12-05). Its functions are
still each within the complexity limit, so the reason above holds; it is split when a change pushes one function past
what a reviewer can hold in mind, with the parsers first.

**Revisited (2026-12-21).** "The owner decided this on 2026-12-21, through the advisor: the two sections of `_plan.py`
that `plan()` never calls may leave it. This replaces his "leave _plan.py whole" of 2026-11-23 for these two sections
only." (#652.) At 2,544 lines, the search-by-meaning helpers (`ranked_key_column` to `_real_number`) moved to `_meaning`
and the option lists to `_lists`, unchanged; both import from `_plan` and `_plan` imports from neither.

## Decision 2: the public constructors keep their options as keywords

`SQLTable.__init__` and `SearchTable.__init__` have more than five arguments (`PLR0913`), so each carries one `noqa`.
Both take two positional arguments and every other option keyword-only with a default, which is the shape a caller needs
(`SQLTable(source, columns, unique_key=..., row_hooks=...)`); regrouping the options into a settings object would
change the public API for a lint rule.

**Revisit when** a release adds two or more options that form one concept (for example the several knobs of one cache or
one paging mode): they get their own type, with a name the owner approves, and the constructors take that one argument.
A single new option does not trigger it.

**Revisited (2026-12-05).** 0.8.0 added three options for the option lists: `max_options`, `options_cache` and
`searchbuilder_options`. They stay keywords. They share a subject but not a concept: a size cap, a cache and a switch
for SearchBuilder's answers, each set without the others. A type holding them would make the common case
(`options_cache=...` alone) longer. Regrouping them now would also break the public API after 0.9.0, the last break
planned before 1.0 (README, "Status"), so the question moves to 2.0.
