# PyInstaller 单文件打包入口脚本（避免直接指定包目录）。

from app.launcher import main

raise SystemExit(main())
