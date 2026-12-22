"""Check that the tests trace to the PRD: standard library only.

A requirement is one PRD section. Its heading is exactly ``#### PRD-X1``, from the line's first column, and the
section runs to the next heading line. It holds the requirement's text, which is one or more lines that do not start
with the Reason or the Priority label (so several paragraphs, a list or a quote are text), then one list item
``- **Reason:** text`` whose further lines are indented by spaces, then as its last line ``- **Priority:** must`` (or
``should`` or ``later``). Blank lines are not counted.

A heading line is any line whose first character after white space is ``#``. The rule is by line, not by Markdown:
a ``#`` line inside a code fence, or a wrapped line of text that starts with ``#``, is a heading line too, so no
line of a requirement's section, its reason's further lines included, has ``#`` as its first character after white
space. A heading line that holds ``PRD-`` and is not a requirement's heading
(another level, indented, with more text) is a finding, so a heading names a requirement id only when it is that
requirement's own. A table line whose first cell starts with ``PRD-``, decorated or linked, which was the layout
before the sections, is a finding too, as is a line that starts with a ``PRD-`` id as a list item or in bold, the
forms a requirement written as neither would take. An id at the start of a plain line is read as prose (a wrapped
sentence), so a requirement written as a plain paragraph is not seen.

A test names a requirement by its id (``PRD-F1``) or by a marker ``SPEC-F1.n``, anywhere in a ``*.py`` file under the
tests directory. A marker names a statement of the specs this project kept until 1.2.0 (``spec/`` in the v1.2.0 tree);
its id names its requirement, and the tests that carry it state the behaviour.

Findings, one line each on stderr, exit status 1:
- a requirement heading or section of the wrong shape, a requirement in table form, as a list item or in bold, a
  requirement id defined twice, or no requirement at all;
- a *must* or *should* requirement of an enforced group that no test names (a *later* one needs none). ``ENFORCED``
  holds the enforced PRD ids or letters; ``--enforce`` replaces it;
- a test naming a requirement the PRD does not hold;
- an ``xfail`` in the tests, or in a ``*.py`` file under each ``--xfail-dirs`` directory (``scripts`` and
  ``examples``, whose names of requirements are not read), that is not a call of a mark with ``strict=True``,
  ``raises=`` and a ``reason`` that names an issue (``#47``): a bare mark, ``pytest.xfail()`` (it cannot be strict)
  and ``xfail`` imported by name are findings too. The mark must omit ``run`` or set it to literal ``True`` and must
  not unpack keywords: a test that never runs cannot produce a strict XPASS. That the issue exists, is still open and
  is the right one is not checked, as that needs GitHub and this check runs offline. A fixed behaviour makes a strict
  xfail fail, and the reviewer reads the rest at each issue close;
- an ``--enforce`` entry (or ``ENFORCED`` one) that is neither a PRD id nor the letter of one.

An unreadable PRD, tests or ``--xfail-dirs`` directory is a usage error (exit status 2).

Usage: trace_check.py [--prd docs/PRD.md] [--tests tests] [--xfail-dirs scripts examples] [--enforce ID ...]
"""

import argparse
import ast
from collections import Counter
from itertools import takewhile
from pathlib import Path
import re
import sys

# PRD ids (`PRD-F25`) or letters (`F`) whose must and should requirements a test must name
ENFORCED = (
    'P',
    'R',
    'O',
    'A',
    'C',
    'D',
    'E',
    'F',
    'M',
    'J',
)
TABLE_ROW = re.compile(r'^\s*\|\s*[*_`~\[]*PRD-')
LISTED = re.compile(r'^\s*(?:(?:[-*+]|\d+[.)])\s+[*_`~\[]*|\*\*|__)PRD-[A-Z]+\d')
HEADING_LINE = re.compile(r'^\s*#')
NAMING_HEADING_LINE = re.compile(r'^\s*#.*PRD-')  # a heading line that holds `PRD-`
HEADING = re.compile(r'^#### (PRD-[A-Z]+\d+)$')
SECTION = re.compile(
    r'(?:(?!- \*\*(?:Reason|Priority):\*\*).+\n)+'
    r'- \*\*Reason:\*\* .+\n(?: +\S.*\n)*'  # \S: a line's spaces match in one way only, or matching is exponential
    r'- \*\*Priority:\*\* (must|should|later)\n'
)
NAMED = re.compile(r'\b(?:PRD-([A-Z]+\d+)\b|SPEC-([A-Z]+\d+)\.\d+)')
ISSUE = re.compile(r'#\d+')


def requirements(name: str, text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """The requirements as (id, priority), and the findings on the PRD's sections."""
    rows: list[tuple[str, str]] = []
    findings: list[str] = []
    lines = list(map(str.rstrip, text.splitlines()))
    for number, line in enumerate(lines, 1):
        if form := _form_finding(line):
            findings.append(f'{name}:{number} {form}')
        if not NAMING_HEADING_LINE.match(line):
            continue
        requirement = _requirement(lines, number)
        if isinstance(requirement, str):
            findings.append(f'{name}:{number} {requirement}')
        else:
            rows.append(requirement)
    return rows, findings


def _form_finding(line: str) -> str | None:
    """What is wrong with a line that writes a requirement in a form other than its heading, if it does."""
    if TABLE_ROW.match(line):
        return 'is a requirement row, not a section'
    if LISTED.match(line):
        return 'starts with a requirement id as a list item or in bold, not as a heading'
    return None


def _requirement(lines: list[str], number: int) -> tuple[str, str] | str:
    """The (id, priority) of the requirement whose heading is line ``number``, or what is wrong with it."""
    heading = HEADING.match(lines[number - 1])
    if not heading:
        return 'is not a requirement heading of the expected shape'
    below = takewhile(lambda after: not HEADING_LINE.match(after), lines[number:])
    if section := SECTION.fullmatch(''.join(f'{part}\n' for part in below if part)):
        return heading[1], section[1]
    return 'is not a requirement section of the expected shape'


def xfail_findings(name: str, text: str) -> list[str]:
    """The xfail uses of a test file that are not a strict mark naming its exception and an issue."""
    tree = ast.parse(text)
    calls = {id(node.func): node for node in ast.walk(tree) if isinstance(node, ast.Call)}
    return [finding for node in ast.walk(tree) if (finding := _xfail_finding(name, node, calls))]


def _xfail_finding(name: str, node: ast.AST, calls: dict[int, ast.Call]) -> str | None:
    """The finding on ``node`` if it names ``xfail``: not called, not a mark, or a mark of the wrong shape."""
    if not isinstance(node, ast.Attribute | ast.Name) or getattr(node, 'attr', getattr(node, 'id', '')) != 'xfail':
        return None
    where = f'{name}:{node.lineno} xfail'
    owner = getattr(node, 'value', None)  # an ast.Name has none
    owner_name = getattr(owner, 'attr', getattr(owner, 'id', None))
    if (call := calls.get(id(node))) is None:
        return f'{where} is not called; write xfail(reason=..., strict=True, raises=...)'
    if owner_name != 'mark':
        return f'{where}() cannot be strict; use a strict mark'
    return _mark_finding(call, where)


def _mark_finding(call: ast.Call, where: str) -> str | None:
    """The first of strict, a run, raises and an issue in the reason that an xfail mark's call lacks."""
    keywords = _keywords(call)
    if _literal(keywords.get('strict')) is not True:
        return f'{where} is not strict'
    if not _runs(keywords):
        return f'{where} must run; omit run or use run=True, without keyword unpacking'
    if 'raises' not in keywords:
        return f'{where} names no expected exception (raises=)'
    if not ISSUE.search(str(_literal(keywords.get('reason')))):
        return f'{where} names no issue'
    return None


def _keywords(call: ast.Call) -> dict[str | None, ast.expr]:
    """A call's keyword arguments by name, a ``**`` unpacking under None."""
    return {keyword.arg: keyword.value for keyword in call.keywords}


def _runs(keywords: dict[str | None, ast.expr]) -> bool:
    """Whether the mark runs its test: no ``run`` or a literal ``run=True``, and no ``**`` (key None), whose keywords
    are unknown."""
    return None not in keywords and _literal(keywords.get('run', ast.Constant(value=True))) is True


def _literal(node: ast.expr | None) -> object:
    """The value a node writes as a literal; None for any other node."""
    return node.value if isinstance(node, ast.Constant) else None


def check(prd_name: str, prd_text: str, tests: list[tuple[str, str]], enforce: list[str]) -> tuple[list[str], str]:
    """The findings, and the success line."""
    rows, findings = requirements(prd_name, prd_text)
    findings += _row_findings(rows)
    priority = dict(rows)
    findings += _enforce_findings(priority, enforce)
    enforced = _enforced(priority, enforce)
    findings += _naming_findings({name: _named(text) for name, text in tests}, priority, enforced)
    findings += [finding for name, text in tests for finding in xfail_findings(name, text)]
    levels = Counter(priority.values())
    summary = (
        f'trace check: {len(priority)} requirements ({levels["must"]} must, {levels["should"]} should, '
        f'{levels["later"]} later), {len(enforced)} enforced, each named by a test'
    )
    return findings, summary


def _row_findings(rows: list[tuple[str, str]]) -> list[str]:
    """The findings on the requirements as a whole: none at all, or an id defined twice."""
    counts = Counter(rid for rid, _ in rows)
    twice = [f'{rid} is defined {count} times in the PRD' for rid, count in counts.items() if count > 1]
    return (['the PRD holds no requirement'] if not rows else []) + twice


def _letter(rid: str) -> str:
    """The group letter of a requirement id: ``F`` for ``PRD-F25``."""
    return rid[4:].rstrip('0123456789')


def _enforce_findings(priority: dict[str, str], enforce: list[str]) -> list[str]:
    """A finding for each enforce entry that is neither a PRD id nor the letter of one."""
    known = priority.keys() | {_letter(rid) for rid in priority}
    return [f'enforce entry {entry} names no PRD id or letter' for entry in enforce if entry not in known]


def _enforced(priority: dict[str, str], enforce: list[str]) -> list[str]:
    """The must and should requirements that ``enforce`` names by id or by letter."""
    return [rid for rid, level in priority.items() if level != 'later' and (rid in enforce or _letter(rid) in enforce)]


def _naming_findings(named: dict[str, set[str]], priority: dict[str, str], enforced: list[str]) -> list[str]:
    """An enforced requirement that no test names, and a requirement a test names that the PRD does not hold."""
    every = set().union(*named.values())
    missing = [f'{rid} is named by no test' for rid in enforced if rid not in every]
    unknown = [
        f'{name} names {rid}, which does not exist'
        for name, ids in named.items()
        for rid in sorted(ids - priority.keys())
    ]
    return missing + unknown


def _named(text: str) -> set[str]:
    """The requirements a test file names, by id or by a ``SPEC-`` marker."""
    return {f'PRD-{prd or spec}' for prd, spec in NAMED.findall(text)}


def _read_inputs(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> tuple[str, list[tuple[str, str]], list[tuple[str, str]]]:
    """The PRD's text, the test files and the other files to scan for xfails as (name, text); an unreadable input is a
    usage error."""
    try:
        prd_text = args.prd.read_text(encoding='utf-8')
        tests = [(path.relative_to(args.tests).as_posix(), text) for path, text in _python(args.tests, parser)]
        others = [(path.as_posix(), text) for directory in args.xfail_dirs for path, text in _python(directory, parser)]
    except (OSError, UnicodeDecodeError) as error:
        parser.error(f'cannot read the input: {error}')
    return prd_text, tests, others


def _python(directory: Path, parser: argparse.ArgumentParser) -> list[tuple[Path, str]]:
    """Each ``*.py`` file under ``directory`` with its text; a missing directory is a usage error."""
    if not directory.is_dir():
        parser.error(f'{directory} is not a directory')
    return [(path, path.read_text(encoding='utf-8')) for path in sorted(directory.rglob('*.py'))]


def main() -> int:
    parser = argparse.ArgumentParser(description='Check that the tests trace to the PRD.')
    parser.add_argument('--prd', type=Path, default=Path('docs/PRD.md'))
    parser.add_argument('--tests', type=Path, default=Path('tests'))
    parser.add_argument('--xfail-dirs', nargs='*', type=Path, default=[Path('scripts'), Path('examples')])
    parser.add_argument('--enforce', nargs='*', default=list(ENFORCED))
    args = parser.parse_args()
    prd_text, tests, others = _read_inputs(args, parser)
    findings, summary = check(args.prd.name, prd_text, tests, args.enforce)
    findings.extend(finding for name, text in others for finding in xfail_findings(name, text))
    for finding in findings:
        print(finding, file=sys.stderr)
    if findings:
        return 1
    print(summary)
    return 0


if __name__ == '__main__':
    sys.exit(main())
