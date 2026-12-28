#!/usr/bin/env python3
"""探测：摄像头曝光值与图像亮度，用于自动补光判断。

用法：在设备上（Demo 停止时）运行
    python3 probe_exposure.py
"""
from maix import camera

cam = camera.Camera(640, 480)
img = cam.read()
print("EXPO", cam.exposure(), flush=True)
try:
    st = img.get_statistics()
    print("STATS", st, flush=True)
except Exception as exc:
    print("STATS_ERR", type(exc).__name__, exc, flush=True)
cam.close()
