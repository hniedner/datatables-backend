"""The release check passes a matching tag and clean artefacts, and names each thing that is wrong with either."""

import io
from pathlib import Path
import subprocess
import tarfile
import tomllib
import zipfile

import pytest

import check_dist

VERSION = check_dist.source_version()
SDIST = f'datatables_backend-{VERSION}'
INFO = f'datatables_backend-{VERSION}.dist-info'


def git(*args: str) -> bytes:
    return subprocess.run(['git', '-C', str(check_dist.ROOT), *args], capture_output=True, check=True).stdout


# The metadata a build of the committed pyproject.toml writes, in hatchling's form: a requirement of an extra carries
# `extra == '<name>'` after its own marker.
PROJECT = tomllib.loads(git('show', 'HEAD:pyproject.toml').decode())['project']
REQUIRES = [
    *PROJECT['dependencies'],
    *(f"{r}; extra == '{extra}'" for extra, listed in PROJECT['optional-dependencies'].items() for r in listed),
]
HEADER = (
    f'Name: x\nVersion: {VERSION}\nLicense-Expression: {PROJECT["license"]}\n'
    f'Requires-Python: {PROJECT["requires-python"]}\n'
)
METADATA = HEADER + ''.join(f'Requires-Dist: {r}\n' for r in REQUIRES)


# The artefacts of a clean build, with every file as the commit holds it.
PACKAGE = (
    git('ls-files', '-z', 'src/datatables_backend', ':!src/datatables_backend/_adapters')
    .decode()
    .rstrip('\0')
    .split('\0')
)
GOOD_SDIST: dict[str, bytes] = {
    f'{SDIST}/PKG-INFO': METADATA.encode(),
    f'{SDIST}/pyproject.toml': git('show', 'HEAD:pyproject.toml'),
}
GOOD_WHEEL: dict[str, bytes] = {
    **{path.removeprefix('src/'): git('show', f'HEAD:{path}') for path in PACKAGE},
    f'{INFO}/METADATA': METADATA.encode(),
    f'{INFO}/WHEEL': b'',
    f'{INFO}/RECORD': b'',
    f'{INFO}/licenses/LICENSE': git('show', 'HEAD:LICENSE'),
}


Members = dict[str, bytes] | list[tuple[str, bytes]]  # a list can hold one name twice


def pairs(members: Members) -> list[tuple[str, bytes]]:
    return list(members.items()) if isinstance(members, dict) else members


def write_sdist(path: Path, members: Members) -> None:
    with tarfile.open(path, 'w:gz') as archive:
        for name, content in pairs(members):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))


def write_wheel(path: Path, members: Members) -> None:
    with zipfile.ZipFile(path, 'w') as archive:
        for name, content in pairs(members):
            archive.writestr(name, content)


def build(directory: Path, sdist: Members = GOOD_SDIST, wheel: Members = GOOD_WHEEL) -> Path:
    write_sdist(directory / f'{SDIST}.tar.gz', sdist)
    write_wheel(directory / f'datatables_backend-{VERSION}-py3-none-any.whl', wheel)
    return directory


def without(members: dict[str, bytes], name: str) -> dict[str, bytes]:
    return {key: content for key, content in members.items() if key != name}


def test_tag_of_the_source_version_passes(capsys: pytest.CaptureFixture[str]) -> None:
    assert check_dist.main(['tag', f'v{VERSION}']) == 0
    assert capsys.readouterr().out == f'check_dist tag: version {VERSION}, nothing found\n'


@pytest.mark.parametrize('tag', [VERSION, f'v{VERSION}.post1', f'V{VERSION}', 'v', 'main'])
def test_any_other_tag_fails(tag: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert check_dist.main(['tag', tag]) == 1
    assert capsys.readouterr().err == f'the tag {tag} is not v{VERSION}, the version in the source\n'


def test_clean_artefacts_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / '.gitignore').write_text('*\n')  # `uv build` writes one
    assert check_dist.main(['dist', str(build(tmp_path))]) == 0
    captured = capsys.readouterr()
    assert captured.err == ''
    assert captured.out == f'check_dist dist: version {VERSION}, nothing found\n'


@pytest.mark.parametrize(
    ('member', 'finding'),
    [
        ('local/notes.md', 'local/notes.md is private and must stay out'),
        ('.claude/settings.json', '.claude/settings.json is private and must stay out'),
        ('CLAUDE.local.md', 'CLAUDE.local.md is private and must stay out'),
        ('src/local/x.py', 'src/local/x.py is private and must stay out'),
        (
            'src/datatables_backend/_adapters/table.py',
            'src/datatables_backend/_adapters/table.py is unfinished and must stay out',
        ),
        ('tests/test_adapters.py', 'tests/test_adapters.py is unfinished and must stay out'),
        ('untracked-scratch.txt', 'untracked-scratch.txt is not tracked by git'),
    ],
)
def test_sdist_member_that_must_stay_out_fails(
    member: str, finding: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build(tmp_path, sdist={**GOOD_SDIST, f'{SDIST}/{member}': b''})
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == f'sdist: {finding}\n'


def test_sdist_member_outside_its_directory_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    build(tmp_path, sdist={**GOOD_SDIST, 'pyproject.toml': b''})
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == f'sdist: pyproject.toml is outside {SDIST}/\n'


def test_sdist_member_that_differs_from_the_commit_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    changed = GOOD_SDIST[f'{SDIST}/pyproject.toml'] + b'# added by the build\n'
    build(tmp_path, sdist={**GOOD_SDIST, f'{SDIST}/pyproject.toml': changed})
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == 'sdist: pyproject.toml is not the file as committed\n'


def test_sdist_member_that_is_a_link_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A symlink by a tracked file's name has no content to compare: it is refused, never read as the file."""
    build(tmp_path)
    with tarfile.open(tmp_path / f'{SDIST}.tar.gz', 'w:gz') as archive:
        for name, content in GOOD_SDIST.items():
            info = tarfile.TarInfo(name)
            if name.endswith('pyproject.toml'):
                info.type, info.linkname = tarfile.SYMTYPE, '../../pyproject.toml'
                archive.addfile(info)
            else:
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == 'sdist: pyproject.toml is not the file as committed\n'


def test_sdist_member_that_appears_twice_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The altered copy comes first and the committed one last: reading the member by name returns the last.
    name = f'{SDIST}/pyproject.toml'
    build(tmp_path, sdist=[(name, GOOD_SDIST[name] + b'# added by the build\n'), *GOOD_SDIST.items()])
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == 'sdist: pyproject.toml appears more than once\n'


def test_wheel_member_that_appears_twice_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    name = 'datatables_backend/cache.py'
    with pytest.warns(UserWarning, match='Duplicate name'):  # zipfile's own warning when it writes one
        build(tmp_path, wheel=[(name, GOOD_WHEEL[name] + b'# added by the build\n'), *GOOD_WHEEL.items()])
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == f'wheel: {name} appears more than once\n'


def test_wheel_member_outside_the_package_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    build(tmp_path, wheel={**GOOD_WHEEL, 'tests/__init__.py': b''})
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == f'wheel: tests/__init__.py is outside datatables_backend/ and {INFO}/\n'


@pytest.mark.parametrize(
    ('member', 'source'),
    [
        ('datatables_backend/cache.py', 'src/datatables_backend/cache.py'),
        ('datatables_backend/added.py', 'src/datatables_backend/added.py'),  # the commit holds no such file
        (f'{INFO}/licenses/LICENSE', 'LICENSE'),
    ],
)
def test_wheel_member_that_differs_from_the_commit_fails(
    member: str, source: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build(tmp_path, wheel={**GOOD_WHEEL, member: GOOD_WHEEL.get(member, b'') + b'# added by the build\n'})
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == f'wheel: {member} is not {source} as committed\n'


def test_wheel_with_unfinished_code_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The adapters as the commit holds them: a release has nothing that nobody tried to break."""
    table = 'datatables_backend/_adapters/table.py'
    build(tmp_path, wheel={**GOOD_WHEEL, table: git('show', f'HEAD:src/{table}')})
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == f'wheel: {table} is unfinished and must stay out\n'


def test_wheel_without_a_file_of_the_package_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    build(tmp_path, wheel=without(GOOD_WHEEL, 'datatables_backend/cache.py'))
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == 'wheel: datatables_backend/cache.py is missing\n'


def test_wheel_with_another_file_in_its_dist_info_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    build(tmp_path, wheel={**GOOD_WHEEL, f'{INFO}/entry_points.txt': b'[console_scripts]\nx = y:z\n'})
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == f'wheel: {INFO}/entry_points.txt is not a file a wheel of this project holds\n'


def both(metadata: str) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """A clean sdist and wheel whose PKG-INFO and METADATA are ``metadata``."""
    return {**GOOD_SDIST, f'{SDIST}/PKG-INFO': metadata.encode()}, {**GOOD_WHEEL, f'{INFO}/METADATA': metadata.encode()}


def line(requirement: str) -> str:
    return f'Requires-Dist: {requirement}\n'


# A plain requirement, one with a marker and one of an extra, as pyproject.toml declares them today
PLAIN = next(r for r in PROJECT['dependencies'] if ';' not in r)
MARKED = next(r for r in PROJECT['dependencies'] if ';' in r)
EXTRA = next(r for r in REQUIRES if 'extra ==' in r)


def test_metadata_in_the_builds_own_spelling_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Hatchling writes a name in lower case, and spacing and quotes of its own."""
    spelled = MARKED[0].upper() + MARKED[1:].replace(' ', '').replace("'", '"').replace(';', ' ; ')
    build(tmp_path, *both(METADATA.replace(line(MARKED), line(spelled))))
    assert check_dist.main(['dist', str(tmp_path)]) == 0
    assert capsys.readouterr().err == ''


@pytest.mark.parametrize(
    ('change', 'finding'),
    [
        # a changed floor, marker or extra: the metadata requires one thing and lacks another
        *(
            (
                (line(declared), line(built)),
                f'its metadata requires {built}, which pyproject.toml does not declare\n'
                f'{{what}}: its metadata lacks {declared}, which pyproject.toml declares',
            )
            for declared, built in (
                (PLAIN, f'{PLAIN}.1'),
                (MARKED, f"{MARKED} and os_name == 'nt'"),
                (EXTRA, EXTRA.partition(';')[0]),
            )
        ),
        ((line(PLAIN), ''), f'its metadata lacks {PLAIN}, which pyproject.toml declares'),
        (
            (line(PLAIN), line(PLAIN) + line('Added.Package>=1')),
            'its metadata requires Added.Package>=1, which pyproject.toml does not declare',
        ),
        (
            (f'Requires-Python: {PROJECT["requires-python"]}\n', 'Requires-Python: >=3.11\n'),
            f'its metadata states Requires-Python >=3.11, not {PROJECT["requires-python"]}',
        ),
        (
            (f'Requires-Python: {PROJECT["requires-python"]}\n', ''),
            f'its metadata states Requires-Python None, not {PROJECT["requires-python"]}',
        ),
        (
            (f'License-Expression: {PROJECT["license"]}\n', 'License-Expression: Apache-2.0\n'),
            f'its metadata states License-Expression Apache-2.0, not {PROJECT["license"]}',
        ),
    ],
)
def test_metadata_that_differs_from_pyproject_fails(
    change: tuple[str, str], finding: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = METADATA.replace(*change)
    assert changed != METADATA
    build(tmp_path, *both(changed))
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    sdist, wheel = (f'{what}: ' + finding.format(what=what) for what in ('sdist', 'wheel'))
    assert capsys.readouterr().err == f'{sdist}\n{wheel}\n'


def test_metadata_of_another_version_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    build(tmp_path, *both(METADATA.replace(f'Version: {VERSION}\n', 'Version: 9.9.9\n')))
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == (
        f'sdist: its metadata states Version 9.9.9, not {VERSION}\n'
        f'wheel: its metadata states Version 9.9.9, not {VERSION}\n'
    )


def test_missing_metadata_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    build(
        tmp_path,
        sdist=without(GOOD_SDIST, f'{SDIST}/PKG-INFO'),
        wheel=without(GOOD_WHEEL, f'{INFO}/METADATA'),
    )
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    assert capsys.readouterr().err == 'sdist: no PKG-INFO\nwheel: no METADATA\n'


@pytest.mark.parametrize('change', ['no wheel', 'no sdist', 'second sdist', 'other version', 'stray file'])
def test_anything_but_one_sdist_and_one_wheel_of_the_version_fails(
    change: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build(tmp_path)
    sdist = tmp_path / f'{SDIST}.tar.gz'
    wheel = tmp_path / f'datatables_backend-{VERSION}-py3-none-any.whl'
    if change == 'no wheel':
        wheel.unlink()
    elif change == 'no sdist':
        sdist.unlink()
    elif change == 'second sdist':
        write_sdist(tmp_path / 'datatables_backend-9.9.9.tar.gz', GOOD_SDIST)
    elif change == 'other version':
        sdist.rename(tmp_path / 'datatables_backend-9.9.9.tar.gz')
        wheel.rename(tmp_path / 'datatables_backend-9.9.9-py3-none-any.whl')
    else:
        (tmp_path / 'notes.txt').write_text('')
    assert check_dist.main(['dist', str(tmp_path)]) == 1
    holds = sorted(path.name for path in tmp_path.iterdir())
    assert capsys.readouterr().err == f'{tmp_path} holds {holds}, not exactly {sdist.name} and {wheel.name}\n'
