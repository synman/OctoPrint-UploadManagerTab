"""The README's Dependencies section names every package that pyproject.toml declares."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def declared():
    text = (ROOT / "pyproject.toml").read_text()
    lists = re.findall(r"^(?:requires|dependencies|test) = \[(.*?)\]", text, re.S | re.M)
    return {re.match(r"[\w.-]+", item).group().lower() for block in lists for item in re.findall(r'"([^"]+)"', block)}


def test_dependencies_section_names_every_declared_package():
    section = (ROOT / "README.md").read_text().split("\n## Dependencies\n", 1)[1].split("\n## ", 1)[0].lower()
    names = declared()
    assert {"setuptools", "playwright", "pytest"} <= names  # the parser still reads the file
    assert not {name for name in names if name not in section}
