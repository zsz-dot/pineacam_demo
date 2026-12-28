#!/usr/bin/env python3
"""FrameBuffer 单元测试（在设备上跑，不改动演示配置）。

验证：环形缓冲的存取、时间窗口筛选、上限截断。
"""
import sys
import time
import types
import importlib.util

spec = importlib.util.spec_from_file_location(
    "og", "/root/orchard/orchard_guard.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

fb = m.FrameBuffer(max_frames=5, interval_s=0.01)
img = types.SimpleNamespace(save=lambda p, quality=70: open(p, "wb").write(b"JPEGDATA"))

# 1) 推入 8 帧，应只保留最近 5 帧
for i in range(8):
    fb.push(img)
    time.sleep(0.02)
print("buffered frames =", len(fb._buf), "(expect 5)")

# 2) 窗口筛选：before=10 应拿到全部保留帧
w = fb.window(before=10)
print("window(before=10) =", len(w), "(expect 5)")
print("has jpeg bytes =", all(isinstance(d, bytes) and len(d) > 0 for _, d in w))

# 3) after=0 时只取到 now 之前的帧
w2 = fb.window(before=0, after=0)
print("window(before=0,after=0) =", len(w2))

# 4) clear
fb.clear()
print("after clear =", len(fb._buf), "(expect 0)")
