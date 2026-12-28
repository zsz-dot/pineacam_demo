#!/usr/bin/env python3
"""松果 CAM 桌面入口：以标准 MaixPy 应用方式启动果园 Demo。

MaixPy 应用运行时 launcher_daemon 会把屏幕/摄像头让给应用，
所以这里不需要再手动 stop launcher，也没有 VO 占用问题。
真正的业务代码仍在 /root/orchard/orchard_guard.py（独立于应用包，
方便单独更新）。
"""
import os
import runpy
import sys

ORCHARD = os.environ.get("ORCHARD_DIR", "/root/orchard")
sys.path.insert(0, ORCHARD)
os.chdir(ORCHARD)
runpy.run_path(os.path.join(ORCHARD, "orchard_guard.py"), run_name="__main__")
