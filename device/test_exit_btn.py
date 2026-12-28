#!/usr/bin/env python3
"""退出按钮触摸命中测试（在设备上跑，不依赖真实触摸）。

验证 _check_touch 的坐标判定逻辑：右上角退出按钮区域能触发退出，
其他区域触发语音提问。
"""
import sys
import types
import importlib.util

spec = importlib.util.spec_from_file_location("og", "/root/orchard/orchard_guard.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

g = m.OrchardGuard.__new__(m.OrchardGuard)
g.disp_w, g.disp_h = 640, 480
g.exit_requested = False
g.qa_request = types.SimpleNamespace(set=lambda: setattr(g, "_qa_set", True))
g._ts_down = False

bx, by, bw, bh = g._exit_btn_rect()
print("exit button rect:", bx, by, bw, bh)

# 1) 点在按钮中心 -> 应触发退出
g.ts = types.SimpleNamespace(read=lambda: (bx + bw // 2, by + bh // 2, True))
g._check_touch()
print("click exit center -> exit_requested =", g.exit_requested,
      "| qa_set =", getattr(g, "_qa_set", False))

# 2) 松开后再点屏幕中间 -> 应触发提问
g.exit_requested = False
g._ts_down = False
g._qa_set = False
g.ts = types.SimpleNamespace(read=lambda: (320, 300, True))
g._check_touch()
print("click center -> exit_requested =", g.exit_requested,
      "| qa_set =", getattr(g, "_qa_set", False))
