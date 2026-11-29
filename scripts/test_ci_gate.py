"""Invariants of the workflows: gate waits for every job, a tag run restores no cache, and a rehearsal runs the
release check."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent


def test_gate_needs_every_other_job() -> None:
    """`gate` is ci.yml's one required check: a job it does not need blocks neither a merge nor a release."""
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    assert set(jobs) - {'gate'} == set(jobs['gate']['needs'])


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
