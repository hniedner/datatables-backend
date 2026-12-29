"""Check a release before it is built and after: standard library and git only.

``check_dist.py tag TAG`` passes when TAG is ``v`` followed by the version in ``src/datatables_backend/__init__.py``,
the file the build reads it from.

``check_dist.py dist DIR`` passes when DIR holds exactly one sdist and one wheel of that version (and nothing else but
the ``.gitignore`` that ``uv build`` writes there) and:

- no member name appears more than once in the sdist or in the wheel (reading a member by name returns its last
  copy, and which copy an installer keeps depends on its reader);
- each file's metadata states that version, and the ``Requires-Python``, ``License-Expression`` and set of
  ``Requires-Dist`` that the committed ``pyproject.toml`` declares, a requirement of an extra carrying
  ``extra == '<name>'`` as the build writes it (an extra's requirement with a marker of its own, which the build
  writes as ``(<marker>) and extra == '<name>'``, would be a finding: none has one, #237);
- every sdist member lies under ``datatables_backend-<version>/`` and is ``PKG-INFO`` or a file git tracks, so a
  build in a working checkout cannot ship an untracked file;
- no sdist member has ``local``, ``.claude`` or ``CLAUDE.local.md`` as any part of its path, at any depth (``local``
  and ``CLAUDE.local.md`` are untracked, so the rule above covers them too and naming them gives a message that says
  what went wrong; ``.claude/settings.json`` is tracked, so here only this rule catches it, and the sdist ``include``
  list in ``pyproject.toml`` keeps it out of the build);
- neither the sdist nor the wheel holds the adapters (``_adapters``) or their tests, which are unfinished;
- every sdist member but ``PKG-INFO`` is, byte for byte, the file the commit (``HEAD``) holds;
- every wheel member lies under ``datatables_backend/`` or ``datatables_backend-<version>.dist-info/``;
- the wheel's ``datatables_backend/`` holds exactly the files git tracks under ``src/datatables_backend/`` but the
  adapters, each as the commit holds it;
- the wheel's dist-info holds nothing but ``METADATA``, ``WHEEL``, ``RECORD`` and ``licenses/LICENSE``, the last as
  the commit holds ``LICENSE``.

The build writes ``PKG-INFO``, ``METADATA``, ``WHEEL`` and ``RECORD`` itself, so git has nothing to compare them
with: of their content only the fields above are checked. The build writes a requirement in its own spelling, so
two are compared with the package name normalised and, in the rest, white space dropped, ``"`` read as ``'`` and
case ignored.

Findings go to stderr, one line each, with exit status 1. Run it from anywhere inside the checkout.
"""

import argparse
from collections import Counter
import email
from pathlib import Path
from pathlib import PurePosixPath
import re
import subprocess
import sys
import tarfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parent.parent
NAME = 'datatables_backend'
#: Code of the repository that is not finished, so no release holds it (#763)
UNFINISHED = re.compile(r'datatables_backend/_adapters/|tests/[^/]*adapter')
PRIVATE = ('local', '.claude', 'CLAUDE.local.md')
GENERATED = ('METADATA', 'WHEEL', 'RECORD')  # the dist-info files the build writes itself
TWICE = 'appears more than once'


def source_version() -> str:
    text = (ROOT / 'src' / NAME / '__init__.py').read_text(encoding='utf-8')
    (version,) = re.findall(r"^__version__ = '([^']+)'$", text, re.MULTILINE)
    return version


def tracked_files() -> set[str]:
    listed = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], capture_output=True, text=True, check=True)
    return set(listed.stdout.split('\0')) - {''}


def committed(path: str) -> bytes | None:
    """The file as HEAD holds it; None when HEAD holds no such file."""
    shown = subprocess.run(['git', '-C', str(ROOT), 'show', f'HEAD:{path}'], capture_output=True, check=False)
    return shown.stdout if shown.returncode == 0 else None


def repeated(names: list[str]) -> list[str]:
    return sorted(name for name, count in Counter(names).items() if count > 1)


def canonical(name: str) -> str:
    return re.sub(r'[-_.]+', '-', name).lower()


def normal(requirement: str) -> str:
    """A requirement as compared: its name normalised, then the rest without white space, with ``'`` for ``"``."""
    text = requirement.strip()
    name = re.split(r'[^A-Za-z0-9._-]', text, maxsplit=1)[0]
    return canonical(name) + re.sub(r'\s+', '', text.removeprefix(name)).replace('"', "'").lower()


def declared() -> tuple[dict[str, str], str, str]:
    """The committed pyproject.toml's requirements, by their normal form, its Requires-Python and its license."""
    project = tomllib.loads((committed('pyproject.toml') or b'').decode())['project']  # no such file: a KeyError
    extras = [
        f"{r}; extra == '{canonical(e)}'" for e, listed in project['optional-dependencies'].items() for r in listed
    ]
    requirements = [*project['dependencies'], *extras]
    return {normal(r): r for r in requirements}, project['requires-python'], project['license']


def check_tag(tag: str, version: str) -> list[str]:
    return [] if tag == f'v{version}' else [f'the tag {tag} is not v{version}, the version in the source']


def check_metadata(what: str, text: str, version: str) -> list[str]:
    metadata = email.message_from_string(text)
    requirements, python, license_expression = declared()
    wanted = {'Version': version, 'Requires-Python': python, 'License-Expression': license_expression}
    findings = [
        f'{what}: its metadata states {name} {metadata[name]}, not {value}'
        for name, value in wanted.items()
        if re.sub(r'\s+', '', metadata[name] or '') != re.sub(r'\s+', '', value)
    ]
    return findings + _requirement_findings(what, metadata.get_all('Requires-Dist') or [], requirements)


def _requirement_findings(what: str, listed: list[str], requirements: dict[str, str]) -> list[str]:
    """A requirement the metadata lists that pyproject.toml does not declare, and one it declares that the metadata
    lacks, each compared by its normal form."""
    stated = {normal(r): r for r in listed}
    return [
        *(
            f'{what}: its metadata requires {stated[r]}, which pyproject.toml does not declare'
            for r in sorted(stated.keys() - requirements.keys())
        ),
        *(
            f'{what}: its metadata lacks {requirements[r]}, which pyproject.toml declares'
            for r in sorted(requirements.keys() - stated.keys())
        ),
    ]


def check_sdist(path: Path, version: str, tracked: set[str]) -> list[str]:
    prefix = f'{NAME}-{version}/'
    with tarfile.open(path) as archive:
        names = archive.getnames()
        findings = [f'sdist: {name.removeprefix(prefix)} {TWICE}' for name in repeated(names)]
        for name in dict.fromkeys(names):
            content = _content(archive, name)
            inner = name.removeprefix(prefix)
            findings += (
                [f'sdist: {name} is outside {prefix}']
                if inner == name
                else _sdist_member(inner, content, version, tracked)
            )
        if prefix + 'PKG-INFO' not in names:
            findings.append('sdist: no PKG-INFO')
    return findings


def _content(archive: tarfile.TarFile, name: str) -> bytes | None:
    """The bytes of the member ``name`` (its last copy, as a reader by name gets it); None when it is not a regular
    file, which is never read (extractfile would follow a link, or fail on one that leads nowhere)."""
    member = archive.getmember(name)
    return file.read() if member.isfile() and (file := archive.extractfile(member)) else None


def _sdist_member(inner: str, content: bytes | None, version: str, tracked: set[str]) -> list[str]:
    """The findings on one sdist member under the prefix, ``inner`` being its path below it."""
    if inner == 'PKG-INFO':  # not private: its one part is none of PRIVATE
        return check_metadata('sdist', (content or b'').decode(), version)
    if problem := _misplaced(inner, tracked):
        return [f'sdist: {inner} {problem}']
    return [] if content == committed(inner) else [f'sdist: {inner} is not the file as committed']


def _misplaced(inner: str, tracked: set[str]) -> str | None:
    """Why the sdist member at ``inner`` must not be there: it is private, or git does not track it."""
    if set(PurePosixPath(inner).parts) & set(PRIVATE):
        return 'is private and must stay out'
    if UNFINISHED.search(inner):
        return 'is unfinished and must stay out'
    if inner not in tracked:
        return 'is not tracked by git'
    return None


def check_wheel(path: Path, version: str, tracked: set[str]) -> list[str]:
    info = f'{NAME}-{version}.dist-info/'
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        findings = [f'wheel: {name} {TWICE}' for name in repeated(names)]
        for name in dict.fromkeys(names):
            findings += _wheel_member(archive, name, info)
        findings += _missing(names, tracked)
        if info + 'METADATA' in names:
            findings += check_metadata('wheel', archive.read(info + 'METADATA').decode(), version)
        else:
            findings.append('wheel: no METADATA')
    return findings


def _missing(names: list[str], tracked: set[str]) -> list[str]:
    """A finding for each file git tracks under ``src/datatables_backend/`` that the wheel lacks, but the unfinished."""
    package = {p.removeprefix('src/') for p in tracked if p.startswith(f'src/{NAME}/') and not UNFINISHED.search(p)}
    return [f'wheel: {name} is missing' for name in sorted(package - set(names))]


def _wheel_member(archive: zipfile.ZipFile, name: str, info: str) -> list[str]:
    """The finding on one wheel member: where it lies, and, for a file git holds, whether it is the committed one."""
    if name.startswith(f'{NAME}/'):
        return _as_committed(archive, name, f'src/{name}')
    if not name.startswith(info):
        return [f'wheel: {name} is outside {NAME}/ and {info}']
    if name == f'{info}licenses/LICENSE':
        return _as_committed(archive, name, 'LICENSE')
    return (
        [] if name.removeprefix(info) in GENERATED else [f'wheel: {name} is not a file a wheel of this project holds']
    )


def _as_committed(archive: zipfile.ZipFile, name: str, source: str) -> list[str]:
    """The finding when the wheel member ``name`` is not the file ``source`` as the commit holds it."""
    if UNFINISHED.search(name):
        return [f'wheel: {name} is unfinished and must stay out']
    return [] if archive.read(name) == committed(source) else [f'wheel: {name} is not {source} as committed']


def check_dist(directory: Path, version: str, tracked: set[str]) -> list[str]:
    sdist, wheel = f'{NAME}-{version}.tar.gz', f'{NAME}-{version}-py3-none-any.whl'
    found = {path.name for path in directory.iterdir()} - {'.gitignore'}
    if found != {sdist, wheel}:
        return [f'{directory} holds {sorted(found)}, not exactly {sdist} and {wheel}']
    return check_sdist(directory / sdist, version, tracked) + check_wheel(directory / wheel, version, tracked)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Check a release tag, or the built sdist and wheel.')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('tag').add_argument('tag')
    commands.add_parser('dist').add_argument('directory', type=Path)
    args = parser.parse_args(argv)
    version = source_version()
    if args.command == 'tag':
        findings = check_tag(args.tag, version)
    else:
        findings = check_dist(args.directory, version, tracked_files())
    for finding in findings:
        print(finding, file=sys.stderr)
    if not findings:
        print(f'check_dist {args.command}: version {version}, nothing found')
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
