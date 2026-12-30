from pathlib import Path
import sys


def load(root: Path | None = None) -> str:
    root = root or Path(__file__).resolve().parents[2]
    directory = root / "skills"
    if not directory.exists():
        directory = Path(sys.prefix) / "share" / "lab_runner" / "skills"
    path = directory / "experiment-auditor" / "SKILL.md"
    if not path.is_file():
        raise RuntimeError(f"缺少项目 Skill：{path}")
    text = path.read_text(encoding="utf-8")
    if text.startswith("---"):
        _, _, text = text.partition("---\n")[2].partition("---\n")
    return text.strip()
