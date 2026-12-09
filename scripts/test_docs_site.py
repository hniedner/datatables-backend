"""The documentation site publishes the listed pages, with links that stay on the site or point at GitHub."""

from pathlib import Path
import re
import subprocess
import tomllib

import pytest

import docs_site

ROOT = Path(__file__).resolve().parent.parent
REPO = 'https://github.com/hniedner/datatables-backend'


def test_the_nav_lists_exactly_the_staged_pages() -> None:
    # A page added to one list only would be staged without a place in the nav, or be a nav entry with no page.
    config = tomllib.loads((ROOT / 'docs' / 'zensical.toml').read_text(encoding='utf-8'))
    nav = [page for entry in config['project']['nav'] for page in entry.values()]
    assert sorted(nav) == sorted(docs_site.PAGES.values())


def test_a_link_to_a_published_page_stays_on_the_site() -> None:
    # The README links by GitHub URL (for PyPI) or relative to the repository root; the guides link relative to docs/.
    readme = (
        f'[usage]: {REPO}/blob/main/docs/usage.md#page-length\n'
        f'See [rules]({REPO}/blob/main/docs/rules.md), [db](docs/databases.md).'
    )
    assert docs_site.rewrite(readme, 'README.md', 'v1.0.0') == (
        '[usage]: usage.md#page-length\nSee [rules](rules.md), [db](databases.md).'
    )
    guide = 'The [README](../README.md#frontends) and [the rules](rules.md#errors).'
    assert docs_site.rewrite(guide, 'docs/usage.md', 'main') == (
        'The [README](index.md#frontends) and [the rules](rules.md#errors).'
    )


def test_a_link_to_a_file_the_site_leaves_out_points_at_github_at_the_ref() -> None:
    text = (
        'See [the PRD](PRD.md#5-stated-differences), [decision 8](decisions/008-total-cache-eviction.md), '
        f'[the examples](../examples/), [the tree]({REPO}/tree/main) and [changes]({REPO}/blob/main/CHANGELOG.md).\n'
        f'[prd]: PRD.md\n![a shot](images/shot.png) ![a badge]({REPO}/blob/main/docs/images/badge.SVG)'
    )
    raw = 'https://raw.githubusercontent.com/hniedner/datatables-backend/v1.0.0/docs/images'
    assert docs_site.rewrite(text, 'docs/usage.md', 'v1.0.0') == (
        f'See [the PRD]({REPO}/blob/v1.0.0/docs/PRD.md#5-stated-differences), '
        f'[decision 8]({REPO}/blob/v1.0.0/docs/decisions/008-total-cache-eviction.md), '
        f'[the examples]({REPO}/tree/v1.0.0/examples), [the tree]({REPO}/tree/v1.0.0) and '
        f'[changes]({REPO}/blob/v1.0.0/CHANGELOG.md).\n'
        f'[prd]: {REPO}/blob/v1.0.0/docs/PRD.md\n![a shot]({raw}/shot.png) ![a badge]({raw}/badge.SVG)'
    )


def test_anchors_external_links_code_and_footnotes_stay_as_they_are() -> None:
    # Code that looks like a link (an index called with an argument) must not become a GitHub URL: a valid URL would
    # pass the strict build unnoticed. A fence ends only at a line holding nothing but a fence (a line opening a nested
    # example does not end it), and a span may use more backticks.
    text = (
        '[here](#errors) [DataTables](https://datatables.net) ![shot](https://example.org/a.jpg) '
        '`handlers[k](arg)` ``a ` handlers[k](arg)``\n\n'
        '```markdown\n```python\nhandlers[k](arg)\n```\n\n[^1]: A footnote.\n'
    )
    assert docs_site.rewrite(text, 'README.md', 'v1.0.0') == text


def test_a_stray_backtick_does_not_hide_the_next_paragraphs_links() -> None:
    # A code span ends with its paragraph, so the GitHub URL in the next one still becomes a link on the site.
    text = f'A stray ` tick.\n\nSee [usage]({REPO}/blob/main/docs/usage.md) and `code`.'
    assert docs_site.rewrite(text, 'README.md', 'v1.0.0') == 'A stray ` tick.\n\nSee [usage](usage.md) and `code`.'


def test_escaped_backticks_and_an_inline_triple_backtick_span_are_not_code() -> None:
    # Neither opens code in CommonMark, so the links after them are real and must reach the site.
    text = (
        f'An escaped \\` [a]({REPO}/blob/main/docs/usage.md) \\`.\n\n'
        '```x``` [b](docs/rules.md)\n\n[c](docs/rules.md)\n```\n'
    )
    assert docs_site.rewrite(text, 'README.md', 'v1.0.0') == (
        'An escaped \\` [a](usage.md) \\`.\n\n```x``` [b](rules.md)\n\n[c](rules.md)\n```\n'
    )


def test_an_existing_output_directory_is_refused_and_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / 'keep.txt').write_text('mine', encoding='utf-8')
    assert docs_site.main([str(tmp_path)]) == 1
    assert 'exists' in capsys.readouterr().err
    assert [p.name for p in tmp_path.iterdir()] == ['keep.txt']


def test_staging_writes_the_config_and_the_rewritten_pages(tmp_path: Path) -> None:
    out = tmp_path / 'out'
    docs_site.stage(out, 'v1.0.0')
    assert (out / 'zensical.toml').read_bytes() == (ROOT / 'docs' / 'zensical.toml').read_bytes()
    assert sorted(p.name for p in (out / 'content').iterdir()) == sorted(docs_site.PAGES.values())


def test_only_the_home_page_gets_the_title_that_says_python_and_datatables_server_side(tmp_path: Path) -> None:
    # A search result shows the page title; the README's own heading is only the package name, and the nav's "Overview".
    # Another page with that title would show it in its own search results.
    out = tmp_path / 'out'
    docs_site.stage(out, 'main')
    title = '---\ntitle: Server-side processing for DataTables in Python\n---\n'
    for source, page in docs_site.PAGES.items():
        text = docs_site.rewrite((ROOT / source).read_text(encoding='utf-8'), source, 'main')
        expected = title + text if page == 'index.md' else text
        assert (out / 'content' / page).read_text(encoding='utf-8') == expected


def test_the_readme_the_package_and_the_site_describe_the_library_alike() -> None:
    # Where a search engine and a new reader look first (#426): an edit to one of the three must reach the others.
    intro = ' '.join((ROOT / 'README.md').read_text(encoding='utf-8').split('\n\n')[1].split())
    readme = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', intro).split('. ')[0] + '.'
    package = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['description']
    site = tomllib.loads((ROOT / 'docs' / 'zensical.toml').read_text(encoding='utf-8'))['project']['site_description']
    assert readme == package == site
    assert all(name in readme for name in ('Python', 'FastAPI', 'SQLAlchemy', 'OpenSearch'))


def test_the_build_is_strict_and_its_failure_is_the_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Without --strict, Zensical only warns about a broken link or anchor and the build passes.
    runs: list[list[str]] = []

    def run(args: list[str], check: bool) -> subprocess.CompletedProcess[bytes]:
        assert not check  # a failed build is the script's exit status, not a traceback
        runs.append(args)
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(subprocess, 'run', run)
    out = tmp_path / 'out'
    assert docs_site.main([str(out), '--ref', 'v1.0.0']) == 1
    assert runs == [['zensical', 'build', '--strict', '--config-file', str(out / 'zensical.toml')]]
    assert 'blob/v1.0.0/docs/PRD.md' in (out / 'content' / 'usage.md').read_text(encoding='utf-8')
