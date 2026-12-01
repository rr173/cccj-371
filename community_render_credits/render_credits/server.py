"""本地启动入口：python -m render_credits.server --host 127.0.0.1 --port 8080"""

from __future__ import annotations

import argparse

from .http_app import make_server


def main() -> None:
    parser = argparse.ArgumentParser(description="社区渲染赠额服务（本地 HTTP）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    httpd, _ = make_server(args.host, args.port)
    host, port = httpd.server_address
    print(f"社区渲染赠额服务已启动: http://{host}:{port}")
    print("按 Ctrl+C 停止。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
