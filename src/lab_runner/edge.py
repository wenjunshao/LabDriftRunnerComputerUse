import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, build_opener
from urllib.parse import urlsplit


class EdgeCommandTimeout(RuntimeError):
    pass


class EdgeSession:
    def __init__(self):
        self.process = self.socket = self.temp = None
        self.tab_id = None
        self.sequence = 0
        self.diagnostic = None
        self.opener = build_opener(ProxyHandler({}))

    def open(self):
        try:
            import websocket
        except ImportError:
            raise RuntimeError("请先安装 Edge 启动依赖：python -m pip install -e '.[launch]'") from None
        self.websocket = websocket
        self.temp = TemporaryDirectory(prefix="lab-edge-", ignore_cleanup_errors=True)
        profile = Path(self.temp.name)
        self.process = subprocess.Popen([
            edge_executable(), f"--user-data-dir={profile}", "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
            "--disable-sync", "--disable-features=msEdgeFRE,msEdgeSync,msEdgeOnboarding",
            "--start-maximized", "--new-window", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.process.poll() is None:
            try:
                port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
                self.base = f"127.0.0.1:{port}"
                tabs = self.tabs()
                if len(tabs) == 1 and tabs[0]["url"] == "about:blank":
                    self.attach(tabs[0]["id"])
                    return
            except (OSError, ValueError, IndexError):
                pass
            time.sleep(0.2)
        raise RuntimeError("无法确认专用 Edge 的启动标签页")

    def tabs(self):
        with self.opener.open(f"http://{self.base}/json/list", timeout=2) as response:
            return [t for t in json.load(response) if t.get("type") == "page"]

    def attach(self, tab_id):
        if self.socket:
            self.socket.shutdown()
        self.socket = None
        try:
            self.socket = self.websocket.create_connection(f"ws://{self.base}/devtools/page/{tab_id}",
                                                           timeout=2, suppress_origin=True, http_no_proxy=["127.0.0.1"])
        except self.websocket.WebSocketException:
            raise RuntimeError("无法连接专用 Edge 标签页") from None
        self.tab_id = tab_id

    def command(self, method, **params):
        self.sequence += 1
        started = time.monotonic()
        messages = socket_timeouts = unmatched_replies = 0
        try:
            self.socket.send(json.dumps(dict(id=self.sequence, method=method, params=params)))
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    message = json.loads(self.socket.recv())
                except self.websocket.WebSocketTimeoutException:
                    socket_timeouts += 1
                    continue
                messages += 1
                if message.get("id") == self.sequence:
                    result = message.get("result", {})
                    if "error" in message or result.get("errorText") or result.get("exceptionDetails"):
                        self.command_diagnostic(method, "error", started, messages, socket_timeouts, unmatched_replies)
                        raise RuntimeError(f"Edge 命令失败：{method}")
                    return result
                if "id" in message:
                    unmatched_replies += 1
        except self.websocket.WebSocketException:
            self.command_diagnostic(method, "disconnected", started, messages, socket_timeouts, unmatched_replies)
            raise RuntimeError("专用 Edge 标签页连接中断") from None
        self.command_diagnostic(method, "timeout", started, messages, socket_timeouts, unmatched_replies)
        raise EdgeCommandTimeout(f"Edge 命令超时：{method}")

    def command_diagnostic(self, method, outcome, started, messages, socket_timeouts, unmatched_replies):
        if self.diagnostic is None:
            return
        entry = {
            "event": "edge_command_diagnostic", "method": method, "outcome": outcome,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "messages_received": messages, "socket_timeouts": socket_timeouts,
            "unmatched_replies": unmatched_replies,
            "process_running": self.process.poll() is None if self.process else None,
        }
        try:
            pages = self.tabs()
            tabs = []
            for tab in pages:
                parsed = urlsplit(tab.get("url", ""))
                if parsed.scheme in {"http", "https"}:
                    path = parsed.path.casefold()
                    route = next((name for name in ("labprofile", "labclient", "setup")
                                  if path.startswith(f"/{name}/")), "other")
                    address = {"kind": "web", "host": parsed.hostname, "route": route}
                else:
                    address = {"kind": "blank" if tab.get("url") == "about:blank" else
                               "browser_error" if parsed.scheme in {"chrome-error", "edge-error"} else "other"}
                tabs.append({"attached": tab.get("id") == self.tab_id, **address})
            entry["tabs"] = tabs
        except (OSError, ValueError) as exc:
            entry["tab_probe_error"] = type(exc).__name__
        self.diagnostic(entry)

    def evaluate(self, expression):
        return self.command("Runtime.evaluate", expression=expression, returnByValue=True)["result"].get("value")

    def close(self):
        try:
            if self.process and self.process.poll() is None:
                if self.socket:
                    try:
                        self.command("Browser.close")
                        self.process.wait(timeout=5)
                    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
                        pass
                if self.process.poll() is None:
                    self.process.terminate()
                    self.process.wait(timeout=5)
        finally:
            if self.socket:
                self.socket.shutdown()
            if self.temp:
                self.temp.cleanup()


def edge_executable():
    for root in (os.getenv("ProgramFiles(x86)"), os.getenv("ProgramFiles"), os.getenv("LOCALAPPDATA")):
        if root:
            path = Path(root) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if path.is_file():
                return str(path)
    executable = shutil.which("msedge.exe")
    if executable:
        return executable
    raise RuntimeError("未找到 Microsoft Edge")
