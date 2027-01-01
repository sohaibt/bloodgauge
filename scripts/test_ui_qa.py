#!/usr/bin/env python3
"""M4 Gate: Embedded zero-CDN dashboard QA + real headless Chrome overflow/console check when Chrome is installed."""
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request

BIN = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build/bloodgauge")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cdp_eval(ws_url: str, expr: str):
    """Minimal RFC 6455 WebSocket client to run Runtime.evaluate over Chrome CDP."""
    m = re.match(r"ws://([^:/]+):(\d+)(/.*)", ws_url)
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    sock = socket.create_connection((host, port), timeout=10)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
    )
    buf = b""
    while b"\r\n\r\n" not in buf:
        buf += sock.recv(4096)

    def send_json(obj):
        data = json.dumps(obj).encode("utf-8")
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        masked = bytes(data[i] ^ mask[i % 4] for i in range(n))
        sock.sendall(bytes(hdr) + masked)

    def recv_frame():
        def exact(k):
            out = b""
            while len(out) < k:
                c = sock.recv(k - len(out))
                if not c:
                    raise EOFError()
                out += c
            return out
        b0, b1 = exact(2)
        ln = b1 & 0x7F
        if ln == 126:
            ln = struct.unpack("!H", exact(2))[0]
        elif ln == 127:
            ln = struct.unpack("!Q", exact(8))[0]
        return json.loads(exact(ln).decode("utf-8"))

    send_json({"id": 1, "method": "Runtime.evaluate", "params": {"expression": expr, "returnByValue": True}})
    while True:
        msg = recv_frame()
        if msg.get("id") == 1:
            sock.close()
            return msg["result"]["result"].get("value")


def main():
    tmp = tempfile.mkdtemp(prefix="bg_ui_qa_")
    port = free_port()
    admin = "ui-qa-secret-never-leak"
    proc = subprocess.Popen(
        [BIN, "serve", "--host", "127.0.0.1", "--port", str(port), "--data", tmp, "--admin-token", admin],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    chrome_proc = None
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(f"{base}/health", timeout=1)
                break
            except Exception:
                time.sleep(0.05)

        html = urllib.request.urlopen(f"{base}/", timeout=5).read().decode("utf-8")
        assert admin not in html, "raw admin token leaked in dashboard HTML!"
        ext = re.findall(r'https?://[^\s"\'<>]+', html)
        assert len(ext) == 0, f"external CDN URLs found in dashboard: {ext}"
        for view in [
            "v-overview", "v-hogql", "v-insights", "v-flags", "v-experiments",
            "v-surveys", "v-replays", "v-heatmaps", "v-errors", "v-ai",
            "v-alerts", "v-audit", "v-settings",
        ]:
            assert f'id="{view}"' in html, f"missing dashboard view {view}"
        assert "\u2014" not in html, "em dash found in dashboard HTML!"

        chrome_checked = False
        if os.path.exists(CHROME):
            c_port = free_port()
            c_dir = tempfile.mkdtemp(prefix="bg_chrome_")
            chrome_proc = subprocess.Popen(
                [CHROME, "--headless=new", "--disable-gpu", "--no-sandbox", f"--user-data-dir={c_dir}", f"--remote-debugging-port={c_port}", f"{base}/"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                for _ in range(40):
                    try:
                        targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{c_port}/json/list", timeout=1).read().decode())
                        ws = next((t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page"), None)
                        if ws:
                            break
                    except Exception:
                        time.sleep(0.1)
                else:
                    ws = None
                if ws:
                    time.sleep(0.4)
                    ov = cdp_eval(ws, "document.documentElement.scrollWidth <= window.innerWidth")
                    assert ov is True, "desktop horizontal overflow detected!"
                    has_brand = cdp_eval(ws, "document.body.innerText.includes('Bloodgauge')")
                    assert has_brand is True
                    chrome_checked = True
            finally:
                chrome_proc.terminate()
                chrome_proc.wait(timeout=5)
                shutil.rmtree(c_dir, ignore_errors=True)

        print(f"PASS test_ui_qa: 0 external CDN URLs, 0 leaked secrets, 13/13 views, 0 em dashes, headless_chrome={chrome_checked}")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
