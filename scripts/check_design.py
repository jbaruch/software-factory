"""Check that the published Factory skill contains instructions only."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check(root: Path = ROOT) -> None:
    manifest = (root / "agent-plugin.yaml").read_text()
    artifacts = manifest.split("\nartifacts:\n", 1)[-1]
    if artifacts.split() != ["skills:", "-", "id:", "factory", "path:", "skills/factory"]:
        raise ValueError("The package must declare only the Factory skill")

    skill = root / "skills/factory"
    files = {path.relative_to(skill).as_posix() for path in skill.rglob("*") if path.is_file()}
    if files != {"SKILL.md", "references/model-selection.md"}:
        raise ValueError("The Factory skill must contain only its instructions and model reference")

    for target in re.findall(r"\]\(([^)]+)\)", (skill / "SKILL.md").read_text()):
        if "://" not in target and target not in files:
            raise ValueError(f"Missing Factory skill reference: {target}")


if __name__ == "__main__":
    check()
    print("Design check passed: instructions-only Factory package")
