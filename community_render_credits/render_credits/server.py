"""本地启动入口：python -m render_credits.server --host 127.0.0.1 --port 8080 [--storage state.json]"""

from __future__ import annotations

import argparse

from .http_app import make_server


def main() -> None:
    parser = argparse.ArgumentParser(description="社区渲染赠额服务（本地 HTTP）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--storage",
        default=None,
        help="状态存储文件（JSON）。指定后每次变更原子落盘，用同一路径重启即恢复全部状态"
        "（含未发布草稿、停发状态、历史交片、在线批次预算、租约原到期时间及其结算单）；"
        "不指定则为纯内存运行。",
    )
    parser.add_argument(
        "--lease-ttl",
        type=int,
        default=300,
        help="在线渲染批次租约期限（秒，正整数，默认 300）。到期即释放预留额度、任务可重领。",
    )
    args = parser.parse_args()

    httpd, _ = make_server(
        args.host, args.port, storage_path=args.storage,
        lease_ttl_seconds=args.lease_ttl,
    )
    host, port = httpd.server_address
    print(f"社区渲染赠额服务已启动: http://{host}:{port}")
    print(f"在线批次租约期限: {args.lease_ttl} 秒")
    if args.storage:
        print(f"状态存储: {args.storage}（重启用同一文件即可恢复）")
    else:
        print("状态存储: 内存（--storage 可开启持久化）")
    print("按 Ctrl+C 停止。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
