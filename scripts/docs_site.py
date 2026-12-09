"""Build the documentation site into a new directory: standard library and Zensical (the `docs` group).

``docs_site.py OUT [--ref REF]`` copies ``docs/zensical.toml`` and the published pages (``PAGES``) into ``OUT`` and runs
``zensical build --strict`` there, so a link to a missing page or heading fails the build. The site is ``OUT/site``.
``OUT`` must not exist: the script never deletes or overwrites anything.

The pages are written for GitHub, and two kinds of link change on the way:

- a link to a published page by its GitHub URL (the README's links must work on PyPI) becomes a link inside the site;
- a relative link to a file the site leaves out (the PRD, a decision record, the examples) becomes its GitHub URL at
  ``REF``, the tag the site is built from (default ``main``).

The README is the home page, ``index.md``. Nothing else in a page changes.
"""

import argparse
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
REPO = 'https://github.com/hniedner/datatables-backend'

#: Each published page, by its path in the repository, and its name on the site. The nav in docs/zensical.toml names
#: the same pages; test_docs_site.py checks that the two agree.
PAGES = {
    'README.md': 'index.md',
    'docs/usage.md': 'usage.md',
    'docs/rules.md': 'rules.md',
    'docs/databases.md': 'databases.md',
    'docs/datatables-coverage.md': 'datatables-coverage.md',
}

# A link target in an inline link `](target)`, an image `![..](target)` or a reference definition `[label]: target`,
# without its anchor. A target with whitespace in it is not a link (a code span that happens to hold `](`).
INLINE = re.compile(r'(\]\()([^)\s#]*)(#[^)\s]*)?(\))')
DEFINITION = re.compile(r'^(\[[^\]]+\]:[ \t]+)([^\s#]*)(#\S*)?', re.MULTILINE)
SCHEME = re.compile(r'^[a-z][a-z0-9+.-]*:', re.IGNORECASE)
BLOB = f'{REPO}/blob/main/'


def site_target(target: str, source: str, ref: str) -> str:
    """Return the target a link in the page at repository path ``source`` gets on the site.

    Every page sits at the site's top level, so a page on the site is its bare name. An empty target (an anchor in
    the same page) and an external URL stay as they are, except a GitHub URL of a published page, which becomes the
    page on the site. A relative target becomes the page on the site when it is published, and its GitHub URL at
    ``ref`` otherwise: ``tree`` for a directory (a target ending in ``/``).
    """
    if target.startswith(BLOB) and target.removeprefix(BLOB) in PAGES:
        return PAGES[target.removeprefix(BLOB)]
    if not target or SCHEME.match(target) or target.startswith('/'):
        return target
    path = posixpath.normpath(posixpath.join(posixpath.dirname(source), target))
    if path in PAGES:
        return PAGES[path]
    kind = 'tree' if target.endswith('/') else 'blob'
    return f'{REPO}/{kind}/{ref}/{path}'


def rewrite(text: str, source: str, ref: str) -> str:
    """Return the page ``text`` from repository path ``source`` with every link target as the site needs it."""

    def inline(match: re.Match[str]) -> str:
        return f'{match[1]}{site_target(match[2], source, ref)}{match[3] or ""}{match[4]}'

    def definition(match: re.Match[str]) -> str:
        return f'{match[1]}{site_target(match[2], source, ref)}{match[3] or ""}'

    return DEFINITION.sub(definition, INLINE.sub(inline, text))


def stage(out: Path, ref: str, root: Path = ROOT) -> None:
    """Write the config and the rewritten pages into ``out``, which must not exist."""
    out.mkdir(parents=True)
    shutil.copyfile(root / 'docs' / 'zensical.toml', out / 'zensical.toml')
    content = out / 'content'
    content.mkdir()
    for source, page in PAGES.items():
        text = (root / source).read_text(encoding='utf-8')
        (content / page).write_text(rewrite(text, source, ref), encoding='utf-8')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Build the documentation site into a new directory.')
    parser.add_argument('out', type=Path, help='a directory that does not exist yet')
    parser.add_argument('--ref', default='main', help='the git ref links to files outside the site point at')
    args = parser.parse_args(argv)
    if args.out.exists():
        sys.stderr.write(f'{args.out} exists: name a new directory; this script deletes nothing.\n')
        return 1
    stage(args.out, args.ref)
    config = args.out / 'zensical.toml'
    return subprocess.run(['zensical', 'build', '--strict', '--config-file', str(config)], check=False).returncode


if __name__ == '__main__':
    sys.exit(main())
