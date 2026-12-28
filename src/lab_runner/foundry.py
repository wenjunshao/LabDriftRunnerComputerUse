import json
import os
import shutil
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from .config import Config


class FoundryError(RuntimeError):
    pass


def _credential(config: Config):
    try:
        from azure.identity import AzureCliCredential, ManagedIdentityCredential
    except ImportError as exc:
        raise FoundryError("缺少 Azure SDK；请运行 python -m pip install -e .") from exc
    mode = config.auth.casefold()
    if mode not in {"auto", "cli", "managed-identity"}:
        raise FoundryError("FOUNDRY_AUTH 仅支持 auto、cli 或 managed-identity")
    if mode == "managed-identity" or (mode == "auto" and (config.client_id or os.environ.get("IDENTITY_ENDPOINT") or os.environ.get("MSI_ENDPOINT"))):
        return ManagedIdentityCredential(client_id=config.client_id) if config.client_id else ManagedIdentityCredential()
    if mode == "cli" or mode == "auto":
        if shutil.which("az"):
            return AzureCliCredential(process_timeout=30)
        if mode == "cli":
            raise FoundryError("未找到 Azure CLI；请先安装 Azure CLI 并运行 az login")
        return ManagedIdentityCredential()


def auth_label(config: Config) -> str:
    return "Azure CLI 用户身份（az login）" if type(_credential(config)).__name__ == "AzureCliCredential" else "Managed Identity"


def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def endpoint_options(endpoint: str) -> tuple[str, dict[str, str]]:
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.netloc:
        raise FoundryError("Foundry 端点必须是 HTTPS URL")
    path = parsed.path.rstrip("/")
    if path.endswith("/responses"):
        path = path[:-len("/responses")]
    if not path.endswith("/openai") and "/openai/" not in path:
        raise FoundryError("模型端点必须包含 /openai 或 /openai/v1；项目端点请使用 /api/projects/...")
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    return urlunsplit((parsed.scheme, parsed.netloc, path.rstrip("/") + "/", "", "")), query


class FoundryClient:
    def __init__(self, config: Config):
        self.config = config
        if config.agent and "/api/projects/" not in urlsplit(config.endpoint).path:
            raise FoundryError("使用已存在的 Agent 时，请显式提供 /api/projects/ 项目端点")
        if config.gateway:
            if not config.gateway_token:
                raise FoundryError("使用网关必须设置 LAB_GATEWAY_TOKEN；它不用于 Foundry 授权")
            if not config.gateway.startswith("https://") and not config.gateway.startswith("http://127.0.0.1:"):
                raise FoundryError("网关必须使用 HTTPS；只有本机测试允许 HTTP")

    def request(self, payload: dict) -> dict:
        if self.config.gateway:
            return self.gateway_request(payload)
        return self.direct_request(payload)

    def direct_request(self, payload: dict) -> dict:
        try:
            from azure.ai.projects import AIProjectClient
            from azure.core.exceptions import AzureError
            from azure.identity import get_bearer_token_provider
            from openai import OpenAI, OpenAIError
        except ImportError as exc:
            raise FoundryError("缺少 Azure SDK；请运行 python -m pip install -e .") from exc
        try:
            credential = _credential(self.config)
            if "/api/projects/" in urlsplit(self.config.endpoint).path:
                with AIProjectClient(endpoint=self.config.endpoint, credential=credential) as project:
                    with project.get_openai_client() as client:
                        return _plain(client.responses.create(**payload))
            base_url, query = endpoint_options(self.config.endpoint)
            token = get_bearer_token_provider(credential, "https://ai.azure.com/.default")
            with OpenAI(api_key=token, base_url=base_url, default_query=query) as client:
                return _plain(client.responses.create(**payload))
        except (AzureError, OpenAIError, ValueError, RuntimeError) as exc:
            if isinstance(exc, FoundryError):
                raise
            raise FoundryError(f"Foundry 请求失败：{type(exc).__name__}: {exc}") from exc

    def gateway_request(self, payload: dict) -> dict:
        request = Request(
            self.config.gateway.rstrip("/") + "/responses",
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.config.gateway_token},
            method="POST",
        )
        try:
            with urlopen(request, timeout=120) as response:
                return json.loads(response.read())
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise FoundryError(f"网关返回 {exc.code}: {detail}") from exc
        except (URLError, TimeoutError) as exc:
            raise FoundryError(f"无法连接网关：{exc}") from exc

    def identity_check(self) -> str:
        if self.config.gateway:
            return "网关模式：本机不获取 Foundry 身份；网关必须使用 Managed Identity"
        try:
            from azure.core.exceptions import AzureError
        except ImportError as exc:
            raise FoundryError("缺少 Azure SDK；请运行 python -m pip install -e .") from exc
        try:
            credential = _credential(self.config)
            credential.get_token("https://ai.azure.com/.default")
            return f"{auth_label(self.config)} 可用"
        except (AzureError, ValueError, RuntimeError) as exc:
            if isinstance(exc, FoundryError):
                raise
            hint = "请先运行 az login，并确认当前账号有 Foundry 权限" if self.config.auth.casefold() in {"auto", "cli"} else "请确认 Azure 主机已启用 Managed Identity"
            raise FoundryError(f"Foundry 身份不可用（{hint}）：{type(exc).__name__}: {exc}") from exc


def request_payload(config: Config, input_value: list, instructions: str | None = None,
                    previous: str | None = None) -> dict:
    payload = {"input": input_value, "truncation": "auto"}
    if previous:
        payload["previous_response_id"] = previous
    if config.agent:
        payload["extra_body"] = {"agent_reference": {"name": config.agent, "type": "agent_reference"}}
    else:
        payload["model"] = config.model
        payload["tools"] = [{"type": "computer"}]
    if instructions:
        payload["instructions"] = instructions
    return payload


def response_token_usage(response: dict) -> dict[str, int] | None:
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None

    def count(value):
        return type(value) is int and value >= 0

    input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
    if not count(input_tokens) or not count(output_tokens):
        return None
    result = {"input_tokens": input_tokens, "output_tokens": output_tokens,
              "total_tokens": input_tokens + output_tokens}
    for details, key in (("input_tokens_details", "cached_tokens"), ("output_tokens_details", "reasoning_tokens")):
        values = usage.get(details)
        value = values.get(key) if isinstance(values, dict) else None
        if count(value):
            result[key] = value
    return result


def response_parts(response: dict) -> tuple[list[dict], str]:
    calls = []
    texts = []
    for item in response.get("output", []):
        if item.get("type") == "computer_call":
            calls.append(item)
        if item.get("type") == "message":
            for content in item.get("content", []):
                if content.get("type") in {"output_text", "text"} and content.get("text"):
                    texts.append(content["text"])
    return calls, "\n".join(texts) or response.get("output_text", "")
