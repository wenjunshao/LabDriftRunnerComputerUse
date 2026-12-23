import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import Config
from .foundry import FoundryClient, FoundryError


def serve(config: Config, host: str, port: int):
    if not config.gateway_token:
        raise ValueError("网关必须设置 LAB_GATEWAY_TOKEN；它只用于本地桥接认证")
    direct = Config(endpoint=config.endpoint, model=config.model, agent=config.agent, client_id=config.client_id,
                    auth="managed-identity")
    client = FoundryClient(direct)

    class Handler(BaseHTTPRequestHandler):
        def send(self, status, body):
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/health":
                self.send(200, {"status": "ok"})
            else:
                self.send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/responses":
                self.send(404, {"error": "not found"})
                return
            token = self.headers.get("Authorization", "")
            if not hmac.compare_digest(token, "Bearer " + config.gateway_token):
                self.send(401, {"error": "invalid bridge token"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 12 * 1024 * 1024:
                    self.send(413, {"error": "request too large"})
                    return
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict) or not isinstance(payload.get("input"), list):
                    self.send(400, {"error": "invalid request"})
                    return
                self.send(200, client.direct_request(payload))
            except (ValueError, json.JSONDecodeError) as exc:
                self.send(400, {"error": str(exc)})
            except FoundryError as exc:
                self.send(502, {"error": str(exc)})

        def log_message(self, fmt, *args):
            print(f"{self.client_address[0]} {fmt % args}")

    with ThreadingHTTPServer((host, port), Handler) as server:
        print(f"Lab Foundry gateway listening on {host}:{port}; Foundry authorization: Managed Identity only")
        server.serve_forever()
