"""
24시간 상시 실행 경량 웹서버 (외부 패키지 불필요, 기본 포트 8080)
- index.html (0817 비밀번호 잠금 포함) 및 data/latest.json 서빙
"""
import http.server
import os
import socketserver
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORT = int(os.getenv("PORT", "8080"))


class NoCacheHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self):
        if self.path.startswith("/data/"):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        super().end_headers()


if __name__ == "__main__":
    with socketserver.TCPServer(("0.0.0.0", PORT), NoCacheHandler) as httpd:
        print(f"Meat Monitor Web Server running on http://0.0.0.0:{PORT}")
        httpd.serve_forever()
