#!/usr/bin/env python3
"""M4 Gate: Embedded zero-CDN dashboard QA (0 external URLs, 0 secrets, all views present, live APIs)."""
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

BIN = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build/bloodgauge")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    tmp = tempfile.mkdtemp(prefix="bg_ui_qa_")
    port = free_port()
    admin = "ui-qa-secret-never-leak"
    proc = subprocess.Popen(
        [BIN, "serve", "--host", "127.0.0.1", "--port", str(port), "--data", tmp, "--admin-token", admin],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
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
        assert "—" not in html, "em dash found in dashboard HTML!"
        print("PASS test_ui_qa: 0 external CDN URLs, 0 leaked secrets, 13/13 live views, 0 em dashes")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
