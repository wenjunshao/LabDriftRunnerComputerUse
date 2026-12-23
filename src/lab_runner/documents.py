from html import unescape
from pathlib import Path
import re


def read(sources: list[str]) -> str:
    parts = []
    for source in sources:
        if source.casefold() == "screen":
            continue
        path = Path(source).expanduser()
        if not path.is_file():
            raise ValueError(f"文档不存在：{source}；如需只读右侧画面，请使用 --doc screen")
        text = path.read_text(encoding="utf-8-sig")
        if path.suffix.lower() in {".html", ".htm"}:
            text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
            text = re.sub(r"(?i)<(?:br|/?p|/?div|/?li|/?h[1-6])[^>]*>", "\n", text)
            text = unescape(re.sub(r"<[^>]+>", "", text))
        parts.append(f"[文档 {path.name}]\n{text.strip()}")
    return "\n\n".join(parts) if parts else "文档来自当前浏览器右侧画面；如果不可见，请明确阻塞。"
