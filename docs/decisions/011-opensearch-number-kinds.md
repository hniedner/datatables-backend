# 011: What an OpenSearch number field refuses

This is the record of one measurement made for issue #47 on 2026-11-25: what each OpenSearch number field type
answers to a value at and just past the edge of its range. It extends the table of
[003](003-opensearch-number-ranges-and-fullwidth-marks.md). The requirements are in `docs/PRD.md`. Nothing here is a
requirement.

## How it was measured

CI run 45639230811 of a throwaway branch (pull request #199, closed unmerged), on OpenSearch 3.10.0 and 2.19.7. One
script (`tools/measure_47.py` of that branch) created an index with nine number fields, stored three documents, and
sent 131 values to each field in a `term`, a `terms` and two `range` queries (`gte` and `lte`), printing for each the
ids found or the error. The two servers answered all 524 queries per server alike.

The documents were `seven` (7 in every field), `high` (the largest value of the type, in every field) and `low` (the
smallest). `scaled_float` had `scaling_factor` 100. Values were sent as JSON numbers: a whole number as an integer, any
other as a float. Not measured: other scaling factors, the exact edge of `byte` and `short` (see below), and any
server but these two.

## What each field type does

| Field type | Answers | Refused with a 400 |
|---|---|---|
| `byte`, `short` | every whole number up to the edge of an `integer`, 128 and 254 on a `byte` included (`=` finds nothing, `>=` nothing, `<=` every row) | 1e308, 10^308 and 255 digits, "out of range for an integer"; the edge itself, 2^31, was not sent |
| `integer` | -2147483648 to 2147483647 | 2147483648, -2147483649, and every larger value ("out of range for an integer"); a fraction past the edge in a `range` (2147483647.5), which a `term` answers with no rows |
| `long` | -2^63 to 2^63-1 | 2^63, -2^63-1, 2^64, 1e308, 10^308 and 255 digits ("out of range for a long"); a fraction just below the top edge (2^63 - 0.5), because the float nearest to it is 2^63 (`term` and `range` alike) |
| `unsigned_long` | 0 to 2^64-1 | -1, 2^64, 1e308, 10^308 and 255 digits ("out of range for an unsigned long"); -0.5 in a `range` (a `term` answers no rows); 2^64 - 0.5, as for `long` |
| `float` | -3.4028234663852886e38 to 3.4028234663852886e38 | 3.4028238e38, 3.5e38, 1e39, 1e300, 255 digits, and the negatives ("[float] supports only finite values, but got [Infinity]") |
| `half_float` | -65504 to 65504, and 65519 | 65520, 65536, 1e5, 1e300, 255 digits, and the negatives ("[half_float] supports only finite values") |
| `scaled_float` (factor 100) | everything, 255 digits and 1e300 included | nothing |
| `double` | everything up to 255 digits, 1e308 and 2^64 included | nothing |

Three more facts:

- `terms` answers as `term` everywhere but one place: `terms` with -1 on an `unsigned_long` answers the document
  holding 2^64-1 instead of refusing, the number read as its unsigned wrap-around. It is a wrong answer without an
  error, the one the measurement found.
- A `scaled_float` takes a value whose scaled form passes a `long` without complaint: 1e300 finds the document that
  holds the largest value. It is a wrong match without an error, and no request fails.
- The edge of a `float` is where a number rounds to infinity, which is where Python's `struct.pack('<f', x)` raises
  `OverflowError`; for `half_float` the server and `struct.pack('<e', x)` agree at 65519 and 65520, but not from
  65519.998046875 up to 65520: the server reads a number as a 32-bit float first, so it refuses 65519.999 (the float
  65520.0) where `'<e'` alone gives 65504 (CI run 46091503895, 2026-11-28 UTC, `docs/databases.md`, "A `double`, `float`
  or `half_float` field keeps -0.0 apart from 0.0; `float` and `half_float` round a tiny number"), so the library rounds
  through both formats. For `float` the measurement sent only the largest value and 3.4028238e38, so the exact rounding
  edge, 3.4028235677973366e38, is checked by the live test (below). A whole number is rounded straight from its digits
  to a float, not through a double: 2^128-2^103-1, which a double rounds to the tie 2^128-2^103, is answered as the
  largest float, and the tie is refused (MEASURED 2026-12-01 on 3.10.0 and 2.19.7, `term`, `terms` and `range` alike,
  #353), so the library clamps a whole number below the tie to the largest float before it rounds.

## What follows from it

The owner decided on 2026-11-25 (one point revised on 2026-11-27, below), and PRD-D23 states it:

- A value outside a kind's range is refused with `invalid_number` before the query for `integer`, `long`,
  `unsigned_long`, `float` and `half_float`: the server refuses them all. `scaled_float` and `double` refuse nothing, so
  the first decision gave them no kind. The owner later approved both as kinds checked as every number column is (owner,
  2026-11-27, recorded on pull request #227), so that declaring the mapping type of any number field builds; they still
  refuse no finite number.
- `byte` and `short` refuse only where OpenSearch does, beyond an `integer`'s range, and carry its bounds. A `byte` kind
  that refused 128 would take away an answer the library gives without a kind (`=` finds nothing, `<=` every row), and
  there is no failure to prevent there. SQL bounds a `SmallInteger` by 16 bits and refuses 40000; OpenSearch answers it
  on a `short`; the library follows each engine, and neither backend changes.
- The check is on the number as the request sends it: a number with a point goes as a float, so a fraction that
  rounds to the edge is refused, as the server does. `9223372036854775807.0`, written with a point, is therefore refused
  on a `long`; an integral decimal is not sent as an integer.
- The library already refuses a number that is not finite as a double with `invalid_number` (PRD-F25), and a `double`
  field answered every value measured (MEASURED 2026-11-25, CI run 45639230811: 255 digits, 1e308 and 2^64), a
  `scaled_float` 255 digits and 1e300, so those columns need no check beyond that (INFERRED for the values not sent).
- The two answers without an error are stated limits (PRD section 5, `docs/databases.md`): a declared `unsigned_long`
  refuses `-1` where an undeclared column does not, and a `scaled_float` clamps declared or not (INFERRED for a declared
  one: it sends the same body). Since #287, one that also declares its `scaling_factor` refuses such a number (the
  section at the end).
- The live test `test_a_declared_kind_refuses_where_the_server_does_and_answers_where_it_answers` sends each edge pair
  of the table above through a declared and an undeclared column on both servers, so the exact edges the library
  carries (the `byte` and `short` edge at 2^31 and the `float` rounding edge) are checked against the server on every
  CI run.

## The script

It is `tools/measure_47.py` at commit 28f9d78, which pull request #199 keeps (closed unmerged). In short: for each
field type a list of values at and past its edge, and for each value `{'term': {field: n}}`, `{'terms': {field: [n]}}`
and `{'range': {field: {'gte': n}}}` or `lte`; a `TransportError` is printed with its status and the first 260
characters of its reason, which cuts the reason of a value of 255 digits short.

## Where a `scaled_float` clamps (2026-11-29, #287)

MEASURED 2026-11-29 on OpenSearch 3.10.0 and 2.19.7 (CI's image digests, security off), as a one-off run on the local
VM. Both servers answered alike. The index had two `scaled_float` fields: `h` with `scaling_factor` 100 and `q` with
0.5. Three documents held each field's largest value ((2^63-1) / factor), its smallest (-2^63 / factor), and a small
one. For each field the script sent the number whose scaled value is 2^63 as a double (`at`), the doubles just below
and just above it, their negatives, and ±1e300, in a `term`, a `terms`, and a `range` with `gte` and with `lte`.

- `at` finds the document holding the largest value in a `term` and a `terms` (that document stores exactly that
  number, which scales to 2^63 and is held as the largest long), and `-at` finds the smallest. Both are right.
- `above` and 1e300 also find the largest, and their negatives the smallest. The field clamps a scaled value beyond
  ±2^63 to its extremes, which is a wrong match without an error. A `range` clamps alike.
- `below` (scaled value 2^63 - 1024) finds nothing in a `term`, as a number no document holds.

So the edge is a scaled value of ±2^63, inclusive, for both factors. The library computes the product as a double.
OpenSearch 3.3 and later do the same: `ScaledFloatFieldMapper.scale` is `parse(input) * scalingFactor`, so their
product is the library's to the bit. 2.19 and 3.0 to 3.2 multiply the two numbers' shortest decimal forms exactly and
round the result to a double, which may differ from the library's by one unit in the last place (READ in the source of
each of these branches and `main` on 2026-12-01, not run). Near 2^63 that unit is 1024 or 2048, and 2^63 and the
double above it both round to the largest long, so on those releases a number within one unit of the edge finds what
the edge or the double next to it finds, or is refused: none the library sends is clamped further than the edge itself
is.
`IndexColumn(..., scaling_factor=...)` refuses a number beyond the edge with `invalid_number` (`_SCALED_EDGE` in `_opensearch/query.py`). Without
the factor the clamp stays a stated limit. `_field_caps` does not report `scaling_factor` (decision 013), so the
start-up check cannot compare a declared factor with the mapping's.
