# datatables-backend

`docs/PRD.md` is the source of truth for scope, requirements and milestones. Private notes live only in the untracked
`CLAUDE.local.md`; they never reach a tracked file or a commit message.

- Check: `uv run pytest`, `uv run basedpyright`, `uv run pre-commit run --all-files` (once per clone:
  `uv run pre-commit install`). Live servers, minimum versions, coverage, docs site, mutation: `tests/README.md`.
- `uv run --with ... pytest` does not see the overlay; build an explicit environment.
- After a change to `_backends.py`: `uv run --frozen python scripts/backends_table.py` rewrites the README's table.

Decisions:
- Maximum functionality with maximum portability and no surprise for the adopter. An exception is stated in the PRD and,
  with its reason, in `docs/differences.md`. Nothing asks the consumer to change a schema or a mapping.
- No application specifics: no field lists, no domain names, no app logging or config.
- User mistakes are found before the page is queried (only PRD-C11's queries may run first) and answered with a stable
  code (PRD-E2, PRD-A11); a structural error raises `MalformedRequestError`, any other failure raises.
- A message or log line never holds a search value or a name the client sent, only names the server declared.
- Tests go through `parse_request`, then `fetch` or `fetch_sync`. A gap the PRD has yet to close is pinned as today's
  result or as a `strict=True` xfail that names the exception and the requirement; nothing is skipped silently.
- Optimise for the current, most used release of OpenSearch and SQLAlchemy; an older one may need configuration or pay a
  stated penalty.
- Other decisions and measurements go to `docs/decisions/NNN-title.md`, engine facts to `docs/databases.md`.
