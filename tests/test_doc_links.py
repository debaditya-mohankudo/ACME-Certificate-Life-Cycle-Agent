"""Docs must not point at files or headings that do not exist.

CI skips docs-only pushes (paths-ignore: '**/*.md', 'doc/**'), so this runs as an
ordinary test: relative markdown links (file and #anchor) in README.md and
doc/**/*.md, plus `doc/...` paths cited from code, config, tests and the
ontology/concept store.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MD_FILES = [ROOT / "README.md", *sorted((ROOT / "doc").rglob("*.md"))]
LINK = re.compile(r"\]\(([^)\s]+)\)")
# Optional anchor takes only heading-slug characters, so trailing prose punctuation is not captured.
DOC_CITE = re.compile(r"\bdoc/[A-Za-z0-9_./-]+?\.md(?:#[A-Za-z0-9_-]+)?")
CODE_SUFFIXES = {".py", ".yml", ".yaml", ".json", ".example", ".toml", ".sysml"}
SKIP_DIRS = {".claude", ".git", ".venv", "node_modules", "doc", "__pycache__", ".pytest_cache"}


def _strip_fences(text: str) -> str:
    return re.sub(r"^```.*?^```", "", text, flags=re.S | re.M)


def _slug(heading: str) -> str:
    # GitHub: lowercase, drop punctuation except hyphens/underscores, spaces to hyphens.
    h = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return h.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    out: set[str] = set()
    for line in _strip_fences(path.read_text()).splitlines():
        m = re.match(r"#{1,6}\s+(.*?)\s*#*$", line)
        if m:
            out.add(_slug(m.group(1)))
    return out


def _resolve(src: Path, target: str):
    """Return an error string, or None when file and anchor both resolve.

    Anchors are checked for maintained docs only; doc/history/ is an unmaintained
    archive, where a link must reach a file but its heading slug is not policed.
    """
    path_part, _, anchor = target.partition("#")
    dest = src if not path_part else (src.parent / path_part).resolve()
    if not dest.exists():
        return f"missing file {path_part}"
    if anchor and dest.suffix == ".md" and "history" not in src.relative_to(ROOT).parts and anchor not in _anchors(dest):
        return f"missing heading #{anchor} in {dest.relative_to(ROOT)}"
    return None


def test_markdown_links_resolve():
    errors = []
    for md in MD_FILES:
        if md.name == "WIKI_TEMPLATE.md":  # a template: its links are placeholders
            continue
        for target in LINK.findall(_strip_fences(md.read_text())):
            if re.match(r"^[a-z]+:", target) or target.startswith("/"):
                continue
            err = _resolve(md, target)
            if err:
                errors.append(f"{md.relative_to(ROOT)}: {target} -> {err}")
    assert not errors, "\n".join(errors)


def test_doc_paths_cited_outside_doc_resolve():
    errors = []
    for p in ROOT.rglob("*"):
        if not p.is_file() or SKIP_DIRS & set(p.relative_to(ROOT).parts):
            continue
        if p.suffix not in CODE_SUFFIXES and p.name != ".env.example":
            continue
        if p.name == "test_doc_links.py":
            continue
        try:
            text = p.read_text()
        except UnicodeDecodeError:
            continue
        for cite in DOC_CITE.findall(text):
            err = _resolve(ROOT / "README.md", cite)
            if err:
                errors.append(f"{p.relative_to(ROOT)}: {cite} -> {err}")
    assert not errors, "\n".join(errors)
