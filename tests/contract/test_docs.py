import re

import pytest
import yaml

from tests.support import ROOT


@pytest.mark.parametrize(
    "document",
    [
        "README.md",
        *sorted(str(f.relative_to(ROOT)) for f in (ROOT / "docs").glob("*.md")),
    ],
)
def test_release_links(document):
    source = ROOT / document
    text = source.read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)]+)\)", text)
    links.extend(re.findall(r'(?:src|srcset)="([^"]+)"', text))
    for link in links:
        if link.startswith(("https://", "http://")):
            continue
        location, _, anchor = link.partition("#")
        target = source.parent / location if location else source
        assert target.is_file(), link
        if anchor:
            headings = re.findall(
                r"^#{1,6} (.+)$", target.read_text(encoding="utf-8"), re.MULTILINE
            )
            assert anchor in {
                title.lower().replace(" ", "-") for title in headings
            }, link


def test_skill_paths_and_modules():
    folder = ROOT / ".claude/skills/boss-recruiter"
    entry = folder / "SKILL.md"
    skill = entry.read_text(encoding="utf-8")
    assert yaml.safe_load(skill.split("---", 2)[1])["name"] == folder.name
    assert entry.stat().st_size < 2500
    alias = ROOT / ".agents/skills/boss-recruiter"
    assert (alias / "SKILL.md").samefile(entry)
    modules = re.findall(r"\((references/[^)]+)\)", skill)
    assert len(modules) == 4
    for module in modules:
        assert (folder / module).samefile(alias / module)
        assert (folder / module).stat().st_size > 0
