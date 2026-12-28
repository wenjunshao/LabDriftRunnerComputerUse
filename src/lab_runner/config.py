import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


DEFAULT_ENDPOINT = "https://aif-labrunner-prod-wus3.cognitiveservices.azure.com/openai/v1/responses"
DEFAULT_MODEL = "gpt-6.1-terra"
DEFAULT_PROMPT = (
    "按照当前实验页面右侧的操作文档，从当前步骤开始，逐步操作左侧远程虚拟机。"
    "先阅读右侧 Instructions 和当前可见步骤；需要时点击右侧 Next 翻页并继续。"
    "每一步对照文档核验左侧虚拟机的可见结果；如果文档未显示、页面加载中或无法确认，明确阻塞并说明原因。"
)
ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Config:
    endpoint: str = DEFAULT_ENDPOINT
    model: str = DEFAULT_MODEL
    agent: str | None = None
    client_id: str | None = None
    auth: str = "auto"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            endpoint=os.environ.get("FOUNDRY_ENDPOINT", DEFAULT_ENDPOINT),
            model=os.environ.get("FOUNDRY_DEPLOYMENT") or os.environ.get("FOUNDRY_MODEL") or DEFAULT_MODEL,
            agent=os.environ.get("FOUNDRY_AGENT") or None,
            client_id=os.environ.get("AZURE_CLIENT_ID") or None,
            auth=os.environ.get("FOUNDRY_AUTH") or "auto",
        )


def experiments(path: Path | None = None) -> dict[str, dict]:
    path = path or ROOT / "labs.json"
    data: dict[str, dict] = {}
    candidates = (path,) if path.name == "labs.local.json" else (path, path.with_name("labs.local.json"))
    for candidate in candidates:
        if candidate.exists():
            with candidate.open(encoding="utf-8") as stream:
                values = json.load(stream)
            if not isinstance(values, dict):
                raise ValueError("实验注册表必须是 JSON 对象")
            data.update(values)
    for name, item in data.items():
        if not isinstance(name, str) or not isinstance(item, dict):
            raise ValueError("实验配置必须是名称到对象的映射")
    return data


def add_experiment(name: str, item: dict, path: Path | None = None) -> Path:
    path = path or ROOT / "labs.local.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("本地实验注册表必须是 JSON 对象")
    else:
        data = {}
    if name in data:
        raise ValueError(f"实验已存在：{name}；请直接编辑本地配置")
    data[name] = item
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def redact_url(url: str) -> str:
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.netloc else url.split("?", 1)[0]
