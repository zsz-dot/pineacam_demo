#!/usr/bin/env python3
"""补光灯按钮触摸逻辑单元测试（设备上运行，不依赖真实触摸）。

验证：
1. 点在补光灯按钮内 → 切换模式，不触发语音提问
2. 点在别处 → 触发语音提问
3. 模式循环 auto → on → off → auto
"""
import importlib.util
import types

spec = importlib.util.spec_from_file_location(
    "og", "/root/orchard/orchard_guard.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

g = m.OrchardGuard.__new__(m.OrchardGuard)
g.disp_w, g.disp_h = 640, 480
g.exit_requested = False
g.qa_request = types.SimpleNamespace(set=lambda: setattr(g, "_qa_set", True))
g._ts_down = False
g.cfg = {}
g.show_banner = lambda *a, **k: None
# 关键：测试绝不能碰真实配置文件！
# 之前这里没替换 save_config，一次测试把生产 config.json 冲成了默认值。
m.save_config_value = lambda k, v: True
# 用一个假的 AutoLight 避免真的操作硬件
class FakeLight:
    mode = "auto"
    on = False
    def cycle_mode(self):
        order = ["auto", "on", "off"]
        self.mode = order[(order.index(self.mode) + 1) % 3]
        self.on = self.mode != "off"
        return self.mode
    def label(self):
        return {"auto": "灯·自动", "on": "灯·常亮", "off": "灯·关"}[self.mode]
g.autolight = FakeLight()

lx, ly, lw, lh = g._light_btn_rect()
print("light button rect:", (lx, ly, lw, lh), flush=True)

# 1) 点按钮中心 → 不应触发提问
g.ts = types.SimpleNamespace(read=lambda: (lx + lw // 2, ly + lh // 2, True))
g._check_touch()
print("click light -> mode=%s qa_set=%s exit=%s" % (
    g.autolight.mode, getattr(g, "_qa_set", False), g.exit_requested), flush=True)

# 2) 再点两次 → 模式循环
for _ in range(2):
    g._ts_down = False
    g._check_touch()
print("after 3 clicks -> mode=%s" % g.autolight.mode, flush=True)

# 3) 点屏幕中间 → 触发提问
g._ts_down = False
g._qa_set = False
g.ts = types.SimpleNamespace(read=lambda: (320, 300, True))
g._check_touch()
print("click center -> qa_set=%s" % getattr(g, "_qa_set", False), flush=True)

# 4) 点退出按钮 → 退出
g._ts_down = False
g.exit_requested = False
g.ts = types.SimpleNamespace(read=lambda: (600, 20, True))
g._check_touch()
print("click exit -> exit_requested=%s" % g.exit_requested, flush=True)
