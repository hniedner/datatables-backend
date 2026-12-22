"""Print one version's release notes from CHANGELOG.md: standard library only.

``changelog_notes.py VERSION`` prints the section ``## [VERSION]`` of ``CHANGELOG.md`` without its heading, up to the
next ``## [`` heading. A GitHub release shows the notes on their own, so the link reference definitions that sit at the
end of the file (``[#71]: https://...``) would not resolve ``[#71]``: the ones the section uses are appended, in the
order the file defines them, and the file's own definitions are never part of the section.

It exits with status 1 and a message on stderr when the section is missing or holds nothing. It does not check the
shape of CONTRIBUTING.md, Releases: the rehearsal runs it on the version in the source even when that is published and
no release is pending, and a section published before the shape was required must still print. ``check_shape`` is the
one rule, and ``check_release.py`` applies it where a release is pending (the release pull request, the rehearsal of
a pending release, the tag run).
``--file`` names another changelog, for the tests. It writes nothing.
"""

import argparse
from itertools import takewhile
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
DEFINITION = re.compile(r'^\[([^\]]+)\]:[ \t]+\S+.*$')
LABEL = re.compile(r'\[([^\[\]]+)\]')


class NotesError(Exception):
    """The changelog has no usable entry for the version."""


class ShapeError(NotesError):
    """The section does not open in the fixed shape of CONTRIBUTING.md, Releases. Only check_release.py raises it."""


#: What a section's opening must hold besides its summary, with an example for the message
LINES = {
    '**Upgrade impact:**': '**Upgrade impact:** none; no change to your code is needed.',
    '**Security:**': '**Security:** none; this release fixes no known vulnerability.',
}


def check_shape(text: str, version: str) -> None:
    """Check that ``text``, the notes of ``version``, opens with a summary, a ``**Upgrade impact:**`` line and a
    ``**Security:**`` line, each at the start of a line with text after it, before the first ``### `` group.

    Raises:
        ShapeError: the first of the three that is missing, with the line to add.
    """
    opening = re.split(r'^### ', text, maxsplit=1, flags=re.MULTILINE)[0]
    first = next(filter(str.strip, opening.splitlines()), '')  # the first line that is not blank
    section = f'CHANGELOG.md: the section "## [{version}]"'
    if not first or first.startswith(tuple(LINES)):
        raise ShapeError(
            f'{section} does not open with a summary: start it with a short paragraph on what changes for adopters, '
            'before the "**Upgrade impact:**" and "**Security:**" lines. See CONTRIBUTING.md, Releases.'
        )
    for marker, example in LINES.items():
        if not re.search(rf'^{re.escape(marker)}[ \t]+\S', opening, re.MULTILINE):
            raise ShapeError(
                f'{section} has no "{marker}" line in its opening (before the first "###"): add one after the '
                f'summary, for example "{example}" See CONTRIBUTING.md, Releases.'
            )


def notes(text: str, version: str) -> str:
    lines = text.splitlines()
    body = '\n'.join(line for line in _section(lines, version) if not DEFINITION.match(line)).strip()
    if not body:
        raise NotesError(f'CHANGELOG.md: the section "## [{version}]" is empty')
    used = _definitions_used(body, lines)
    return body + ('\n\n' + '\n'.join(used) if used else '') + '\n'


def _section(lines: list[str], version: str) -> list[str]:
    """The lines of the one section ``## [version]`` below its heading, up to the next ``## [`` heading."""
    heading = re.compile(rf'^## \[{re.escape(version)}\](?: - .*)?$')
    starts = [i for i, line in enumerate(lines) if heading.match(line)]
    if not starts:
        raise NotesError(f'CHANGELOG.md has no section "## [{version}]"')
    if len(starts) > 1:
        raise NotesError(f'CHANGELOG.md has more than one section "## [{version}]"')
    return list(takewhile(lambda line: not line.startswith('## ['), lines[starts[0] + 1 :]))


def _definitions_used(body: str, lines: list[str]) -> list[str]:
    """The link reference definitions of the file that ``body`` uses, in the order the file defines them."""
    definitions = {m.group(1).lower(): line for line in lines if (m := DEFINITION.match(line))}
    used = [definitions[label.lower()] for label in dict.fromkeys(LABEL.findall(body)) if label.lower() in definitions]
    order = list(definitions.values())
    return sorted(used, key=order.index)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print a version's section of CHANGELOG.md.")
    parser.add_argument('version', help='for example 0.1.0rc3, without the v')
    parser.add_argument('--file', type=Path, default=ROOT / 'CHANGELOG.md')
    args = parser.parse_args(argv)
    try:
        sys.stdout.write(notes(args.file.read_text(encoding='utf-8'), args.version))
    except NotesError as error:
        sys.stderr.write(f'{error}\n')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
