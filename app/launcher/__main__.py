# 支持 python -m app.launcher 直接启动入口。

from __future__ import annotations

from app.launcher import main

if __name__ == "__main__":
    raise SystemExit(main())
