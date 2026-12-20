"""Check that the published Factory skill contains only its declared selector and instructions."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check(root: Path = ROOT) -> None:
    manifest = (root / "agent-plugin.yaml").read_text()
    artifacts = manifest.split("\nartifacts:\n", 1)[-1]
    if artifacts.split() != ["skills:", "-", "id:", "factory", "path:", "skills/factory",
                             "hooks:", "-", "id:", "factory-session-start", "event:", "session-start",
                             "path:", "skills/factory/closeout.py", "args:", "[hook]",
                             "-", "id:", "factory-session-end", "event:", "session-end",
                             "path:", "skills/factory/closeout.py", "args:", "[hook]",
                             "-", "id:", "factory-seats", "event:", "stop",
                             "path:", "skills/factory/seats.py", "args:", "[hook]"]:
        raise ValueError("The package must declare only the Factory skill, its closeout hooks and its seats hook")

    skill = root / "skills/factory"
    files = {path.relative_to(skill).as_posix() for path in skill.rglob("*") if path.is_file()}
    if files != {
        "SKILL.md", "references/model-selection.md", "references/model-ledger.md", "references/specialists.md",
        "budgets.py", "burndown.py", "closeout.py", "dispatch.py", "native_routes.py", "reap.py", "reviewers.py",
        "rules.py", "seats.py", "specialists.py",
    }:
        raise ValueError("The Factory skill must contain only its instructions and selector")

    for target in re.findall(r"\]\(([^)]+)\)", (skill / "SKILL.md").read_text()):
        if "://" not in target and target not in files:
            raise ValueError(f"Missing Factory skill reference: {target}")


if __name__ == "__main__":
    check()
    print("Design check passed: Factory skill and on-demand selector")
