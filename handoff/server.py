"""本地 HTTP 服务入口。

示例：
    python3 -m handoff.server --db handoff.sqlite3 --seed-data data --port 8765
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from .http import create_server


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="无障碍教材交接后端")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("HANDOFF_DB", str(root / "handoff.sqlite3")))
    parser.add_argument("--seed-data", default=str(root / "data"))
    args = parser.parse_args()

    server = create_server(args.db, host=args.host, port=args.port, data_dir=args.seed_data)
    print(f"handoff backend listening on http://{args.host}:{args.port}")
    print(f"database: {args.db}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.service.close()  # type: ignore[attr-defined]
        server.server_close()


if __name__ == "__main__":
    main()
