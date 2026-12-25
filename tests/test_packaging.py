"""What PyPI shows: README.en.md without the repository around it, and one version everywhere."""
import re
import tomllib
from pathlib import Path

import rureach

ROOT = Path(__file__).resolve().parent.parent


def test_readme_links_are_absolute():
    """PyPI renders the file alone: links to the other files and the picture must point to GitHub."""
    name = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["readme"]
    assert name == "README.en.md"
    text = (ROOT / name).read_text(encoding="utf-8")
    urls = [m.group(3) for m in re.finditer(r"(!?)\[((?:[^\[\]]|\[[^\]]*\])*)\]\(([^)\s]+)\)", text)]
    assert urls, "no links found: the pattern is broken"
    images = re.findall(r'<img src="([^"]+)"', text)
    assert images == ["https://raw.githubusercontent.com/umbrella-at/rureach/main/docs/alert.png"]
    assert [u for u in urls + images if not u.startswith(("https://", "http://", "mailto:"))] == []


def test_version_is_the_same_in_pyproject_and_package():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == rureach.__version__
