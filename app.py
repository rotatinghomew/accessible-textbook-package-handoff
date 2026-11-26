"""便于常见 Python/WSGI 习惯找到的应用入口。

核心可复用对象：

* ``HandoffService``：无 HTTP 依赖的领域服务；
* ``dispatch``：``(method, path, json_body) -> (status, payload)``；
* ``create_server``：标准库 ``ThreadingHTTPServer``。
"""

from __future__ import annotations

from pathlib import Path

from handoff.http import create_server, dispatch
from handoff.service import HandoffService

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA = ROOT / "data"


def create_app(db_path: str = ":memory:", *, seed: bool = True) -> HandoffService:
    """创建已载入合成资料的领域服务。"""
    return HandoffService(db_path, data_dir=DEFAULT_DATA if seed else None)


def main() -> None:
    import argparse
    import os

    parser = argparse.ArgumentParser(description="启动交接后端")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument(
        "--db", default=os.environ.get("HANDOFF_DB", str(ROOT / "handoff.sqlite3"))
    )
    args = parser.parse_args()
    server = create_server(args.db, host=args.host, port=args.port, data_dir=DEFAULT_DATA)
    print(f"handoff backend listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.service.close()  # type: ignore[attr-defined]
        server.server_close()


app = create_app()

if __name__ == "__main__":
    main()
