"""Check that a release's version is git-cliff's for the commit (1.0.0 after 0.x is declared, decision 009
section 13) and has a dated CHANGELOG section (decision 009).

Run from the top of a checkout with full history and tags, by the environment that holds git-cliff
(``uv run --frozen --only-group release python scripts/check_release.py ...``). Standard library, git, git-cliff and
griffe (through ``check_api``).

``release PYPI_JSON`` is the tag run and the rehearsal. PYPI_JSON is https://pypi.org/pypi/datatables-backend/json. If
the tag ``v<__version__>`` exists on a commit other than HEAD, no release is pending (main after a release): it prints
git-cliff's next version (or that nothing releases yet) and checks nothing. Otherwise (the tag points at HEAD, or does
not exist yet) it runs the checks below, then prints the commits since the last published release, for the person
approving the deployment to compare with the CHANGELOG section. That print compares nothing and never fails on its
content: the CHANGELOG is written by hand and a break on a skipped type renders under its own type.

``pr BASE`` is the pull request check: if ``__version__`` is the one at BASE it is not a release pull request and
nothing is checked; otherwise the checks below run.

The checks, each finding a line on stderr that names the condition and the fix, exit status 1:

- the version is X.Y.Z, or X.Y.Z with a, b or rc and a number;
- the tag ``v<version>`` does not exist on another commit (a version once tagged is burnt);
- (release mode) the version is not already on PyPI;
- CHANGELOG.md has one non-empty section ``## [<version>] - YYYY-MM-DD``, a real date, that opens in the shape of
  CONTRIBUTING.md, Releases (a summary, an ``**Upgrade impact:**`` and a ``**Security:**`` line; only this version's
  section is read, ``changelog_notes.check_shape`` is the one rule);
- a break of the public API since the newest final tag on HEAD's history (``check_api.breaks``; the tag
  ``v<version>`` aside) has a version of at least that tag's next minor while it is 0.x, its next major from 1.x
  (#476): a break in commits that do not declare it makes git-cliff compute a patch;
- cliff.toml exists (without it git-cliff silently applies its default rules);
- ``git-cliff --bumped-version`` is ``v`` and the release part of the version, except for 1.0.0 while every final tag
  is 0.x: no commit makes git-cliff compute the step to 1.0 (decision 009, section 13). The tag ``v<version>`` is
  ignored when it points at HEAD, since git-cliff would otherwise count that tag as released. "Nothing to bump" is not
  an error for git-cliff: it prints the last releasing tag and exits 0, so an answer that is an existing tag is never
  the version of a release, not even of a pre-release of that tag's version.
"""

import argparse
import datetime
import json
from pathlib import Path
import re
import subprocess
import sys
import sysconfig

import changelog_notes
import check_api

INIT = Path('src/datatables_backend/__init__.py')
CLIFF = Path(sysconfig.get_path('scripts')) / 'git-cliff'
VERSION = re.compile(r"^__version__ = '(.*)'$", re.MULTILINE)
RELEASE = re.compile(r'^(\d+\.\d+\.\d+)(?:(?:a|b|rc)\d+)?$')
FINAL_TAG = re.compile(r'^v\d+\.\d+\.\d+$')


def git(*args: str) -> str:
    return subprocess.run(['git', *args], check=True, capture_output=True, text=True).stdout


def cliff(*args: str) -> str:
    run = subprocess.run([str(CLIFF), '--config', 'cliff.toml', *args], check=True, capture_output=True, text=True)
    return re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '?', run.stdout).strip()  # no control character reaches the log


def tagged_elsewhere(tag: str) -> bool:
    """The tag exists, on a commit other than HEAD."""
    return tag in git('tag', '--list').split() and tag not in git('tag', '--points-at', 'HEAD').split()


def version_in(text: str) -> str:
    match = VERSION.search(text)
    return match[1] if match else ''


def findings(version: str) -> list[str]:
    release = RELEASE.match(version)
    if not release:
        return [f'the version {version!r} in {INIT} is not a release version: set X.Y.Z, or X.Y.Z with a1, b1 or rc1']
    tag = f'v{version}'
    found: list[str] = []
    if tagged_elsewhere(tag):
        found.append(f'the tag {tag} already exists on another commit: a released or burnt version is never reused')
    found += changelog_findings(version)
    if not Path('cliff.toml').is_file():
        return [*found, 'cliff.toml is missing: git-cliff would apply its default rules, which release docs: commits']
    found += break_findings(tag, release[1])
    if is_first_major(version):
        return found
    return [*found, *cliff_findings(tag, release[1])]


def is_first_major(version: str) -> bool:
    """1.0.0 while every final tag but v1.0.0 is 0.x: the step to 1.0 is declared, not computed, since at 0.x
    git-cliff gives a break a minor (decision 009, section 13). A tag v1.0.0 elsewhere is refused as burnt."""
    finals = [t for t in git('tag', '--list').split() if FINAL_TAG.match(t) and t != 'v1.0.0']
    return version == '1.0.0' and all(t.startswith('v0.') for t in finals)


def numbers(tag: str) -> tuple[int, ...]:
    return tuple(int(part) for part in tag[1:].split('.'))


def break_findings(tag: str, release: str) -> list[str]:
    """The finding when the public API breaks since the newest final tag on HEAD's history (``tag`` aside) and the
    release part of the version is below the version the break needs."""
    finals = [t for t in git('tag', '--merged', 'HEAD').split() if FINAL_TAG.match(t) and t != tag]
    if not finals:
        return []
    last = max(finals, key=numbers)
    major, minor, _ = numbers(last)
    needed = (major + 1, 0, 0) if major else (0, minor + 1, 0)
    if numbers(f'v{release}') >= needed:
        return []
    found = check_api.breaks(last, 'HEAD')
    if not found:
        return []
    version = '.'.join(map(str, needed))
    return [
        f'the public API has {len(found)} break(s) since {last} (scripts/check_api.py HEAD {last} lists them), so the '
        f'release needs at least {version}: mark the breaking commit with `!` in its header or a `BREAKING CHANGE:` '
        f'footer and set the version and the CHANGELOG heading to {version}'
    ]


def cliff_findings(tag: str, release: str) -> list[str]:
    """The finding when git-cliff's answer for this commit is an existing tag (nothing releases) or is not
    ``v<release>``, the release part of the version."""
    existing = set(git('tag', '--list').split())
    ignore: list[str] = []
    if tag in git('tag', '--points-at', 'HEAD').split():
        ignore = ['--ignore-tags', f'^{re.escape(tag)}$']
        existing.discard(tag)
    computed = cliff(*ignore, '--bumped-version')
    if computed in existing:  # git-cliff's answer when nothing releases, whatever the version says
        return [
            f'nothing to release: no feat, fix, docs or breaking commit since the last release ({computed}); '
            'release nothing, or merge the change that releases first'
        ]
    if computed != f'v{release}':
        return [
            f'git-cliff computes {computed} for this commit, not v{release}: '
            f'set the version and the CHANGELOG heading to {computed.removeprefix("v")}'
        ]
    return []


def changelog_findings(version: str) -> list[str]:
    text = Path('CHANGELOG.md').read_text(encoding='utf-8')
    try:
        notes = changelog_notes.notes(text, version)
        changelog_notes.check_shape(notes, version)
    except changelog_notes.ShapeError as error:  # the section is there; the message says which line to add
        return [str(error)]
    except changelog_notes.NotesError as error:
        return [f'{error}: write the notes of the release under "## [{version}] - YYYY-MM-DD"']
    heading = re.search(rf'^## \[{re.escape(version)}\] - (\d{{4}}-\d{{2}}-\d{{2}})$', text, re.MULTILINE)
    if not (heading and is_date(heading[1])):
        return [f'CHANGELOG.md: the heading of {version} has no date: write "## [{version}] - YYYY-MM-DD"']
    return []


def is_date(text: str) -> bool:
    try:
        datetime.date.fromisoformat(text)
    except ValueError:
        return False
    return True


def commits_since_published(published: set[str]) -> str:
    """git-cliff's notes from the newest published final tag; unpublished tags are ignored, so they are one section."""
    finals = sorted(
        (t for t in git('tag', '--merged', 'HEAD').split() if FINAL_TAG.match(t)),
        key=numbers,
    )
    unpublished = [t for t in finals if t[1:] not in published]
    start = next((t for t in reversed(finals) if t[1:] in published), None)
    args = ['--ignore-tags', '^(' + '|'.join(re.escape(t) for t in unpublished) + ')$'] if unpublished else []
    return cliff(*args, *([f'{start}..HEAD'] if start else []))


def report(found: list[str]) -> int:
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


def release_run(version: str, published: set[str]) -> int:
    tag = f'v{version}'
    if tagged_elsewhere(tag):
        print(f'{tag} exists on another commit: no release is pending, nothing is checked.')
        answer = cliff('--bumped-version')
        if answer in git('tag', '--list').split():
            print(f'No feat, fix, docs or breaking commit since the last release ({answer}): nothing releases yet.')
        else:
            print(f"git-cliff's next version for the commits since: {answer}")
        return 0
    found = findings(version)
    if version in published:
        found.append(f'{version} is already on PyPI: a version is never published twice')
    if found:
        return report(found)
    source = 'the declared step to 1.0' if is_first_major(version) else "git-cliff's version for this commit"
    print(f'{tag} is {source}, with a dated CHANGELOG section.')
    print('The commits since the last published release, to compare with that section (nothing is checked):')
    print(commits_since_published(published))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a release's version against git-cliff and CHANGELOG.md.")
    modes = parser.add_subparsers(dest='mode', required=True)
    modes.add_parser('release', help='the tag run and the rehearsal').add_argument('pypi', type=Path)
    modes.add_parser('pr', help='a pull request').add_argument('base', help='the base commit')
    args = parser.parse_args(argv)
    version = version_in(INIT.read_text(encoding='utf-8'))
    if args.mode == 'release':
        return release_run(version, set(json.loads(args.pypi.read_text(encoding='utf-8')).get('releases', {})))
    base_version = version_in(git('show', f'{args.base}:{INIT.as_posix()}'))
    for name, found in ((INIT, version), (f'{args.base}:{INIT}', base_version)):
        if not found:
            return report([f"cannot read __version__ in {name}: write `__version__ = 'X.Y.Z'`"])
    if base_version == version:
        print(f"{version} is also the base's version: not a release pull request, nothing to check.")
        return 0
    return report(findings(version))


if __name__ == '__main__':
    sys.exit(main())
