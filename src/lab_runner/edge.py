import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, build_opener


class EdgeSession:
    def __init__(self):
        self.process = self.socket = self.temp = None
        self.tab_id = None
        self.sequence = 0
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
        try:
            self.socket.send(json.dumps(dict(id=self.sequence, method=method, params=params)))
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    message = json.loads(self.socket.recv())
                except self.websocket.WebSocketTimeoutException:
                    continue
                if message.get("id") == self.sequence:
                    result = message.get("result", {})
                    if "error" in message or result.get("errorText") or result.get("exceptionDetails"):
                        raise RuntimeError(f"Edge 命令失败：{method}")
                    return result
        except self.websocket.WebSocketException:
            raise RuntimeError("专用 Edge 标签页连接中断") from None
        raise RuntimeError(f"Edge 命令超时：{method}")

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
