"""Invariants of the workflows: gate waits for every job, every job has a time limit, a tag run restores no cache, and
a rehearsal runs the release check."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent


def test_gate_needs_every_other_job() -> None:
    """`gate` is ci.yml's one required check: a job it does not need blocks neither a merge nor a release."""
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    assert set(jobs) - {'gate'} == set(jobs['gate']['needs'])


def test_every_job_on_a_runner_has_a_time_limit() -> None:
    """Without `timeout-minutes` a job runs up to GitHub's six hours: a lost runner held a tests leg until it was
    cancelled by hand. A job that calls a workflow has no runner of its own; the jobs it calls have limits."""
    unlimited = [
        f'{path.name}: {name}'
        for path in sorted((ROOT / '.github/workflows').glob('*.y*ml'))
        for name, job in yaml.safe_load(path.read_text())['jobs'].items()
        if 'uses' not in job and 'timeout-minutes' not in job
    ]
    assert unlimited == []


def test_the_release_check_runs_in_a_rehearsal() -> None:
    """An `if: github.ref_type == 'tag'` on the check would skip it in a rehearsal, the dry run of the tag's check."""
    steps = yaml.safe_load((ROOT / '.github/workflows/release.yml').read_text())['jobs']['check-tag']['steps']
    checks = [step for step in steps if 'check_release.py release' in step.get('run', '')]
    assert len(checks) == 1
    assert 'if' not in checks[0]


def test_no_job_of_a_tag_run_restores_a_cache() -> None:
    """setup-uv's `auto` restores no cache in a tag push: `true` would restore one into a release's jobs, and `dist` and
    `dist-check` restore none even in a rehearsal, as the files a release publishes come from them."""
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    settings = [
        (name, step.get('with', {}).get('enable-cache', 'auto'))
        for name, job in jobs.items()
        for step in job.get('steps', [])
        if step.get('uses', '').startswith('astral-sh/setup-uv@')
    ]
    assert [(name, value) for name, value in settings if value not in {'auto', False}] == []
    assert {value for name, value in settings if name in {'dist', 'dist-check'}} == {False}


def test_the_commits_job_checks_the_change_from_its_base_to_its_head() -> None:
    """Swapped arguments, or a base that names the head, check an empty range and pass; a shallow clone lacks the
    base."""
    steps = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']['commits']['steps']
    assert steps[0]['with']['fetch-depth'] == 0
    runs = [step for step in steps if 'check_commits.py' in step.get('run', '')]
    assert [step['run'] for step in runs] == ['uv run --frozen python scripts/check_commits.py "$HEAD_SHA" "$BASE"']
    assert runs[0]['env'] == {
        'BASE': '${{ github.event.pull_request.base.sha || github.event.before }}',
        'HEAD_SHA': '${{ github.event.pull_request.head.sha || github.sha }}',
    }


def test_a_tag_run_releases_whatever_started_it() -> None:
    """A release starts on the tag's push or, after a failed start, by a dispatch on the tag: a condition on the `push`
    event would build and publish nothing in the dispatch, and the run would look like a rehearsal. Without `passed`, a
    build whose CI failed would be published;
    without the artifact's ID, the download would take every artifact of the run."""
    jobs = yaml.safe_load((ROOT / '.github/workflows/release.yml').read_text())['jobs']
    condition = (
        "github.ref_type == 'tag' && startsWith(github.ref, 'refs/tags/v') && needs.ci.outputs.passed == 'true' && "
        "needs.ci.outputs.dist-artifact-id != ''"
    )
    assert {name: jobs[name]['if'] for name in ('draft-release', 'publish')} == {
        'draft-release': condition,
        'publish': condition,
    }


def test_the_files_checked_and_released_are_downloaded_by_the_id_dist_reported() -> None:
    """A download by name takes whatever artifact holds the name when it runs, one uploaded later with `overwrite`
    too; by the ID `dist` reported, `dist-check`, `draft-release` and `publish` all get the files `dist` built, and
    the download checks them against the digest of that upload."""
    ci = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())
    release = yaml.safe_load((ROOT / '.github/workflows/release.yml').read_text())['jobs']
    upload = next(step for step in ci['jobs']['dist']['steps'] if 'upload-artifact' in step.get('uses', ''))
    assert ci['jobs']['dist']['outputs'] == {'artifact-id': f'${{{{ steps.{upload["id"]}.outputs.artifact-id }}}}'}
    trigger = ci[True]  # YAML 1.1 reads the key `on` as True
    assert trigger['workflow_call']['outputs']['dist-artifact-id']['value'] == '${{ jobs.dist.outputs.artifact-id }}'
    downloads = {
        'dist-check': (ci['jobs']['dist-check'], '${{ needs.dist.outputs.artifact-id }}'),
        'draft-release': (release['draft-release'], '${{ needs.ci.outputs.dist-artifact-id }}'),
        'publish': (release['publish'], '${{ needs.ci.outputs.dist-artifact-id }}'),
    }
    for name, (job, artifact_id) in downloads.items():
        (download,) = (step for step in job['steps'] if 'download-artifact' in step.get('uses', ''))
        assert download['with'] == {'artifact-ids': artifact_id, 'path': 'dist'}, name


def test_the_release_run_grants_every_permission_a_ci_job_asks_for() -> None:
    """A job of ci.yml never gets a permission release.yml's `ci` job withholds (it fails the release run or runs
    without it), which no pull request's CI shows: ci.yml runs as a called workflow only in a release."""
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    granted = yaml.safe_load((ROOT / '.github/workflows/release.yml').read_text())['jobs']['ci']['permissions']
    rank = {'none': 0, 'read': 1, 'write': 2}
    asked = {
        (name, scope, level)
        for name, job in jobs.items()
        for scope, level in job.get('permissions', {}).items()
        if rank[level] > rank[granted.get(scope, 'none')]
    }
    assert asked == set()


def test_the_release_notes_script_runs_without_the_token() -> None:
    """`draft-release` holds `contents: write`; the repository's script that writes the notes runs in a step whose
    environment holds no token, and only the step running `gh` gets it."""
    steps = yaml.safe_load((ROOT / '.github/workflows/release.yml').read_text())['jobs']['draft-release']['steps']
    for step in steps:
        if 'GH_TOKEN' in step.get('env', {}):
            assert 'scripts/' not in step['run'], step['name']
    assert any('changelog_notes.py' in step.get('run', '') for step in steps)


def test_the_tag_job_runs_only_after_a_passing_push_to_this_repository_and_only_reads() -> None:
    """A failed CI must not report a tag, nor a pull request (a fork's head branch may be called main); the job checks
    out main with its history and tags, keeps no credential in the checkout, and its token can only read: no
    workflow token can create a `v*` tag or start a release (#686). The script reads the commit CI passed on, which
    `github.sha` (main's latest) need not be."""
    workflow = yaml.safe_load((ROOT / '.github/workflows/tag.yml').read_text())
    assert workflow[True]['workflow_run'] == {'workflows': ['CI'], 'types': ['completed'], 'branches': ['main']}
    assert workflow['permissions'] == {}
    job = workflow['jobs']['tag']
    assert job['if'] == (
        "github.event.workflow_run.conclusion == 'success' && github.event.workflow_run.event == 'push' && "
        'github.event.workflow_run.head_repository.full_name == github.repository'
    )
    assert job['permissions'] == {'contents': 'read'}
    assert job['steps'][0]['with'] == {'persist-credentials': False, 'fetch-depth': 0}
    assert [step['env'] for step in job['steps'] if 'release_tag.py' in step.get('run', '')] == [
        {'SHA': '${{ github.event.workflow_run.head_sha }}'}
    ]


def test_no_push_to_main_cancels_another_runs_ci() -> None:
    """With one group per ref, a later push to main would cancel or replace a release merge's CI, and tag.yml, which
    waits for that run's success, would never name its tag: the later commit keeps the version."""
    concurrency = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['concurrency']
    assert (
        concurrency['group']
        == "${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.ref || github.sha }}"
    )


def test_every_tests_leg_requires_the_search_by_meaning_on_sqlite() -> None:
    """The tests of the search by meaning on SQLite skip where Python's sqlite3 cannot load an extension, unless
    DTB_REQUIRE_SQLITE_VEC is 1 (tests/conftest.py): without it on the tests job, a runner's Python that lost
    loadable extensions would skip them all, and CI would pass with SQLite's vector search untested (decision 030)."""
    job = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']['tests']
    assert job.get('env', {}).get('DTB_REQUIRE_SQLITE_VEC') == '1'


def test_the_oracle_job_requires_oracle_text() -> None:
    """The tests of docs/databases.md's Oracle Text recipe skip on a server without Oracle Text, unless
    DTB_REQUIRE_ORACLE_TEXT is 1 (tests/test_sql_vector_oracle.py): without it, an image that has none, as gvenzl's slim
    ones, would skip them all, and CI would pass with the recipe untested (#694)."""
    job = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']['oracle']
    assert job.get('env', {}).get('DTB_REQUIRE_ORACLE_TEXT') == '1'
