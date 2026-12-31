# Contributing

Thank you for helping. This page says how to report a problem, how to propose a change and what a pull request needs
to be accepted.

## Bugs and feature requests

Open a [GitHub issue](https://github.com/hniedner/datatables-backend/issues). A suspected vulnerability does not go in
an issue: report it as [SECURITY.md](SECURITY.md) describes.

## Changes

Send a pull request against `main`. Keep it small, with one concern each. Discuss a larger change in an issue first, so
that the work is not wasted.

## What a pull request needs

1. **Tests.** Every change of behaviour comes with tests that fail without the change. Write them through the public
   API: `parse_request`, then `fetch` or `fetch_sync`. Properties use Hypothesis. CrossHair was tried on the number
   parser (2026-11-25, 0.0.114) and left out: on a free text it stopped with an error inside its own regex support, and
   on a bounded alphabet it ran five minutes without a finding, where Hypothesis ran 50,000 examples in nine seconds
   and found nothing either. Fuzzing with Atheris was considered and left out (#207): the Hypothesis properties, checked
   against the reference evaluator, search the parser's input, and the library's own parsing code is pure Python (its
   validation is Pydantic's). On OpenSearch the default tests use a recording client, which checks the request bodies
   sent and the answer built from the hits it is given. A behaviour whose rows such a test names also runs against a
   live cluster (`tests/test_opensearch_live.py`); a request equal to the body of a filter pinned live is checked by
   that equality and names the filter; hits a test scripts are checked on the recording client only. The reference
   evaluator's property runs on every live backend.
2. **Checks.** `uv run ruff format . && uv run ruff check .`, `uv run basedpyright` and `uv run pytest` pass. CI also
   runs the SQL, OpenSearch and MongoDB tests on real servers (PostgreSQL, MySQL, MariaDB, SQL Server, Oracle
   Database, OpenSearch, Elasticsearch and MongoDB) and on DuckDB. [tests/README.md](tests/README.md) says how to run
   these here, and what else CI checks.
3. **Commit headers** are conventional, `type(scope)!: subject` of at most 100 characters (types feat, fix, docs, test,
   ci, build, refactor, chore, style); the commit-msg hook and CI's `commits` job check them. A commit that breaks the
   public Python API declares it with `!` or a `BREAKING CHANGE:` footer, or the `commits` job fails
   (`scripts/check_api.py`). A commit made with an AI assistant names it in a `Co-Authored-By` line.
4. **Docs.** [docs/PRD.md](docs/PRD.md) defines the behaviour. A change of behaviour updates it, and its tests name
   the requirement (`PRD-F21`); `scripts/trace_check.py` fails when a *must* or *should* requirement of an enforced
   group (its `ENFORCED`; not Q, which CI and review check, nor L) is named by no test. An id `SPEC-F21.3` in a test
   or a document names a statement of the specs the project kept until 1.2.0
   ([`spec/` at v1.2.0](https://github.com/hniedner/datatables-backend/tree/v1.2.0/spec)); the tests that carry an
   id state its behaviour.

## Releases

A release is made when somebody who uses the package needs it: a change that is merged but not released, or a repair of
a fault that affects them. An urgent fix, such as one of a security fault, goes out within a day of its merge. Until
then changes wait under `## [Unreleased]`, whose text says what they do. (Until 2.8.4 a release also came with each
closed milestone, as [decision 009](docs/decisions/009-release-automation.md), section 11, says.)
A milestone is named after the release it ships (`v1.3.0`) and closes when that release is published.

Mutation testing covers new and changed code; a full run comes before the next major version
([tests/README.md](tests/README.md#checks-and-tools)).

The maintainer starts a release through a release pull request, which writes the version's section of
[CHANGELOG.md](CHANGELOG.md) under `## [X.Y.Z] - YYYY-MM-DD`. That section is the release's notes, word for word, so it
is written for a reader who has not followed the project. It opens in a fixed shape, before the first `###` group of
Keep a Changelog:

```markdown
## [0.1.3] - 2026-12-01

A short paragraph on what changes for adopters.

**Upgrade impact:** none; no change to your code is needed.

**Security:** none; this release fixes no known vulnerability.

### Added

- ...
```

- The summary comes first. The two lines start at the beginning of a line, exactly as written, with text after them:
  whether the upgrade breaks anything and what an adopter must change (normally nothing in a patch, per
  [docs/versioning.md](docs/versioning.md)), and the vulnerabilities the release fixes with their advisory or CVE
  ids, or "none".
- A release is refused without the summary or either line, and the message says which one to add. The rule is
  `check_shape` in `scripts/changelog_notes.py`; `scripts/check_release.py` applies it where a release is pending: on
  the release pull request, in the rehearsal of a pending release and in the tag run, before anything is built.
- The script cannot know the security line is true. The author of the release pull request checks the repository's
  security advisories and its Dependabot and code-scanning alerts before writing it.
- Only the version being released is checked: the sections already published stay as they are.
- Only the maintainer creates a `vX.Y.Z` tag; no workflow can. Once CI passes on `main` for the release merge, the
  Tag workflow names the tag in its job summary, with the commands that create it. The maintainer's push of the tag
  starts the release, which waits for the maintainer to approve the PyPI deployment. A merge whose CI fails is
  reported once a re-run of that CI passes ([decision 009](docs/decisions/009-release-automation.md), section 12).
- Once a release is published, its files and tag are final (see
  [decision 009](docs/decisions/009-release-automation.md), section 10).

## Hooks

`uv run pre-commit install` installs the project's git hooks, and `uv run pre-commit run --all-files` runs them all,
as [CI](.github/workflows/ci.yml) does.

## Licence

You contribute under the project's [MIT licence](LICENSE): what you send is licensed as the project is. There is no
contributor licence agreement.
