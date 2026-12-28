import argparse
import json
import sys
from pathlib import Path

from .config import Config, DEFAULT_PROMPT, add_experiment, experiments, redact_url
from .documents import read
from .foundry import FoundryClient
from .runner import RunLimits, demo, run
from .runtime import MAX_WAIT_SECONDS
from .windows import WindowsDriver


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="lab", description="命令行视觉实验自动化；不使用 Playwright 或远程 DOM")
    subs = root.add_subparsers(dest="command", required=True)
    subs.add_parser("list", help="列出实验名称")
    add = subs.add_parser("add", help="保存命名实验到被 Git 忽略的本地配置")
    add.add_argument("name")
    add.add_argument("--url")
    add.add_argument("--window")
    add.add_argument("--prompt")
    add.add_argument("--doc", action="append", default=[])
    report = subs.add_parser("report", help="查看最近一次报告，或指定报告路径")
    report.add_argument("path", nargs="?")
    subs.add_parser("windows", help="列出已打开的浏览器窗口")
    doctor = subs.add_parser("doctor", help="检查 Azure CLI 用户身份或 Azure Managed Identity")
    doctor.add_argument("--auth", choices=["auto", "cli", "managed-identity"], help="指定认证方式")
    capture = subs.add_parser("capture", help="只截图，不调用 Foundry")
    capture.add_argument("--window", help="浏览器窗口标题的一部分")
    capture.add_argument("--output", default="capture.png")
    capture.add_argument("--redact-top", type=int, default=110, help="遮住浏览器顶部像素以隐藏地址栏；0 为不遮挡")
    live = subs.add_parser("run", help="用提示词与文档驱动真实 Foundry Computer Use")
    live.add_argument("name", nargs="?", default="custom", help="命名实验；也可直接传入实验 URL")
    live.add_argument("--prompt", help="要执行的提示词；也可使用已命名实验的默认提示词")
    live.add_argument("--doc", action="append", default=[], help="本地文档路径；可重复，或用 screen 只读右侧画面")
    live.add_argument("--doc-text", help="直接传入操作文档文字")
    live.add_argument("--url", help="实验链接；未找到指定窗口时打开")
    live.add_argument("--window", help="浏览器标题的一部分；用 lab windows 查看")
    live.add_argument("--endpoint", help="Foundry Responses 端点或项目端点")
    live.add_argument("--model", "--deployment", dest="model", help="实际 Foundry 模型部署名")
    live.add_argument("--agent", help="可选：使用已存在的 Foundry Agent，不会创建 Agent")
    live.add_argument("--auth", choices=["auto", "cli", "managed-identity"], help="auto：本机 Azure CLI，Azure 主机 Managed Identity")
    live.add_argument("--gateway", help="Azure 托管的网关 URL")
    live.add_argument("--read-only", action="store_true", help="只允许截图和等待")
    live.add_argument("--confirm-each", action="store_true", help="每个动作均需终端确认")
    live.add_argument("--save-screenshots", action="store_true", help="明确允许保存原始截图")
    live.add_argument("--redact-top", type=int, default=110, help="遮住浏览器顶部像素以隐藏地址栏；0 为不遮挡")
    live.add_argument("--step-timeout-seconds", type=float, default=900, help="单步骤时限")
    live.add_argument("--request-timeout-seconds", type=float, default=120, help="单次 Foundry 请求时限")
    live.add_argument("--max-wait-seconds", type=float, default=MAX_WAIT_SECONDS, help="AI 单次等待上限，最大 120 秒；不是固定等待")
    live.add_argument("--max-actions", type=int, default=500, help="单次实验操作动作上限（不含等待/截图）")
    live.add_argument("--max-actions-per-step", type=int, default=100, help="单步骤操作动作上限（不含等待/截图）")
    live.add_argument("--max-step-retries", type=int, default=3, help="每步骤恢复次数上限")
    live.add_argument("--max-empty-refreshes", type=int, default=3, help="无动作/无结论的连续刷新上限")
    offline = subs.add_parser("demo", help="离线演示；打开自带页面并真实点击，不调用 Foundry")
    offline.add_argument("--save-screenshots", action="store_true")
    gateway = subs.add_parser("gateway", help="在支持 Managed Identity 的 Azure 计算资源上运行网关")
    gateway.add_argument("--host", default="127.0.0.1")
    gateway.add_argument("--port", type=int, default=8765)
    return root


def config(args) -> Config:
    current = Config.from_env()
    return Config(
        endpoint=getattr(args, "endpoint", None) or current.endpoint,
        model=getattr(args, "model", None) or current.model,
        agent=getattr(args, "agent", None) or current.agent,
        client_id=current.client_id,
        gateway=getattr(args, "gateway", None) or current.gateway,
        gateway_token=current.gateway_token,
        auth=getattr(args, "auth", None) or current.auth,
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    try:
        if args.command == "list":
            for name, item in experiments().items():
                print(f"{name}: {item.get('description', item.get('title', ''))}")
            return 0
        if args.command == "add":
            item = {key: value for key, value in {"url": args.url, "title": args.window,
                                                   "prompt": args.prompt, "doc": args.doc}.items() if value}
            if not item:
                raise ValueError("请至少提供 --url、--window、--prompt 或 --doc")
            path = add_experiment(args.name, item)
            print(f"已保存实验 {args.name}：{path}")
            return 0
        if args.command == "report":
            if args.path:
                path = Path(args.path)
            else:
                reports = sorted(Path("runs").glob("*/report.json"), key=lambda p: p.stat().st_mtime)
                if not reports:
                    raise ValueError("尚无报告")
                path = reports[-1]
            print(json.dumps(json.loads(path.read_text(encoding="utf-8")), ensure_ascii=False, indent=2))
            return 0
        if args.command == "doctor":
            print(FoundryClient(config(args)).identity_check())
            return 0
        if args.command == "gateway":
            from .gateway import serve
            serve(config(args), args.host, args.port)
            return 0
        driver = WindowsDriver(getattr(args, "redact_top", 110))
        if args.command == "windows":
            windows = driver.windows()
            if not windows:
                print("未找到可见浏览器窗口")
            for window in windows:
                print(f"{window.hwnd}: {window.process}: {window.title}")
            return 0
        if args.command == "capture":
            window = driver.select(args.window)
            driver.focus(window)
            screen = driver.capture(window)
            Path(args.output).write_bytes(screen.png)
            print(f"已保存 {args.output} ({screen.width}x{screen.height})")
            return 0
        if args.command == "demo":
            status, path = demo(driver, args.save_screenshots)
            print(f"离线演示（未调用 Foundry）：{status}；报告：{path}")
            return 0 if status == "passed" else 1
        if args.command == "run":
            if args.name.startswith(("https://", "http://")):
                if args.url and args.url != args.name:
                    raise ValueError("位置参数和 --url 提供了不同的实验链接")
                args.url = args.name
                args.name = "custom"
            item = experiments().get(args.name, {})
            url = args.url or item.get("url")
            prompt = args.prompt or item.get("prompt") or (DEFAULT_PROMPT if url else None)
            if not prompt:
                raise ValueError("请提供实验 URL、--prompt 或已配置实验名")
            if args.name == "demo" and not args.prompt and not args.url:
                status, path = demo(driver, args.save_screenshots)
                print(f"离线演示（未调用 Foundry）：{status}；报告：{path}")
                return 0 if status == "passed" else 1
            documents = args.doc or item.get("doc", ["screen"])
            if isinstance(documents, str):
                documents = [documents]
            doc = read(documents)
            if args.doc_text:
                doc = args.doc_text if not args.doc and not item.get("doc") else doc + "\n\n" + args.doc_text
            if url:
                print(f"实验页面：{redact_url(url)}")
            limits = RunLimits(
                step_timeout_seconds=args.step_timeout_seconds,
                request_timeout_seconds=args.request_timeout_seconds,
                max_wait_seconds=args.max_wait_seconds,
                max_actions=args.max_actions,
                max_actions_per_step=args.max_actions_per_step,
                max_step_retries=args.max_step_retries,
                max_empty_refreshes=args.max_empty_refreshes,
            )
            status, path = run(config(args), driver, prompt, doc, args.name, args.window or item.get("title"),
                               url, read_only=args.read_only, confirm_each=args.confirm_each,
                               save_screenshots=args.save_screenshots, limits=limits)
            print(f"{status}；报告：{path}")
            if status != "passed":
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("output"):
                    print(f"原因：{data['output']}", file=sys.stderr)
            return 0 if status == "passed" else 1
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已取消", file=sys.stderr)
        return 130
    return 1
