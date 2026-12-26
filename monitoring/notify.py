import http.client
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


def summary(payload):
    state = {"firing": "告警", "resolved": "恢复"}[payload["status"]]
    labels = payload["groupLabels"]
    name = labels["alertname"]
    level = labels["severity"]
    if not re.fullmatch(r"PC[A-Za-z0-9_]{1,60}", name) or level not in {"warning", "critical"}:
        raise ValueError("无效告警标签")
    n = len(payload["alerts"]) + int(payload.get("truncatedAlerts", 0))
    return f"[PolyCoder · {state}] {level} / {name}，分组内 {n} 条。请查看 Grafana 的 PolyCoder 文件夹。"


def deliver(text):
    mode = os.getenv("PC_NOTIFY_MODE", "console")
    if mode == "console":
        print(text, flush=True)
        return
    if mode != "feishu":
        raise ValueError("不支持的通知目标")
    url = urlsplit(Path("/run/notify/feishu_url").read_text(encoding="utf-8").strip())
    if (url.scheme != "https" or url.netloc != "open.feishu.cn" or url.query or url.fragment
            or not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9-]+", url.path)):
        raise ValueError("通知目标不符合约定")
    data = json.dumps({"msg_type": "text", "content": {"text": text}}).encode()
    connection = http.client.HTTPSConnection(url.hostname, timeout=5)
    try:
        connection.request("POST", url.path, data, {"Content-Type": "application/json"})
        response = connection.getresponse()
        result = json.loads(response.read(8192))
        if response.status != 200 or result.get("code", result.get("StatusCode")) != 0:
            raise RuntimeError("通知被拒绝")
    finally:
        connection.close()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/alerts":
            self.send_error(404)
            return
        try:
            self.connection.settimeout(5)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                raise ValueError("无效长度")
            text = summary(json.loads(self.rfile.read(size)))
        except (ValueError, TypeError, KeyError, OSError):
            self.send_error(400)
            return
        try:
            deliver(text)
        except Exception:
            self.send_error(503, "notification unavailable")
            return
        self.send_response(204)
        self.end_headers()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
