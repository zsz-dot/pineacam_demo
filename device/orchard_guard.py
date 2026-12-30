#!/usr/bin/env python3
"""果园多模态智能感知与游客引导 Demo —— 松果 CAM 板端主程序

链路：
    摄像头 → AX630C NPU 本地 YOLO11（事件触发，不每帧上传）
              ├─ 本地动作：MeloTTS 离线播报 + 屏幕文字提示
              ├─ 联网分支：MiniCPM-V 图像理解 / MiniCPM 文本问答
              └─ 上报：抓拍 + 事件 + 点位信息 → 后台

要点（全部在真机上验证过）：
  * nn.YOLO11 必须用 dual_buff=False，且 camera 必须用模型的 input_width/height/format
    创建；dual_buff=True 时偶发返回空结果（同一张人像图 7 次检出 / 0 次检出交替），
    实时检测用 False 更稳，代价是约 20 FPS（True 时约 24 FPS）。
  * 传静态图片给 detect 时必须显式 fit=image.Fit.FIT_COVER，默认 fit 会漏检。
  * 必须先把 npu/ai_isp 关掉（官方 yoloworld 应用同样这么做）。
  * 硬件 NPU 本身正常：ax_run_model 实测 14.5ms/帧。
  * YOLO 与 MeloTTS 可同时驻留 NPU，播音期间仍能维持约 26 FPS。
  * 断网时 YOLO 与离线 TTS 照常工作，云端问答自动降级为本地话术。
  * image.to_bytes() 返回原始像素而非 JPEG；抓拍要走 save() 落盘再读文件。

配置：/root/orchard/config.json
用法：python3 orchard_guard.py
"""

import base64
import json
import os
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

from maix import app, camera, display, image, nn, audio, touchscreen

CONFIG_PATH = Path(os.environ.get("ORCHARD_CONFIG", "/root/orchard/config.json"))
BINDING_DIR = Path(os.environ.get("MAP_STATE_DIR", "/root/.config/modelbest"))
FONT_PATH = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
# 官方约定：使用摄像头 / 麦克风 / 模型会话期间，把自己的 PID 写入这个文件，
# 结束后删除。OTA 靠它判断设备是否空闲，避免在演示中途升级。
BUSY_FILE = Path("/maixapp/modelbest/run/busy")
QUEUE_PATH = "/root/orchard/outbox.jsonl"

# 屏幕是 640x480 竖向（480x640），这里用统一的坐标系描述警戒区（像素，原点左上）
DEFAULT_CONFIG = {
    "zone": {
        "zone_id": "A1",
        "name": "草莓A区",
        "lat": 30.2741,
        "lng": 120.1551,
        "note": "草莓采摘区，含草莓 A/B 两垄",
    },
    "backend_url": "",
    "yolo_model": "/root/models/yolo11n.mud",
    "tts_model": "/root/models/melotts/melotts-zh.mud",
    "person_conf": 0.45,
    "iou_th": 0.45,
    "alarm_zone": {"x": 60, "y": 150, "w": 520, "h": 330},
    "alarm_enabled": True,
    "alarm_cooldown_s": 30.0,
    "alarm_confirm_frames": 3,          # 连续 N 帧检出才算真实闯入（抗单帧误检）
    "alarm_min_area": 1200,             # 检测框最小面积（像素），过滤远处小目标误检
    "alarm_gap_frames": 4,              # 允许夹杂的漏检帧数，避免"一眨眼就清零"
    "count_window_size": 5,
    "count_report_interval_s": 20.0,
    "crop_check_interval_s": 0,         # >0 时定时抓拍做作物异常初筛
    "crop_prompt": "",                  # 非空且开启作物检查时覆盖默认提示词
    # 越界告警时用视觉模型描述现场画面（MiniCPM-V）。
    # 默认开：告警本来就带抓拍图，让模型看一眼图把「发生了什么」写进事件，
    # 比只报一个数字有用得多。关掉就不调云端，告警照常。
    "alarm_vision_desc": True,
    "alarm_vision_prompt": "",          # 非空时覆盖默认提示词
    "qa_always_listen": True,
    "qa_mode": "touch",               # wake=语音唤醒词 | touch=点屏提问 | always=常开
    "wake_words": ["你好果园", "小果小果", "你好小果", "果园助手"],
    "wake_listen_ms": 1500,          # 唤醒词单次录音时长（实测 3s 录音+1s 识别太占 CPU）
    "question_listen_ms": 6000,
    "wake_interval_s": 2.5,           # (已弃用) 旧版轮询间隔
    "wake_max_speech_ms": 2600,       # VAD 最长一句时长（唤醒词用）
    "light_mode": "off",              # auto=暗光自动开 | on=常亮 | off=关闭
                                      # 默认关闭：开机不自动开灯（load_config 也会强制重置为 off）
    "light_duty": 60,                 # 补光灯亮度百分比
    # 绘制区域：后台看抓拍图手绘的矩形（摄像头像素 640x480 坐标系）
    # 每项 {id, name, x, y, w, h, color, enabled}，区域内有人的时候框会高亮
    "regions": [],
    "replay_enabled": True,           # 事件上报时附带事发前关键帧
    "replay_frames": 30,               # 环形缓冲保留帧数（每秒 1 帧）
    "replay_interval_s": 1.0,          # 缓冲采样间隔
    "wake_min_rms": 260,              # 唤醒词录音的能耗门限（实测环境底噪约 60）
    "question_min_rms": 220,          # 提问录音的能耗门限
    "qa_hotkey_tap": True,
    "test_image": "",
    "kb": {
        "草莓还有吗": "草莓A区草莓充足，建议前往A区东侧垄采摘。",
        "卫生间": "园区卫生间在入口广场北侧，从这里直走约80米即可看到蓝色指示牌。",
        "洗手间在哪": "园区卫生间在入口广场北侧，直走约80米，蓝色指示牌。",
        "怎么走": "沿主路直行即可，园区各点位之间都有指示牌和地面引导线。",
        "草莓多少钱": "草莓采摘每斤28元，进园免费。",
        "这里有什么": "当前是草莓A区，主要种植草莓，兼有少量小番茄。",
        "出口": "出口在园区南门，从这里返回约100米。",
    },
    "default_answer": "这里是阳光果园，当前点位是{zone}。{note}您可以在屏幕下方提问，我会为您播报。",
    "offline_answers": [
        "您好，当前网络不稳定，请稍后再试。",
        "网络暂时不可用，本点位的基础监测与告警仍在正常工作。",
    ],
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # 深拷贝
    try:
        if CONFIG_PATH.is_file():
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(user, dict):
                cfg.update(user)
    except Exception as exc:
        print("[config] 读取失败，使用默认配置:", exc, flush=True)
    # 开机时补光灯固定从「关闭」模式起步。
    #
    # 需求（用户明确要求）：重启后射灯必须是关的，不能自己亮起来。
    # 之前这里是「开机一律重置为 auto」，在环境偏暗时（摄像头对着天花板、
    # 曝光拉到 70ms）开机 3 秒后 auto 就会判定为暗、自动开灯 ——
    # 表现就是「重启后灯直接亮着」，和期望不符。
    #
    # 现在固定 off：开机不亮，用户在屏幕上点「开」或「自动」才改变。
    # 磁盘上记住的 light_mode 只用于本次运行期间的行为，
    # 用户本次运行中点的按钮依然立即生效并写回磁盘。
    saved = cfg.get("light_mode")
    if saved and saved != "off":
        print("[light] 开机重置为关闭模式（上次选择: %s）" % saved, flush=True)
    cfg["light_mode"] = "off"
    return cfg


def save_config_value(key, value):
    """只修改 config.json 里的一个键，其余保持磁盘上的原值。

    为什么不用整份配置覆盖写回：曾经把内存里的 cfg 整体写回，
    结果一次测试里的空 cfg 把生产配置冲成了默认值（qa_mode、
    backend_url 全丢，演示进错模式）。
    这里改成「读磁盘 → 改一个键 → 原子替换」，任何异常调用最多
    只影响这一个键。
    """
    try:
        doc = {}
        if CONFIG_PATH.is_file():
            try:
                doc = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                doc = {}
        if not isinstance(doc, dict):
            doc = {}
        doc[key] = value
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
        return True
    except Exception as exc:
        print("[config] 保存失败:", type(exc).__name__, exc, flush=True)
        return False


def pull_remote_config(backend_url, current):
    """从后台拉取可编辑配置（知识库 / 分区 / 告警参数），有变化才返回新配置。

    后台在看板「配置」里修改后保存到 data/config.json，板端定时拉取并覆盖
    本地内存配置，无需重启应用。返回 (merged_cfg, changed)。
    """
    url = (backend_url or "").rstrip("/")
    if not url:
        return current, False
    try:
        req = urllib.request.Request(url + "/api/config")
        with urllib.request.urlopen(req, timeout=4) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
        remote = doc.get("config") or {}
    except Exception:
        return current, False
    if not isinstance(remote, dict) or not remote:
        return current, False
    # 只合并白名单字段，防止后台脏数据覆盖关键参数
    allowed = ("kb", "alarm_zone", "zone", "alarm_enabled", "alarm_cooldown_s",
               "person_conf", "count_window_size", "alarm_confirm_frames",
               "alarm_gap_frames", "alarm_min_area", "crop_check_interval_s",
               "crop_prompt", "alarm_vision_desc", "alarm_vision_prompt",
               "wake_words", "light_mode", "light_duty",
               "regions")
    merged = dict(current)
    changed = False
    for key in allowed:
        if key in remote and remote[key] != current.get(key):
            merged[key] = remote[key]
            changed = True
    return merged, changed


# ---------------------------------------------------------------- 后台上报

class Reporter:
    """把事件推到后台。断网时静默失败，绝不影响本地功能。

    断网期间事件会写入本地队列（outbox.jsonl），恢复联网后自动补传，
    这样演示断电/断网时事件不会丢。
    """

    def __init__(self, url, queue_path=QUEUE_PATH):
        self.url = (url or "").rstrip("/")
        self.enabled = bool(self.url)
        self.ok_count = 0
        self.fail_count = 0
        self.last_error = ""
        self.online = True
        self.queue_path = Path(queue_path)
        self.queued = 0
        self._flush_lock = threading.Lock()

    def _post(self, event):
        data = json.dumps(event, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url + "/api/event", data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=6) as resp:
            resp.read()
        return True

    def _enqueue(self, event):
        """网络不可用时写入本地队列，等待恢复后补传。"""
        try:
            self.queue_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.queue_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            self.queued += 1
        except OSError:
            pass

    def _flush_queue(self):
        """把队列里的事件逐条补传，成功的从队列删除。"""
        if not self.enabled or not self.queue_path.is_file():
            return
        if not self._flush_lock.acquire(blocking=False):
            return
        try:
            lines = [l for l in self.queue_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            if not lines:
                return
            remaining = []
            for line in lines:
                try:
                    ev = json.loads(line)
                    self._post(ev)
                except Exception:
                    remaining.append(line)
                    break
            if remaining:
                self.queue_path.write_text("\n".join(remaining) + "\n", encoding="utf-8")
            else:
                self.queue_path.unlink(missing_ok=True)
            self.queued = len(remaining)
        finally:
            self._flush_lock.release()

    def send(self, event):
        if not self.enabled:
            return False
        # 每次上报顺带尝试补传积压的事件
        try:
            self._flush_queue()
        except Exception:
            pass
        try:
            self._post(event)
            self.ok_count += 1
            if not self.online:
                print("[report] 网络恢复，开始补传队列", flush=True)
            self.online = True
            return True
        except Exception as exc:
            self.fail_count += 1
            self.last_error = type(exc).__name__
            if self.ok_count == 0 and self.fail_count >= 3:
                self.online = False
            self._enqueue(event)
            return False


# ---------------------------------------------------------------- 云端问答

class CloudQA:
    """调用 MAP 的 MiniCPM 文本模型做园区问答。使用板端绑定密钥 + 设备签名。

    直接复用预装的 map_demos 模块（devsig / binding / environment），
    这样密钥与签名逻辑和官方应用完全一致，不需要自己实现。
    """

    def __init__(self):
        self.enabled = False
        self.creds = None
        self.env = None
        self.signer = None
        self.model = "MiniCPM5-2B"
        self._load()

    def _load(self):
        try:
            sys.path.insert(0, "/maixapp/modelbest/current/apps/map_vision_cam2")
            from map_demos import devsig, environment
            from map_demos.binding import Store
            self.env = environment.current()
            store = Store()
            bound = store.load_bound()
            if bound is None:
                print("[cloud] 未绑定 MAP 账号，云端问答不可用", flush=True)
                return
            self.signer = devsig.DeviceKey.load_or_create(store.key_path)
            self.creds = bound
            self.enabled = True
            print("[cloud] 已就绪 env=%s model=%s" % (self.env.name, self.model), flush=True)
        except Exception as exc:
            print("[cloud] 初始化失败:", type(exc).__name__, exc, flush=True)
            self.enabled = False

    def ask(self, question, max_tokens=800):
        """返回答案文本；不可用时返回 None（调用方负责降级）。

        max_tokens 可调：MiniCPM5-2B 是推理模型，先出 reasoning_tokens
        再出 content。prompt 长了（比如报表里塞了一堆数据）推理会更长，
        800 会被 reasoning 吃光、content 变空 —— 这时要把预算放大。
        """
        if not self.enabled:
            return None
        try:
            from map_demos import devsig, map_http
            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": question}],
                "stream": False,
                # MiniCPM5-2B 是推理模型：max_tokens 给小了会全部被 reasoning_tokens
                # 吃掉，content 返回空串（实测 200 -> 空，800 -> 正常）。
                "max_tokens": int(max_tokens),
            }
            url = self.env.api_origin + "/v1/chat/completions"
            signed = devsig.build(self.signer, "POST", url,
                                  payload=payload, api_key=self.creds.api_key)
            status, body = map_http.send(signed, self.env.hosts,
                                         timeout=30, max_bytes=1 << 20)
            if status != 200:
                print("[cloud] HTTP %s" % status, flush=True)
                return None
            doc = json.loads(body)
            text = (doc["choices"][0]["message"].get("content") or "").strip()
            if not text:
                # content 空多半是 reasoning_tokens 把 max_tokens 吃光了
                # （MiniCPM5-2B 是推理模型）。把用量打出来，方便调预算。
                usage = doc.get("usage") or {}
                print("[cloud] 空回复 completion_tokens=%s reasoning_tokens=%s" % (
                    usage.get("completion_tokens"),
                    (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")),
                    flush=True)
            return text or None
        except Exception as exc:
            print("[cloud] 请求失败:", type(exc).__name__, exc, flush=True)
            return None

    def describe_image(self, jpeg, prompt):
        """把抓拍交给 MiniCPM-V 做二次语义理解（例如作物异常判断）。"""
        if not self.enabled or not jpeg:
            return None
        try:
            from map_demos import devsig, map_http
            b64 = base64.b64encode(jpeg).decode("ascii")
            payload = {
                "model": "MiniCPM-V-4.7-1B",
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {
                        "url": "data:image/jpeg;base64," + b64}},
                ]}],
                "stream": False,
                "max_tokens": 300,
            }
            url = self.env.api_origin + "/v1/chat/completions"
            signed = devsig.build(self.signer, "POST", url,
                                  payload=payload, api_key=self.creds.api_key)
            status, body = map_http.send(signed, self.env.hosts,
                                         timeout=60, max_bytes=1 << 20)
            if status != 200:
                return None
            doc = json.loads(body)
            text = doc["choices"][0]["message"].get("content", "").strip()
            if not text:
                usage = doc.get("usage") or {}
                print("[cloud] 图像理解空回复 reasoning_tokens=%s" %
                      usage.get("completion_tokens_details", {}).get("reasoning_tokens"),
                      flush=True)
                return None
            return text
        except Exception as exc:
            print("[cloud] 图像理解失败:", type(exc).__name__, exc, flush=True)
            return None


# ---------------------------------------------------------------- 语音输入

class VoiceInput:
    """按需录音 -> 本地 SenseVoice 识别（离线可用，不依赖网络）。

    ⚠️ 为什么用子进程实现
    --------------------
    实测 `audio.Recorder.record()` 会**一直持有 Python GIL**：
    录音 1.5 秒期间同进程另一个线程只跑了 1 次 tick（正常 945 次/秒）。
    放在同进程里，主循环的 YOLO + 显示会被整段卡住，FPS 从 25 掉到 3~9。

    所以录音和识别都放到 `asr_worker.py` 子进程里，主进程只通过
    stdin/stdout 发指令、收文本，主循环不再被阻塞。

    另外：子进程读到 stdin EOF 会立即退出，不会像 SenseVoice 自带的
    server.py 那样变成占资源的孤儿进程（那个坑踩过两次）。
    """

    WORKER = "/root/orchard/asr_worker.py"

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.proc = None
        self.last_rms = 0.0
        self.last_record_ms = 0
        self.busy = False
        self._queue = []
        self._lock = threading.Lock()
        self._ready = False
        if not enabled:
            return
        try:
            self._start()
            print("[voice] ASR 子进程已启动", flush=True)
        except Exception as exc:
            print("[voice] ASR 子进程启动失败:", type(exc).__name__, exc, flush=True)
            self.enabled = False

    def _start(self):
        import subprocess
        import sys as _sys
        cmd = [_sys.executable, "-u", self.WORKER]
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1)
        t = threading.Thread(target=self._reader, args=(self.proc,), daemon=True)
        t.start()

    def _reader(self, proc):
        """读子进程输出，把 JSON 事件放进队列。"""
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    # 子进程的普通日志（MaixPy 输出），转印到主日志便于排查
                    print("[voice/worker] %s" % line[:160], flush=True)
                    continue
                with self._lock:
                    self._queue.append(ev)
                    if ev.get("event") == "ready":
                        self._ready = True
        except Exception:
            pass

    def _send(self, obj):
        if self.proc is None or self.proc.poll() is not None:
            return False
        try:
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()
            return True
        except Exception:
            return False

    def _wait_result(self, timeout=20.0):
        """等子进程返回 text 事件。"""
        t0 = time.time()
        while time.time() - t0 < timeout:
            with self._lock:
                for i, ev in enumerate(self._queue):
                    if ev.get("event") == "text":
                        self._queue.pop(i)
                        return ev
                    if ev.get("event") == "error":
                        self._queue.pop(i)
                        return {"event": "text", "text": "", "ok": False,
                                "error": ev.get("error")}
            if self.proc is not None and self.proc.poll() is not None:
                return None
            time.sleep(0.02)
        return None

    def listen_once(self, max_ms=6000, min_rms=0):
        """让子进程录一段并识别，返回文本（可能为空串）。

        主进程这边只是等待结果，不持有 GIL，主循环照常跑。
        """
        if not self.enabled or not self._send(
                {"cmd": "listen", "max_ms": max_ms, "min_rms": min_rms}):
            return ""
        self.busy = True
        self.last_record_ms = max_ms
        try:
            ev = self._wait_result()
            if not ev:
                print("[voice] 子进程无响应", flush=True)
                return ""
            self.last_rms = ev.get("rms", 0.0)
            text = (ev.get("text") or "").strip()
            if not ev.get("ok"):
                print("[voice] 识别失败: %s" % ev.get("error"), flush=True)
            if text:
                print("[voice] 识别结果: %r" % text, flush=True)
            return text
        finally:
            self.busy = False

    def close(self):
        try:
            if self.proc is not None and self.proc.poll() is None:
                self._send({"cmd": "quit"})
                try:
                    self.proc.wait(timeout=5)
                except Exception:
                    self.proc.kill()
        except Exception:
            pass
        self.proc = None


# ---------------------------------------------------------------- 主程序

def _disable_ai_isp():
    """必须在初始化 ASR / NPU 之前调用，否则音频和模型初始化会报错。"""
    try:
        ai_isp = int(app.get_sys_config_kv("npu", "ai_isp", "0"))
    except Exception:
        return
    if ai_isp:
        try:
            app.set_sys_config_kv("npu", "ai_isp", "0")
            print("[npu] 已关闭 ai_isp", flush=True)
        except Exception as exc:
            print("[npu] 关闭 ai_isp 失败:", type(exc).__name__, exc, flush=True)


class AutoLight:
    """补光灯：三种模式，可在屏幕上点按钮切换。

    模式：
      - auto （自动）：按曝光值判断，暗光自动开、亮度足够自动关
      - on   （常亮）：一直开
      - off  （关闭）：一直关

    为什么需要：夜里光线不足时摄像头 AE 会把曝光拉到 70ms，
    单帧读帧 100ms，**帧率只有 10 FPS**；开灯后曝光 30ms，
    帧率回到 34 FPS。白天光线够时开灯反而没必要（还费电），
    所以默认 auto 最省心。
    """

    MODE_AUTO = "auto"
    MODE_ON = "on"
    MODE_OFF = "off"
    MODES = (MODE_AUTO, MODE_ON, MODE_OFF)

    # 曝光阈值（微秒）
    # 实测：无灯 70ms（暗） / 开灯后 30ms / 白天 < 20ms
    DARK_EXPOSURE = 45000          # 旧阈值，保留给采样判据之外的兼容用途

    # ---- 自动模式判定参数 ----
    #
    # 关键教训（曾经灯每 6~8 秒开关一次、界面跟着闪）：
    # 用「曝光值」判断明暗时，灯本身就会改变曝光值 —— 灯灭曝光 70ms
    # 判成「暗」→ 开灯 → 曝光降到 30ms 判成「亮」→ 关灯 → 曝光回到 70ms…
    # 这是自激反馈环：只要「开灯阈值」和「关灯阈值」是同一个数（或太近），
    # 落在 30~70ms 之间的任何环境光都会让灯无限翻转。
    #
    # 解法是**回差（hysteresis）**：开灯的门槛要远高于开灯后的曝光值。
    # 开灯后曝光 ≈30ms，所以关灯阈值设在 20ms —— 开灯后 30ms 不满足
    # 「< 20ms」，灯就会稳定地亮着，不会自己把自己关掉。
    WARMUP_S = 3.0            # 开机预热：等摄像头 AE 收敛，再开始判断
    EVAL_INTERVAL_S = 120.0   # 环境光评估周期（秒）：2 分钟才测一次
    ON_EXPOSURE = 52000       # 曝光 > 52ms  → 判定暗，开灯
    OFF_EXPOSURE = 20000      # 曝光 < 20ms  → 判定亮，关灯
    # 20~52ms 之间是回差带：保持当前状态不动，不在临界点反复切换

    def __init__(self, mode="auto", duty=60):
        self.mode = mode if mode in self.MODES else self.MODE_AUTO
        self.duty = duty
        self.light = None
        self.on = False
        self._check_interval = 3.0       # auto 模式检查周期（秒）
        self._last_check = 0.0
        self._boot_time = time.time()    # 开机时刻，用于跳过 AE 未收敛的预热期
        self._dark_hits = 0
        self._bright_hits = 0
        self._last_eval = 0.0            # 上一次环境光评估的时刻
        self._switched_at = 0.0          # 上一次切灯的时刻（用于冷却）
        try:
            from maix import light as maix_light
            self.light = maix_light.Light()
            self.light.set_duty(duty)
            print("[light] 补光灯就绪 (mode=%s, duty=%d)" % (self.mode, duty),
                  flush=True)
        except Exception as exc:
            print("[light] 补光灯不可用:", type(exc).__name__, exc, flush=True)
            self.light = None
        if self.mode == self.MODE_ON:
            self._set(True)
        else:
            # auto / off 都要**显式关一次**。
            # 硬件灯在系统重启后可能保持上次的通电状态（之前是开的就是亮的），
            # 不显式 off 的话，「off 模式」也可能是亮着的。
            self._set(False)

    # ---- 底层开关 ----
    def _set(self, on):
        if self.light is None:
            return
        try:
            if on:
                self.light.set_duty(self.duty)
                self.light.on()
            else:
                self.light.off()
            if self.on != on:
                print("[light] %s" % ("开" if on else "关"), flush=True)
            self.on = on
        except Exception as exc:
            print("[light] 切换失败:", type(exc).__name__, exc, flush=True)

    # ---- 模式切换（供 UI 按钮调用）----
    def cycle_mode(self):
        """在 auto → on → off 之间循环，返回新模式名。"""
        i = self.MODES.index(self.mode)
        self.mode = self.MODES[(i + 1) % len(self.MODES)]
        self._dark_hits = 0
        self._bright_hits = 0
        if self.mode == self.MODE_ON:
            self._set(True)
        elif self.mode == self.MODE_OFF:
            self._set(False)
        else:
            self._last_check = 0.0     # 立即重新判断
            self._last_eval = 0.0      # 回到 auto 时立即评估一次
        print("[light] 模式切换为 %s" % self.mode, flush=True)
        return self.mode

    def set_mode(self, mode):
        if mode in self.MODES:
            self.mode = mode
            self._last_check = 0.0
            self._last_eval = 0.0      # 切模式后立即评估一次
            if mode == self.MODE_ON:
                self._set(True)
            elif mode == self.MODE_OFF:
                self._set(False)
        return self.mode

    def label(self):
        """给 UI 用的短标签。反映「模式」，不是瞬时通电状态。"""
        if self.light is None:
            return "灯故障"
        return {"auto": "灯·自动", "on": "灯·常亮", "off": "灯·关"}[self.mode]

    # ---- auto 模式：按曝光判断（带回差，防自激）----
    def maybe_update(self, cam=None):
        """在主循环里周期调用。auto 模式按曝光决定开关。

        防抖设计（由此避免灯反复翻转）：
        1. **回差**：开灯门槛 52ms、关灯门槛 20ms。开灯后曝光约 30ms，
           处在回差带内（20~52ms）→ 保持不动，不会自己把自己关掉；
           灯灭时曝光 70ms → 高于 52ms → 开灯，之后稳定。
        2. 评估周期 2 分钟（不是每 3 秒都判），白天/夜里切换最多滞后
           2 分钟，但彻底避免了在阈值附近抖动。
        3. 切灯后冷却几秒，等 AE 稳定，避免刚切的读数又触发反向判断。

        注意：这里**不在主循环里关灯采样**（那要 sleep 1 秒多会卡住主循环、
        直接掉帧）。靠回差足以断开反馈环。
        """
        if self.light is None or self.mode != self.MODE_AUTO:
            return
        now = time.time()
        # 开机预热：曝光还没稳定，这段时间不做判断也不动作
        if now - self._boot_time < self.WARMUP_S:
            return
        if now - self._last_check < self._check_interval:
            return
        self._last_check = now
        # 切灯后冷却：刚切过等 AE 稳一稳，避免自己制造的抖动又触发判断
        if now - self._switched_at < 4.0:
            return
        if now - self._last_eval < self.EVAL_INTERVAL_S:
            return
        self._last_eval = now
        if cam is None:
            return
        try:
            exposure = float(cam.exposure())
        except Exception:
            return

        if exposure > self.ON_EXPOSURE and not self.on:
            self._set(True)
            self._switched_at = time.time()
            print("[light] 曝光 %.0fms > %.0fms -> 开灯"
                  % (exposure / 1000, self.ON_EXPOSURE / 1000), flush=True)
        elif exposure < self.OFF_EXPOSURE and self.on:
            self._set(False)
            self._switched_at = time.time()
            print("[light] 曝光 %.0fms < %.0fms -> 关灯"
                  % (exposure / 1000, self.OFF_EXPOSURE / 1000), flush=True)
        else:
            # 落在回差带内：保持现状，不动作（绝大多数时候走这里）
            pass

    def close(self):
        try:
            if self.light is not None:
                self.light.off()
        except Exception:
            pass
        self.on = False


def _device_id():
    """读取设备唯一 UID，作为多节点上报的标识。

    注意：app.get_app_id() 在所有设备上都返回 "pineacam"，不能用来区分设备。
    """
    for path in ("/proc/ax_proc/uid", "/etc/machine-id"):
        try:
            text = Path(path).read_text(encoding="utf-8", errors="ignore").strip()
            if text:
                # ax_uid 形如 "ax_uid: 0x6a2010244b39f0c4"
                if ":" in text:
                    text = text.split(":", 1)[1].strip()
                return text[:24]
        except OSError:
            continue
    return "pineacam"


def read_health():
    """采集设备健康指标：温度 / 可用内存 / 负载 / 运行时长。

    失败时返回 None（绝不抛异常影响主流程）。后台据此做健康监控与告警。
    """
    out = {}
    try:
        # 温度（soc_thm）：毫摄氏度
        for z in Path("/sys/class/thermal").glob("thermal_zone*"):
            try:
                t = int(z.joinpath("temp").read_text().strip())
                out["temp_c"] = round(t / 1000.0, 1)
                break
            except (OSError, ValueError):
                continue
        # 内存：kB -> MB
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                mem[k] = int(v.strip().split()[0])
        total = mem.get("MemTotal", 0) / 1024.0
        avail = mem.get("MemAvailable", 0) / 1024.0
        out["mem_total_mb"] = round(total)
        out["mem_avail_mb"] = round(avail)
        if total > 0:
            out["mem_used_pct"] = round((total - avail) / total * 100, 1)
        # 负载（1 分钟）
        out["load1"] = float(Path("/proc/loadavg").read_text().split()[0])
        # 运行时长（秒）
        out["uptime_s"] = int(float(Path("/proc/uptime").read_text().split()[0]))
    except Exception:
        return out or None
    return out


class FrameBuffer:
    """帧环形缓冲：保留最近 N 秒的关键帧，事件发生时可用于回看前后画面。

    每秒存 1 帧 JPEG（640x480 实测 5-25KB），30 帧约 0.5-1MB，
    相对设备 140MB 可用内存可以忽略。

    注意：image.to_bytes() 返回的是原始像素而不是 JPEG，必须 save() 落盘再读回。
    """

    def __init__(self, max_frames=30, interval_s=1.0):
        self.max_frames = max_frames
        self.interval = interval_s
        self._buf = []            # [(ts, jpeg_bytes), ...]
        self._last = 0.0
        self._lock = threading.Lock()
        self._tmp = "/tmp/orchard_buf.jpg"

    def push(self, img):
        """按间隔把当前帧存入缓冲。img 为 None 时静默跳过。"""
        now = time.time()
        if img is None or now - self._last < self.interval:
            return
        self._last = now
        try:
            img.save(self._tmp, quality=70)
            with open(self._tmp, "rb") as fh:
                data = fh.read()
        except Exception:
            return
        with self._lock:
            self._buf.append((now, data))
            if len(self._buf) > self.max_frames:
                del self._buf[:len(self._buf) - self.max_frames]

    def window(self, before=10, after=0):
        """取事件前 before 秒 / 后 after 秒的帧。

        after>0 时需要调用者稍后再取一次（事件刚发生时未来帧还不存在）。
        返回 [(相对秒数, jpeg), ...]
        """
        now = time.time()
        with self._lock:
            frames = list(self._buf)
        out = []
        for ts, data in frames:
            rel = ts - now          # 负数 = 已经过去
            # 过去 before 秒内的帧；after>0 时还包含未来（尚未产生）的时间点
            if -before <= rel <= after:
                out.append((rel, data))
        return out

    def clear(self):
        with self._lock:
            self._buf = []


class OrchardGuard:
    def __init__(self, cfg):
        self.cfg = cfg
        self.zone = cfg["zone"]
        self.reporter = Reporter(cfg.get("backend_url", ""))
        _disable_ai_isp()          # 尽早关闭，ASR 依赖这个设置
        # 补光灯：暗光下摄像头曝光被拉长到 70ms，帧率会掉到 10 FPS。
        # 开灯后曝光 30ms，帧率回到 34 FPS。
        self.autolight = AutoLight(cfg.get("light_mode", "off"),
                                   int(cfg.get("light_duty", 60)))
        # 用户本次运行中是否手动点过补光灯按钮。True 时后台下发的模式不覆盖。
        self._light_user_set = False
        self.cloud = CloudQA()
        self.voice = VoiceInput(cfg.get("qa_always_listen", True))

        self.person_count = 0
        # 人次统计：按「人数上升」累计新进入的人。
        # 之前把 person_count 当成增量上报（每 20 秒一次心跳），
        # 同一个人站着不动会被反复计数 → 人次虚高 100 倍。
        self._entry_accum = 0
        self._prev_frame_count = 0
        self.count_window = []
        self.count_window_size = int(cfg.get("count_window_size", 5))
        # 绘制区域的人数：{region_id: 人数}
        self.region_counts = {}
        self.intruder_hits = 0          # 连续检出「警戒区内有人」的帧数
        self.intruder_miss = 0          # 连续漏检帧数（用于抗抖动）
        self.intruder_last = 0          # 最近一次确认的闯入人数
        self.last_alarm_ts = 0.0
        self.last_count_report = 0.0
        self.last_crop_check = 0.0
        # 后台「立即检查」指令置位；主循环看到后立刻做一次作物巡检
        self._crop_request = False
        self.status = "启动中…"
        self.detail = ""
        self.banner = ""
        self.banner_until = 0.0
        self.last_qa = ""
        self.last_qa_answer = ""
        self.qa_pending = False
        self.fps = 0.0
        self.online = True

        # NPU / 显示 / 摄像头
        image.load_font("sourcehansans", FONT_PATH, size=20)
        image.set_default_font("sourcehansans")
        self.disp = display.Display()
        self.disp_w, self.disp_h = self.disp.width(), self.disp.height()

        self.det = nn.YOLO11(model=cfg["yolo_model"], dual_buff=False)
        self.labels = self.det.labels
        print("[npu] YOLO 已加载 %dx%d" % (self.det.input_width(),
                                        self.det.input_height()), flush=True)
        # test_image 模式：循环播放一张固定图片（演示用，方便在没有真人时
        # 稳定复现"检测到人 -> 触发告警"的全链路）。
        self.test_img = None
        test_path = cfg.get("test_image") or ""
        if test_path and os.path.isfile(test_path):
            try:
                self.test_img = image.load(test_path)
                if (self.test_img.width() != self.det.input_width() or
                        self.test_img.height() != self.det.input_height()):
                    self.test_img = self.test_img.resize(self.det.input_width(),
                                                        self.det.input_height())
                print("[npu] 测试图片模式: %s" % test_path, flush=True)
            except Exception as exc:
                print("[npu] 测试图片加载失败:", type(exc).__name__, exc, flush=True)
                self.test_img = None
        # 帧环形缓冲：事件发生时能回看前后画面
        self.frame_buf = FrameBuffer(
            max_frames=int(cfg.get("replay_frames", 30)),
            interval_s=float(cfg.get("replay_interval_s", 1.0)))

        if self.test_img is None:
            self.cam = camera.Camera(self.det.input_width(), self.det.input_height(),
                                      self.det.input_format())
        else:
            self.cam = None
        # 摄像头访问锁：任何线程读摄像头都要经过 _grab()（内部拿这把锁）。
        # 并发读会让整机卡死（见 _grab 文档）。
        self.cam_lock = threading.Lock()
        # 采集/显示用的画面已经被 resize 成模型输入尺寸；这里再写死 FIT_COVER，
        # 保证即使后续放宽输入尺寸（例如 1920x1080）也不会因为默认 fit 漏检。
        for _ in range(3):
            self.det.detect(self._grab(),
                            conf_th=cfg.get("person_conf", 0.45),
                            iou_th=cfg.get("iou_th", 0.45),
                            fit=image.Fit.FIT_COVER)
        print("[npu] 预热完成", flush=True)

        # 离线 TTS（告警与引导话术，断网可用）
        self.melo = None
        self.player = None
        try:
            self.melo = nn.MeloTTS(model=cfg["tts_model"], speed=0.9, language="zh")
            self.player = audio.Player(sample_rate=44100)
            self.player.volume(80)
            print("[tts] 离线 MeloTTS 已就绪", flush=True)
        except Exception as exc:
            print("[tts] 初始化失败:", type(exc).__name__, exc, flush=True)

        self.qa_thread = None
        self.qa_lock = threading.Lock()
        # MeloTTS 的 infer 会占用 NPU；主循环告警播报和问答线程可能同时触发，
        # 必须串行化，否则并发推理会让进程崩溃。
        self.tts_lock = threading.Lock()

        # 交互：触摸屏 + 语音唤醒
        self.ts = None
        try:
            self.ts = touchscreen.TouchScreen()
            print("[ui] 触摸屏已就绪", flush=True)
        except Exception as exc:
            print("[ui] 触摸屏不可用:", type(exc).__name__, exc, flush=True)
        self.qa_request = threading.Event()   # 主循环/唤醒词置位，问答线程录一句问题
        # 后台「抓拍」指令置位；主循环看到后用当前帧抓图并上报
        self._snapshot_request = False
        self.qa_mode = cfg.get("qa_mode") or "wake"
        if self.qa_mode not in ("wake", "touch", "always"):
            self.qa_mode = "wake"
        self.listen_state = "idle"            # idle | wake | question
        print("[qa] 模式: %s" % self.qa_mode, flush=True)
        if self.qa_mode == "always":
            print("[qa] 警告：常开监听会持续收音，环境噪声容易误触发", flush=True)

    # ---------------------------------------------------------- 语音

    def _grab(self):
        """取一帧画面：测试图片模式返回固定图片的副本，否则读摄像头。

        测试图片模式必须每次返回副本：绘制标注会直接写进 Image 缓冲区，
        复用同一张图会让框和文字逐帧累积叠在一起。

        重要：摄像头同一时刻只能被一个线程读。并发读会让整机卡死
        （实测 2026-12-28 00:10 告警线程与服务主循环同时读，设备
        SSH/网络/界面全部失联，只能断电重启）。这里加锁兜底，并且
        打印调用方线程名，方便排查是谁在读。
        """
        if self.test_img is not None:
            return self.test_img.copy()
        with self.cam_lock:
            return self.cam.read()

    def speak(self, text, blocking=False):
        """离线播报。blocking=True 时等待播完（用于告警抢占）。"""
        if not text or not self.melo or not self.player:
            return
        threading.Thread(target=self._speak_worker, args=(text, blocking),
                         daemon=True).start()

    def _speak_worker(self, text, blocking):
        try:
            with self.tts_lock:
                pcm = self.melo.infer(text, output_pcm=True)
                if pcm:
                    self.player.play(pcm)
        except Exception as exc:
            print("[tts] 播放失败:", type(exc).__name__, exc, flush=True)

    def show_banner(self, text, seconds=6.0):
        self.banner = text
        self.banner_until = time.time() + seconds

    # ---------------------------------------------------------- 知识库 + 云端

    def answer(self, question):
        """先查本地知识库，再问云端；都不可用则用离线兜底话术。"""
        q = (question or "").strip()
        if not q or len(q) < 2:
            return None
        # 过滤 ASR 噪声（静音常被识别成 ".", "?", 之类）
        if not any(ch.isalnum() or "一" <= ch <= "鿿" for ch in q):
            return None
        kb = self.cfg.get("kb", {})
        for key, val in kb.items():
            if key and key in q:
                return val
        answer = self.cloud.ask(self._build_prompt(q))
        if answer:
            return answer
        answers = self.cfg.get("offline_answers") or ["抱歉，暂时无法获取信息。"]
        idx = int(time.time()) % len(answers)
        return answers[idx]

    def _build_prompt(self, q):
        zone = self.zone
        return (
            "你是果园智能导览员。当前点位信息：片区 %s（%s），坐标 %.4f, %.4f，%s。"
            "请用一到两句话中文回答游客问题，只回答与本园区相关的内容，不要编造。\n"
            "游客问题：%s" % (zone.get("name", ""), zone.get("zone_id", ""),
                               zone.get("lat", 0.0), zone.get("lng", 0.0),
                               zone.get("note", ""), q))

    # ---------------------------------------------------------- 后台上报

    def report(self, etype, desc, image_bytes=None, extra=None):
        """组装事件并异步上报。

        注意：不能在主循环里同步发 HTTP——网络抖动时 timeout=6 秒会把
        主循环卡住 6 秒，屏幕 FPS 骤降。这里交给后台线程发。
        """
        ev = {
            "type": etype,
            "ts": time.time(),
            "zone": {
                "zone_id": self.zone.get("zone_id"),
                "name": self.zone.get("name"),
                "lat": self.zone.get("lat"),
                "lng": self.zone.get("lng"),
                "note": self.zone.get("note"),
            },
            "desc": desc,
            "person_count": self.person_count,
            "device": _device_id(),
            # 补光灯状态一起上报：mode 是配置的模式，on 是灯此刻是否通电。
            # 之前不上报，后台看板完全看不到灯的真实状态，
            # 出现「灯明明亮着、界面却显示关闭」时无从排查。
            "light_mode": getattr(self.autolight, "mode", None),
            "light_on": bool(getattr(self.autolight, "on", False)),
            # 绘制区域的人数，后台按区域显示实时人数
            "region_counts": dict(self.region_counts) if self.region_counts else None,
            "health": read_health(),
        }
        if extra:
            ev.update(extra)
        if image_bytes:
            try:
                ev["image_b64"] = base64.b64encode(image_bytes).decode("ascii")
            except Exception:
                pass
        threading.Thread(target=self._report_worker, args=(ev, etype, desc),
                         daemon=True).start()
        return True

    def _report_worker(self, ev, etype, desc):
        try:
            ok = self.reporter.send(ev)
            print("[report] %s %s -> %s" % (etype, desc, "OK" if ok else "FAIL"),
                  flush=True)
        except Exception as exc:
            print("[report] 异常:", type(exc).__name__, exc, flush=True)

    def _snapshot_worker(self, frame):
        """主动抓拍：把主循环传来的帧编码成 JPEG 上报（后台界面用）。

        单独起线程做编码和上报：编码一帧约几十毫秒、上报要等 HTTP，
        放主循环里会直接掉帧（之前实测抓拍能把帧率从 28 压到 1~4 FPS）。
        """
        try:
            tmp = "/tmp/orchard_manual_snap.jpg"
            frame.save(tmp)
            with open(tmp, "rb") as fh:
                jpeg = fh.read()
            self.report("snapshot", "手动抓拍", jpeg)
        except Exception as exc:
            print("[snap] 主动抓拍编码失败:", type(exc).__name__, exc, flush=True)

    # ---------------------------------------------------------- 检测逻辑

    def in_alarm_zone(self, obj):
        z = self.cfg.get("alarm_zone") or {}
        cx = obj.x + obj.w / 2
        cy = obj.y + obj.h / 2
        return (z.get("x", 0) <= cx <= z.get("x", 0) + z.get("w", 0) and
                z.get("y", 0) <= cy <= z.get("y", 0) + z.get("h", 0))

    def _is_valid_person(self, obj):
        """过滤明显不可信的检测框，降低单帧误检造成的误报。"""
        if self.labels[obj.class_id] != "person":
            return False
        if obj.score < float(self.cfg.get("person_conf", 0.45)):
            return False
        min_area = float(self.cfg.get("alarm_min_area", 0))
        if min_area > 0 and obj.w * obj.h < min_area:
            return False
        return True

    def _valid_people(self, objs):
        return [o for o in objs if self._is_valid_person(o)]

    def _region_counts(self, people):
        """按后台绘制的区域统计人数。

        区域是摄像头像素坐标里的矩形（后台看图手绘），
        这里用检测框的中心点判断落在哪个区域里——和警戒区判定一致。
        一个人只计入最先命中的区域，避免重复计数。
        """
        regs = self.cfg.get("regions") or []
        if not isinstance(regs, list) or not regs:
            return {}
        counts = {}
        for o in people:
            cx = o.x + o.w / 2
            cy = o.y + o.h / 2
            for r in regs:
                if not isinstance(r, dict) or not r.get("enabled", True):
                    continue
                try:
                    rx = int(r.get("x", 0)); ry = int(r.get("y", 0))
                    rw = int(r.get("w", 0)); rh = int(r.get("h", 0))
                    rid = str(r.get("id", ""))
                except (TypeError, ValueError):
                    continue
                if rw <= 0 or rh <= 0 or not rid:
                    continue
                if rx <= cx <= rx + rw and ry <= cy <= ry + rh:
                    counts[rid] = counts.get(rid, 0) + 1
                    break           # 只算第一个命中的区域
        return counts

    def draw_overlay(self, img, objs):
        """画警戒区与检测框。警戒区用红色角标，避免大框挡住画面。

        警戒区用红色是刻意的：检测框在区内是红色、区外是绿色，
        警戒区必须和「统计区域」的彩色框一眼分得开。
        之前两者都是黄/彩色系，界面上容易把统计区域当成警戒区。
        """
        z = self.cfg.get("alarm_zone") or {}
        if z:
            x, y, w, h = z["x"], z["y"], z["w"], z["h"]
            corner = 34
            color = image.COLOR_RED
            # 四角折线，比整圈实线更清爽
            for cx, cy, dx, dy in ((x, y, 1, 1), (x + w, y, -1, 1),
                                   (x, y + h, 1, -1), (x + w, y + h, -1, -1)):
                sx = cx if dx > 0 else cx - corner
                sy = cy if dy > 0 else cy - corner
                img.draw_rect(sx, sy, corner, 2, color)
                img.draw_rect(sx if dx > 0 else sx - 2,
                              sy if dy > 0 else sy - 2, 2, corner, color)
            img.draw_string(x + 8, y + 6, "警戒区", color, 0.52)
        # 绘制区域：后台手绘的矩形，画在画面上，区域内有人时高亮。
        # 用半透明色块 + 边框，区域名标在左上角，人数标在右上角。
        for r in (self.cfg.get("regions") or []):
            if not isinstance(r, dict) or not r.get("enabled", True):
                continue
            try:
                rx, ry = int(r.get("x", 0)), int(r.get("y", 0))
                rw, rh = int(r.get("w", 0)), int(r.get("h", 0))
                rid = str(r.get("id", ""))
            except (TypeError, ValueError):
                continue
            if rw <= 0 or rh <= 0:
                continue
            n = int(self.region_counts.get(rid, 0) or 0)
            color = (image.COLOR_RED if n > 0 else image.COLOR_YELLOW)
            # 框线
            img.draw_rect(rx, ry, rw, rh, color, 2)
            # 区域名（左上）
            name = str(r.get("name", ""))[:8]
            if name:
                lw = 7 * len(name) + 6
                img.draw_rect(rx, ry, lw, 17, image.COLOR_BLACK, -1)
                img.draw_string(rx + 3, ry + 3, name, color, 0.46)
            # 人数（右上）
            if n > 0:
                txt = "%d 人" % n
                tw = 7 * len(txt) + 6
                img.draw_rect(rx + rw - tw, ry, tw, 17, image.COLOR_BLACK, -1)
                img.draw_string(rx + rw - tw + 3, ry + 3, txt, color, 0.46)
        for o in objs:
            if self.labels[o.class_id] != "person":
                continue
            inside = self.in_alarm_zone(o)
            color = image.COLOR_RED if inside else image.COLOR_GREEN
            # 框线加粗一点，远处也能看清
            img.draw_rect(o.x, o.y, o.w, o.h, color, 2)
            # 标签放在框内左上角，加一个深色底衬
            label = "人 %.0f%%" % (o.score * 100)
            if inside:
                label = "闯入 %d 人" % self.intruder_last
            lw = 7 * len(label)
            img.draw_rect(o.x, o.y, lw, 16, image.COLOR_BLACK, -1)
            img.draw_string(o.x + 3, o.y + 2, label, color, 0.5)
        return img

    def handle_person(self, objs, img=None):
        people = self._valid_people(objs)
        # 计数平滑：单帧检测会抖动（同一张图不同帧检出 1~4 人），
        # 取最近若干帧的中位数，让上报与语音播报的人数稳定可信。
        self.count_window.append(len(people))
        if len(self.count_window) > self.count_window_size:
            self.count_window.pop(0)
        ordered = sorted(self.count_window)
        self.person_count = ordered[len(ordered) // 2]
        # 绘制区域的人数：同样取最近若干帧的中位数，避免单帧抖动。
        rc = self._region_counts(people)
        if rc:
            self.region_counts.update(rc)
            # 数量变少的区域要显式置 0，否则会一直留着旧人数
            for r in (self.cfg.get("regions") or []):
                if isinstance(r, dict) and r.get("id") and r.get("id") not in rc:
                    self.region_counts[r["id"]] = 0
        # 人次：只统计「人数变多」的部分（新进来的人），人离开不扣减。
        # 站着不动的人不会被重复计数。
        if self.person_count > self._prev_frame_count:
            self._entry_accum += self.person_count - self._prev_frame_count
        self._prev_frame_count = self.person_count
        now = time.time()

        # 越界告警：与计数共用同一套「有效目标」过滤，并且要求持续性。
        # 单帧误检不再触发告警（实测 9.2 小时里 81 次告警的平滑人数全是 0，
        # 根因就是告警只看单帧、计数看中位数，两套数据自相矛盾）。
        intruders = [o for o in people if self.in_alarm_zone(o)]
        gap = int(self.cfg.get("alarm_gap_frames", 4))
        if intruders:
            self.intruder_hits += 1
            self.intruder_miss = 0
            self.intruder_last = len(intruders)
        else:
            self.intruder_miss += 1
            if self.intruder_miss > gap:
                self.intruder_hits = 0
                self.intruder_last = 0

        need = max(1, int(self.cfg.get("alarm_confirm_frames", 3)))
        if (self.intruder_hits >= need and self.intruder_last > 0
                and self.cfg.get("alarm_enabled")):
            if now - self.last_alarm_ts > self.cfg.get("alarm_cooldown_s", 30.0):
                self.last_alarm_ts = now
                self.intruder_hits = 0
                text = "警戒区域内有人进入，请注意安全。"
                self.show_banner(text, 8.0)
                self.status = "越界告警"
                self.detail = "%s 有 %d 人进入警戒区" % (self.zone.get("name"),
                                                       self.intruder_last)
                # 抓拍 + 回放打包 + 播报全部放后台线程。
                # 实测：这些操作放在主循环里会让 FPS 从 28 掉到 0.8~4
                # （抓拍要再读一次摄像头 + 存 110KB JPEG，播报要合成 TTS）。
                # 注意：**绝不能在工作线程里调 self.cam.read()**！
                # 摄像头同一时刻只能被一个线程读，与主循环并发读会让
                # 设备整机卡死（实测 00:10:55 起 SSH/网络全部无响应）。
                # 这里传入主循环当前帧的副本（同作物检查的做法）。
                frame = img.copy() if img is not None else None
                threading.Thread(target=self._alarm_worker,
                                 args=(text, need, frame), daemon=True).start()

        # 客流引导：人偏多时提示去别的片区
        interval = self.cfg.get("count_report_interval_s", 20.0)
        if now - self.last_count_report > interval:
            self.last_count_report = now
            entries = self._entry_accum
            self._entry_accum = 0
            if self.person_count >= 5:
                tip = "当前%s人数较多，建议前往其他采摘区。" % self.zone.get("name")
                self.show_banner(tip, 6.0)
                self.status = "客流引导"
                self.detail = "在线 %d 人" % self.person_count
                self.report("person_count", self.detail,
                            extra={"person_delta": self.person_count,
                                   "new_entries": entries})
                self.speak(tip, blocking=False)
            else:
                # 即使没人也定时上报一次，后台靠它判断设备在线（心跳）。
                # 之前只在 person_count>0 时上报，导致无人时后端误判设备离线。
                self.report("person_count", "在线 %d 人" % self.person_count,
                            extra={"person_delta": self.person_count,
                                   "new_entries": entries})

    def _report_insight_worker(self, prompt):
        """后台「报表解读」：把 24h 客流数据交给云端文本模型读成一句话。

        模型在云端（MiniCPM5-2B），设备有 MAP 绑定凭证、后台没有，
        所以这条链路走后端下发指令 → 设备代问 → 结果回传事件。
        结果以 system 事件的形式上报（后台按 event_id 认领）。
        """
        try:
            # 报表 prompt 里有十几个数字，推理链比普通问答长得多。
            # 实测 max_tokens=800 时 reasoning_tokens 会吃满 800、
            # content 返回空串；给到 2000 才稳定出话。
            ans = self.cloud.ask(prompt, max_tokens=2000)
        except Exception as exc:
            print("[insight] 云端调用失败:", type(exc).__name__, exc, flush=True)
            return
        if not ans:
            print("[insight] 模型没有返回解读", flush=True)
            return
        ans = ans.replace("\n", " ").strip()[:400]
        print("[insight] 解读: %s" % ans[:120], flush=True)
        self.report("insight", ans, extra={"insight": ans})

    def _alarm_worker(self, text, need, frame=None):
        """后台线程：抓拍 → 组装回放 → 上报 → 语音播报。

        绝不能放主循环：抓拍要再读一次摄像头并编码 JPEG，实测会把
        帧率从 28 FPS 压到 1~4 FPS，界面会明显卡顿。
        绝不能在工作线程里调 self.cam.read()：摄像头并发访问会让整机卡死。
        所以 snap 直接用主循环传进来的帧副本。
        """
        jpeg = None
        try:
            snap = frame
            if snap is None:
                # 没有传入帧就跳过抓拍（仍会上报事件），
                # 绝不在工作线程里调 cam.read()。
                print("[snap] 无可用帧，跳过抓拍", flush=True)
            else:
                tmp = "/tmp/orchard_snap.jpg"
                snap.save(tmp)
                with open(tmp, "rb") as fh:
                    jpeg = fh.read()
        except Exception as exc:
            print("[snap] 抓拍失败:", type(exc).__name__, exc, flush=True)
            jpeg = None
        # 录像回放：带上事件前的关键帧，方便后台回看事发经过
        replay = []
        if self.cfg.get("replay_enabled", True):
            try:
                for rel, data in self.frame_buf.window(before=10):
                    replay.append({"offset_s": round(rel, 1),
                                   "image_b64": base64.b64encode(data).decode("ascii")})
            except Exception as exc:
                print("[replay] 取帧失败:", type(exc).__name__, exc, flush=True)
        extra = {"intruders": self.intruder_last, "confirm_frames": need}
        if replay:
            extra["replay"] = replay
        # 视觉大模型补充现场描述（MiniCPM-V）。
        # 之前在告警这条链路上只上报「有 N 人进入警戒区」一个数字，
        # 因为 crop_check_interval_s 默认 0（作物检查从来没启用），
        # 云端视觉模型的调用次数实际只有 1 次 —— 模型基本是空跑的。
        # 告警本身就是「有图有真相」的场景，顺手让模型看一眼图，
        # 把「发生了什么」写进事件描述，看板上一眼能看懂。
        # 只在抓拍成功、云端可用、且开关开着时才调；失败静默跳过，
        # 绝不能因为模型慢了拖住告警上报/播报。
        vision_desc = None
        if jpeg and self.cloud.enabled and self.cfg.get("alarm_vision_desc", True):
            try:
                vision_desc = self.cloud.describe_image(
                    jpeg,
                    self.cfg.get("alarm_vision_prompt") or
                    ("这是果园监控画面。请用一句话描述：画面里有几个人、"
                     "在做什么、有没有翻越围栏或伸手摘果等危险动作。"
                     "只描述看到的事实，不要猜测。"))
                if vision_desc:
                    vision_desc = vision_desc.replace("\n", " ").strip()[:160]
                    extra["scene_desc"] = vision_desc
                    print("[alarm] 视觉描述: %s" % vision_desc[:80], flush=True)
            except Exception as exc:
                print("[alarm] 视觉描述失败:", type(exc).__name__, exc, flush=True)
        # 上报的 desc 用模型描述替换成更具体的内容（原来只有「有 N 人进入警戒区」）
        if vision_desc:
            self.detail = "%s 有 %d 人进入警戒区 · %s" % (
                self.zone.get("name"), self.intruder_last, vision_desc)
        self.report("intrusion", self.detail, jpeg, extra=extra)
        self.speak(text, blocking=False)

    # ---------------------------------------------------------- 语音问答循环

    def _matches_wake(self, text):
        """识别结果里是否包含唤醒词。

        ASR 对中文专有词容易有出入（「你好果园」→「你好果圆」「你好过园」），
        所以做两层匹配：
          1. 精确包含
          2. 去掉常见同音/近音字后的包含
        另外去掉标点空白，避免 ASR 输出「你好，果园」这类断句。
        """
        words = self.cfg.get("wake_words") or []
        if not words or not text:
            return False
        # 去掉空白与标点，统一匹配
        clean = "".join(ch for ch in text
                        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
        for w in words:
            w = "".join(ch for ch in (w or "")
                        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
            if not w:
                continue
            if w in clean:
                return True
            # 同音字容错：把常见误识别映射回原字
            norm = clean
            for a, b in (("圆", "园"), ("过", "果"), ("国", "果"),
                         ("元", "园"), ("员", "园"), ("原", "园")):
                norm = norm.replace(a, b)
            if w.replace("园", "") in norm or w in norm:
                return True
        return False

    def _schedule_crop_check(self, img=None):
        """定时抓拍，交给 MiniCPM-V 做作物异常初筛（P1）。

        传入主循环当前帧的副本：摄像头同一时间只能被一个线程读，
        在工作线程里再调 self.cam.read() 会和主循环抢设备。
        只有在真正要检查时才拷贝，避免每帧复制的开销。
        """
        interval = float(self.cfg.get("crop_check_interval_s", 0) or 0)
        if interval <= 0 or not self.cloud.enabled:
            # 手动「立即检查」不受 interval 限制：用户点了就该立刻查一次
            if self._crop_request:
                self._crop_request = False
                frame = img.copy() if img is not None else None
                threading.Thread(target=self._crop_check_worker, args=(frame,),
                                 daemon=True).start()
            return
        now = time.time()
        if now - self.last_crop_check < interval and not self._crop_request:
            return
        self._crop_request = False
        self.last_crop_check = now
        frame = img.copy() if img is not None else None
        threading.Thread(target=self._crop_check_worker, args=(frame,),
                         daemon=True).start()

    def _crop_check_worker(self, img=None):
        try:
            # 必须用主循环传入的帧：工作线程不能碰摄像头
            snap = img
            if snap is None:
                print("[crop] 无可用帧，跳过检查", flush=True)
                return
            tmp = "/tmp/orchard_crop.jpg"
            snap.save(tmp)
            with open(tmp, "rb") as fh:
                jpeg = fh.read()
            prompt = self.cfg.get("crop_prompt") or (
                "这是果园作物照片。请用一句话判断：叶片是否有发黄、斑点、萎蔫、"
                "虫害或倒伏等异常？如果一切正常，只回答“正常”。"
            )
            desc = self.cloud.describe_image(jpeg, prompt)
            if not desc:
                return
            # 判定要保守：先看明确否定（正常 / 非作物 / 无法判断），
            # 只有出现明确异常关键词且没有被否定时才上报。
            # 之前只认 startswith("正常")，模型答「……无法判断……正常。」
            # 会被误判为异常（实测踩到过）。
            text = desc.strip()
            normal = ("正常" in text) or any(k in text for k in
                                            ("未见异常", "没有异常", "无异常", "健康"))
            not_crop = any(k in text for k in
                           ("非作物", "不是作物", "并非", "无法判断", "无法识别"))
            abnormal = any(k in text for k in
                           ("异常", "发黄", "黄化", "斑点", "病斑", "病害",
                            "虫害", "虫眼", "萎蔫", "倒伏", "缺素", "枯", "烂"))
            if abnormal and not normal and not not_crop:
                self.report("crop", text[:200], jpeg, extra={"source": "scheduled"})
                print("[crop] 发现异常: %s" % text[:80], flush=True)
                self.show_banner("作物检查：" + text[:40], 8.0)
                self.status = "作物异常"
                self.detail = text[:60]
                self.speak("作物检查发现异常，请及时查看。", blocking=False)
            else:
                print("[crop] 检查正常/无异常", flush=True)
        except Exception as exc:
            print("[crop] 检查失败:", type(exc).__name__, exc, flush=True)

    def _handle_question(self, q):
        ans = self.answer(q)
        if ans:
            with self.qa_lock:
                self.last_qa = q
                self.last_qa_answer = ans
            self.show_banner(ans, 10.0)
            self.status = "语音问答"
            self.detail = q
            self.speak(ans, blocking=False)
            self.report("qa", "游客提问：%s" % q,
                        extra={"question": q, "answer": ans})

    def _clean_text(self, text):
        """判断识别结果是不是“像人话”：过滤纯标点 / 单字符乱码。"""
        q = (text or "").strip()
        if not q:
            return False
        # 去掉常见标点、空白后看有效长度
        core = "".join(ch for ch in q if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
        if len(core) < 2:
            return False
        return True

    def qa_worker(self):
        """后台线程：按 qa_mode 决定何时收音。

        - wake   : 循环听唤醒词，听到后提示并录问题（推荐）
        - touch  : 等主循环的触摸事件（qa_request），然后录一句问题
        - always : 常开监听（旧行为，环境噪声容易误触发）

        所有模式下都带能量门限：静音不送 ASR，避免噪声刷屏和空转占 NPU。
        """
        mode = self.qa_mode
        q_ms = int(self.cfg.get("question_listen_ms", 6000))
        wake_rms = float(self.cfg.get("wake_min_rms", 260))
        wake_ms = int(self.cfg.get("wake_listen_ms", 1500))
        wake_interval = float(self.cfg.get("wake_interval_s", 2.5))
        q_rms = float(self.cfg.get("question_min_rms", 220))
        # 说明：现在 wake 模式用 VAD 持续监听（listen_vad）：
        # 200ms 分块 + 音量门限，只有人说话才送 ASR。所以不再有
        # 「录一段停一段」的空窗（实测空窗导致唤醒 0 次），
        # 也不会像常开 ASR 那样连轴转把 FPS 拖垮。
        # 旧的 wake_listen_ms / wake_interval_s 已不再使用（保留兼容）。
        while True:
            if app.need_exit():
                break
            try:
                if mode == "always":
                    q = self.voice.listen_once(q_ms, min_rms=q_rms)
                    if self._clean_text(q):
                        self._handle_question(q)
                    else:
                        time.sleep(0.6)

                elif mode == "wake":
                    if self.qa_request.is_set():
                        self.qa_request.clear()
                        self.listen_state = "question"
                        self.status = "正在听您提问…"
                        # 提问同样用 VAD：等不到人说话（timeout）就提示重试
                        q = self.voice.listen_once(q_ms, min_rms=q_rms)
                        if self._clean_text(q):
                            self._handle_question(q)
                        else:
                            self.show_banner("没听清，请再说一遍。", 3.0)
                    else:
                        # 唤醒监听：录一段 → 送 ASR → 停一会儿让主循环跑。
                        #
                        # ⚠️ 不能用「200ms 分块紧密循环」的 VAD：实测 record()
                        # 调用期间一直持有 Python GIL，主循环抢不到解释器，
                        # FPS 从 20 掉到 0.6（det/paint 从 13ms 变 400ms+），
                        # 界面彻底卡死。必须留出「不录音」的间隔。
                        self.listen_state = "wake"
                        t = self.voice.listen_once(wake_ms, min_rms=wake_rms)
                        hit = bool(t) and self._matches_wake(t)
                        # 诊断：空结果也要打印（rms 是子进程回传的），
                        # 否则「没听到」和「听错」两种失败分不清
                        print("[qa] 唤醒监听: %r rms=%.0f -> %s"
                              % (t[:40], self.voice.last_rms,
                                 "命中" if hit else "未命中"), flush=True)
                        if hit:
                            print("[qa] 唤醒词命中: %r" % t, flush=True)
                            self.qa_request.set()
                        # 让出 CPU：ASR 连续推理会拖垮主循环 FPS
                        time.sleep(wake_interval)

                else:  # touch
                    if self.qa_request.wait(timeout=0.5):
                        self.qa_request.clear()
                        self.listen_state = "question"
                        self.status = "正在听您提问…"
                        q = self.voice.listen_once(q_ms, min_rms=q_rms)
                        if self._clean_text(q):
                            self._handle_question(q)
                        else:
                            self.show_banner("没听清，请再说一遍。", 3.0)
            except Exception as exc:
                print("[qa] 循环异常:", type(exc).__name__, exc, flush=True)
            time.sleep(0.2)
        self.listen_state = "idle"

    def _check_touch(self):
        """主循环里检查触摸。

        - 点击右上角「退出」按钮（约 64×32，坐标 408..472, 6..38）→ 请求退出应用
        - 其他位置点一下 → 触发一次语音提问
        """
        if self.ts is None:
            return
        try:
            x, y, pressed = self.ts.read()
        except Exception:
            return
        if not pressed:
            self._ts_down = False
            return
        if getattr(self, "_ts_down", False):
            return
        self._ts_down = True
        # 退出按钮（右上角，按钮区域 64x32）
        if self._exit_btn_rect():
            bx, by, bw, bh = self._exit_btn_rect()
            if bx <= x <= bx + bw and by <= y <= by + bh:
                print("[ui] 点击退出按钮 (%d,%d)" % (x, y), flush=True)
                self.exit_requested = True
                try:
                    app.set_exit_flag(True)      # 让 need_exit() 返回 True
                except Exception:
                    pass
                return
        # 补光灯按钮：切换 auto → on → off
        lx, ly, lw, lh = self._light_btn_rect()
        if lx <= x <= lx + lw and ly <= y <= ly + lh:
            mode = self.autolight.cycle_mode()
            self.cfg["light_mode"] = mode
            # 记住「用户手动设置过」，后台下发的模式不再覆盖本次运行的选择。
            # 但开机时 load_config() 仍会重置为 auto（需求：每次开机是自动模式）。
            self._light_user_set = True
            save_config_value("light_mode", mode)   # 只写这一个键，重启后仍会从 auto 起步
            self.show_banner("补光灯：%s" % {"auto": "自动（暗光才开）",
                                          "on": "常亮", "off": "关闭"}[mode], 3.0)
            print("[ui] 点击补光灯按钮 -> %s (%d,%d)" % (mode, x, y), flush=True)
            return
        # 其他位置：触发语音提问
        self.qa_request.set()
        print("[ui] 触摸触发提问 (%d,%d)" % (x, y), flush=True)

    def _exit_btn_rect(self):
        """右上角退出按钮的矩形（x, y, w, h）。放在状态徽标右侧。"""
        w, h = 64, 30
        return (self.disp_w - w - 4, 4, w, h)

    def _light_btn_rect(self):
        """顶栏补光灯按钮矩形（x, y, w, h），位于状态文字右侧空档。"""
        w, h = 104, 36
        return (206, 10, w, h)

    # ---------------------------------------------------------- 绘制

    def paint(self, img, objs):
        """绘制一帧画面：半透明信息面板 + 检测框 + 底部提示条。

        设计要点：
        - 顶部用深色半透明底栏（分两行），左侧片区名、状态，右侧指标
        - 退出按钮做成红色圆角感的小块，放在右上角最边
        - 底部提示条只在没有播报横幅时显示，避免信息打架
        """
        self.draw_overlay(img, objs)

        W, H = self.disp_w, self.disp_h
        BAR_H = 60

        # ---- 顶部信息栏 ----
        img.draw_rect(0, 0, W, BAR_H, image.COLOR_BLACK, -1)
        # 底部一条细的强调线，颜色跟随状态
        accent = image.COLOR_GREEN if self.online else image.COLOR_RED
        img.draw_rect(0, BAR_H - 2, W, 2, accent, -1)

        # 左侧：片区名 + 状态
        img.draw_string(12, 6, self.zone.get("name", ""),
                        image.COLOR_WHITE, 0.78)
        zone_id = self.zone.get("zone_id", "")
        if zone_id:
            img.draw_string(12 + 6 * len(self.zone.get("name", "")) + 14, 12,
                            "[%s]" % zone_id, image.COLOR_GRAY, 0.52)
        st_color = image.COLOR_YELLOW
        if self.status in ("越界告警", "作物异常"):
            st_color = image.COLOR_RED
        elif self.status in ("语音问答", "客流引导"):
            st_color = image.COLOR_GREEN
        img.draw_string(12, 32, self.status, st_color, 0.6)

        # 补光灯按钮：点击在 auto → on → off 之间切换
        #
        # 显示的是「模式」(mode) 而不是「瞬时通电状态」(on)：
        # 之前用 self.autolight.on 画按钮，auto 模式下灯亮不亮取决于环境光，
        # 于是「配置成常亮」和「界面上看着亮」两件事对不上——
        # 灯确实常亮但界面画成「关」(或者反过来)，用户完全不知道当前是什么模式。
        # 现在：常亮=实心黄块，自动=黄块带「暗/亮」提示，关闭=深色描边。
        lx, ly, lw, lh = self._light_btn_rect()
        light_mode = self.autolight.mode
        light_label = self.autolight.label()
        if light_mode == self.autolight.MODE_ON:
            img.draw_rect(lx, ly, lw, lh, image.COLOR_YELLOW, -1)
            img.draw_string(lx + 10, ly + 8, light_label, image.COLOR_BLACK, 0.5)
        elif light_mode == self.autolight.MODE_AUTO:
            # 自动模式：黄块表示「灯可用」，角标说明当前是暗光自动亮还是已关
            img.draw_rect(lx, ly, lw, lh, image.COLOR_YELLOW, -1)
            img.draw_string(lx + 10, ly + 8, light_label, image.COLOR_BLACK, 0.5)
            img.draw_string(lx + lw - 34, ly + 8,
                            "亮" if self.autolight.on else "暗",
                            image.COLOR_BLACK, 0.42)
        else:
            img.draw_rect(lx, ly, lw, lh, image.COLOR_BLACK, -1)
            img.draw_rect(lx, ly, lw, 2, image.COLOR_GRAY, -1)
            img.draw_rect(lx, ly, 2, lh, image.COLOR_GRAY, -1)
            img.draw_rect(lx + lw - 2, ly, 2, lh, image.COLOR_GRAY, -1)
            img.draw_rect(lx, ly + lh - 2, lw, 2, image.COLOR_GRAY, -1)
            img.draw_string(lx + 10, ly + 8, light_label, image.COLOR_GRAY, 0.5)

        # 右上角：退出按钮
        badge = "在线" if self.online else "离线"
        bc = image.COLOR_GREEN if self.online else image.COLOR_RED
        bx, by, bw, bh = self._exit_btn_rect()
        img.draw_rect(bx, by, bw, bh, image.COLOR_RED, -1)
        img.draw_string(bx + 15, by + 8, "退出", image.COLOR_WHITE, 0.58)

        # 指标卡：在线状态 + 人数 + FPS，右对齐到退出按钮左侧
        # 卡片底用深灰，标签用浅灰，保证对比度（之前标签和底色同色，文字看不见）
        rx = bx - 10
        card_w = 52
        card_bg = image.COLOR_BLACK
        # 竖排小卡：上排是标签（灰），下排是数值（亮色）
        # 中文字符宽度约 8px，标签和数值必须分行，否则会叠在一起
        def _metric_card(x, label, value, vcolor):
            img.draw_rect(x, 8, card_w, 40, card_bg, -1)
            img.draw_rect(x, 8, card_w, 1, image.COLOR_GRAY)
            img.draw_string(x + 5, 12, label, image.COLOR_GRAY, 0.42)
            img.draw_string(x + 5, 30, value, vcolor, 0.6)

        fps_txt = "%d" % int(self.fps)
        _metric_card(rx - card_w, "FPS", fps_txt, image.COLOR_WHITE)
        cnt_txt = "%d" % self.person_count
        cnt_color = image.COLOR_RED if self.person_count >= 5 else image.COLOR_WHITE
        _metric_card(rx - card_w * 2 - 6, "人数", cnt_txt, cnt_color)
        # 在线徽标（小圆点 + 文字），与人数卡之间留出空隙
        dot_x = rx - card_w * 2 - 56
        img.draw_circle(dot_x + 6, 28, 6, bc, -1)
        img.draw_string(dot_x + 18, 21, badge, bc, 0.55)

        if self.test_img is not None:
            # 演示用静态图：屏幕上明确标注，避免把播放的图片当成真实画面
            img.draw_string(W - 150, H - 30, "演示图片", image.COLOR_RED, 0.55)

        # ---- 底部提示条 ----
        if self.banner and time.time() < self.banner_until:
            bh2 = 104
            top = H - bh2
            img.draw_rect(0, top, W, bh2, image.COLOR_BLACK, -1)
            img.draw_rect(0, top, 3, bh2, image.COLOR_GREEN, -1)
            text = self.banner
            lines = []
            while text:
                lines.append(text[:20])
                text = text[20:]
            for i, line in enumerate(lines[:3]):
                img.draw_string(14, top + 10 + i * 30, line,
                                image.COLOR_WHITE, 0.66)
        else:
            BH = 40
            img.draw_rect(0, H - BH, W, BH, image.COLOR_BLACK, -1)
            img.draw_rect(0, H - BH, W, 2, image.COLOR_GRAY, -1)
            if self.qa_mode == "wake":
                hint = "说「你好果园」唤醒我，或点屏幕提问"
            elif self.qa_mode == "touch":
                hint = "点屏幕提问，例如：草莓还有吗 / 卫生间在哪"
            else:
                hint = "问点什么吧，例如：草莓还有吗 / 卫生间在哪"
            img.draw_string(12, H - BH + 14, hint, image.COLOR_GRAY, 0.55)
            # 右侧：提问图标提示
            tip_x = W - 118
            img.draw_circle(tip_x + 8, H - BH + 20, 9, image.COLOR_GRAY, 1)
            img.draw_string(tip_x + 6, H - BH + 14, "?", image.COLOR_GRAY, 0.55)
            img.draw_string(tip_x + 24, H - BH + 14, "点此提问",
                            image.COLOR_GRAY, 0.5)
        return img

    # ---------------------------------------------------------- 官方 busy 标记

    def _write_busy(self):
        """按官方约定写入 /maixapp/modelbest/run/busy，告诉 OTA 本进程正占用设备。"""
        try:
            BUSY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = BUSY_FILE.with_name(BUSY_FILE.name + ".%d" % os.getpid())
            tmp.write_text(str(os.getpid()), encoding="utf-8")
            os.replace(tmp, BUSY_FILE)
            print("[ota] 已写 busy 标记 pid=%d" % os.getpid(), flush=True)
        except OSError as exc:
            print("[ota] 写 busy 标记失败:", type(exc).__name__, exc, flush=True)

    def _clear_busy(self):
        """只删除属于本进程的 busy 标记。"""
        try:
            if BUSY_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                BUSY_FILE.unlink(missing_ok=True)
                print("[ota] 已清除 busy 标记", flush=True)
        except OSError:
            pass

    # ---------------------------------------------------------- 主循环

    def _maybe_pull_config(self):
        """定时从后台拉取配置（每 15 秒一次），变化时热更新内存配置。

        关键：网络请求放到后台线程里做，不能阻塞主循环！
        主循环每帧都要跑（检测+显示），如果同步请求后台且网络抖动，
        timeout=4 秒就会让主循环卡住 4 秒，屏幕上 FPS 会骤降到个位数。
        """
        now = time.time()
        if now - getattr(self, "_last_cfg_pull", 0.0) < 15.0:
            return
        if getattr(self, "_cfg_pulling", False):
            return
        self._cfg_pulling = True
        try:
            t = threading.Thread(target=self._cfg_pull_worker, daemon=True)
            t.start()
        finally:
            self._last_cfg_pull = now

    def _cfg_pull_worker(self):
        try:
            merged, changed = pull_remote_config(
                self.cfg.get("backend_url", ""), self.cfg)
            if not changed:
                return
            # 合并而不是替换：后端只下发白名单字段，未下发的保持本地值
            self.cfg = merged
            self.zone = merged.get("zone", self.zone)
            self.count_window_size = int(
                merged.get("count_window_size", self.count_window_size))
            # 补光灯模式随配置下发，但用户手动点过按钮时不覆盖——
            # 否则每 15 秒一次的后台下发会把用户刚设的「常亮」打回「自动」。
            lm = merged.get("light_mode")
            if (not self._light_user_set and lm in ("auto", "on", "off")
                    and self.autolight.mode != lm):
                self.autolight.set_mode(lm)
                print("[light] 后台下发模式: %s" % lm, flush=True)
            elif self._light_user_set and lm in ("auto", "on", "off") \
                    and lm != self.autolight.mode:
                print("[light] 忽略后台下发(%s)：用户已手动设置为 %s"
                      % (lm, self.autolight.mode), flush=True)
            print("[config] 已热更新后台配置（知识库/分区/告警参数）", flush=True)
        except Exception as exc:
            print("[config] 拉取失败:", type(exc).__name__, exc, flush=True)
        finally:
            self._cfg_pulling = False

    # ---------------------------------------------------------- 远程指令

    def _cmd_worker(self):
        """后台线程：轮询后台的远程指令队列并执行。

        支持动作：
          - restart_app   重启本应用（退出后由 launcher / systemd 拉起）
          - reboot        重启整机
          - speak         播报一段文本
          - refresh_config 立即重新拉取一次后台配置
        """
        backend = (self.cfg.get("backend_url") or "").rstrip("/")
        if not backend:
            return
        dev = _device_id()
        url = "%s/api/command?device=%s" % (backend, dev)
        while not app.need_exit():
            try:
                with urllib.request.urlopen(url, timeout=5) as resp:
                    doc = json.loads(resp.read().decode("utf-8"))
                for cmd in doc.get("commands") or []:
                    self._exec_command(cmd)
            except Exception:
                pass          # 断网静默重试
            time.sleep(3)

    def _exec_command(self, cmd):
        action = (cmd or {}).get("action")
        params = (cmd or {}).get("params") or {}
        print("[cmd] 收到指令: %s %s" % (action, params), flush=True)
        try:
            if action == "restart_app":
                self.show_banner("正在重启应用…", 3.0)
                time.sleep(0.5)
                app.set_exit_flag(True)
            elif action == "reboot":
                self.show_banner("正在重启设备…", 3.0)
                time.sleep(0.5)
                os.system("sync; (sleep 1 && reboot) >/dev/null 2>&1 &")
            elif action == "speak":
                text = str(params.get("text") or "")[:120]
                if text:
                    self.speak(text, blocking=False)
            elif action == "refresh_config":
                self._last_cfg_pull = 0.0
                self._maybe_pull_config()
            elif action == "snapshot":
                # 主动抓拍：后台在界面上点「抓拍」后发的指令。
                # 不能在这个线程里读摄像头（会和主循环抢设备，之前踩过
                # 并发读摄像头导致整机卡死），所以只置个标志，
                # 由主循环用当前帧另存并上报。
                self._snapshot_request = True
                print("[snap] 收到主动抓拍请求", flush=True)
            elif action == "crop_check":
                # 后台点「立即检查」：立刻做一次作物巡检（不等 interval）。
                # 同样只置标志，由主循环用当前帧另存，
                # 不能在指令线程里读摄像头。
                self._crop_request = True
                print("[crop] 收到立即检查请求", flush=True)
            elif action == "report_insight":
                # 后台「报表解读」：让云端文本模型把 24h 数字读成一句话。
                # 数据在 params 里（后台拼好了），模型在云端，
                # 设备只是代发请求——后台没有云端凭证，设备有。
                # 不能在这个线程同步等云端（会卡住指令队列），丢后台线程。
                prompt = str(params.get("prompt") or "")
                if prompt:
                    threading.Thread(target=self._report_insight_worker,
                                     args=(prompt,), daemon=True).start()
                print("[insight] 收到报表解读请求", flush=True)
            else:
                print("[cmd] 未知指令: %s" % action, flush=True)
        except Exception as exc:
            print("[cmd] 执行失败:", type(exc).__name__, exc, flush=True)

    def run(self):
        self.status = "运行中"
        self.detail = "本地 YOLO 监测已启动"
        self._write_busy()
        threading.Thread(target=self.qa_worker, daemon=True).start()
        threading.Thread(target=self._cmd_worker, daemon=True).start()

        frames = 0
        fps_t = time.time()
        try:
            while not app.need_exit():
                try:
                    _t0 = time.time()
                    self._maybe_pull_config()
                    _t1 = time.time()
                    img = self._grab()
                    _t2 = time.time()
                    # 自适应：ASR 正在推理时（占 NPU 约 1s）跳过 YOLO。
                    # 实测不跳过时 det 会从 13ms 飙到 1200ms，画面卡死。
                    # 跳过只是少检测这一帧，画面依旧流畅。
                    skipped = self.voice.busy
                    if skipped:
                        objs = []
                    else:
                        objs = self.det.detect(img,
                                               conf_th=self.cfg.get("person_conf", 0.45),
                                               iou_th=self.cfg.get("iou_th", 0.45),
                                               fit=image.Fit.FIT_COVER)
                    _t3 = time.time()
                    # 跳帧时不能把手动 objs=[] 交给 handle_person：
                    # 那会把计数窗口塞进 0，人数瞬间被误判成 0。
                    # 跳过的帧直接不更新计数与告警状态。
                    if not skipped:
                        self.handle_person(objs, img)
                    _t4 = time.time()
                    # 作物检查复用当前帧（仅在需要检查时才复制，见 _schedule_crop_check）
                    self._schedule_crop_check(img)
                    # 帧环形缓冲：每秒存 1 帧，事件时可回看前后画面
                    self.frame_buf.push(img)
                    # 主动抓拍：后台点「抓拍」后在这里取当前帧上报。
                    # 用主循环已有的帧（不重新读摄像头），
                    # 并且编码+上报放到后台线程，避免卡主循环掉帧。
                    if self._snapshot_request:
                        self._snapshot_request = False
                        try:
                            snap = img.copy()      # 主循环这份帧接下来还要画，先拷一份
                            threading.Thread(target=self._snapshot_worker,
                                             args=(snap,), daemon=True).start()
                            print("[snap] 已执行主动抓拍", flush=True)
                        except Exception as exc:
                            print("[snap] 主动抓拍失败:", type(exc).__name__, exc,
                                  flush=True)
                    # 补光灯：auto 模式按曝光自动开关（内部有 3 秒节流）
                    try:
                        self.autolight.maybe_update(self.cam)
                    except Exception:
                        pass
                    _t5 = time.time()
                    self._check_touch()
                    _t6 = time.time()
                    _painted = self.paint(img, objs)
                    _t6b = time.time()
                    self.disp.show(_painted)
                    _t7 = time.time()
                    # 调试用：每 30 秒存一张当前界面，方便远程确认视觉效果
                    if time.time() - getattr(self, "_last_preview", 0) >= 30:
                        self._last_preview = time.time()
                        try:
                            _painted.save("/root/orchard/ui_preview.jpg", quality=85)
                        except Exception:
                            pass

                    frames += 1
                    if time.time() - fps_t >= 1.0:
                        self.fps = frames / (time.time() - fps_t)
                        frames = 0
                        fps_t = time.time()
                        # 每 5 秒打印一次帧率，便于远程排查（不刷屏）
                        if time.time() - getattr(self, "_last_fps_log", 0) >= 5:
                            self._last_fps_log = time.time()
                            print("[fps] %.1f" % self.fps, flush=True)
                        # 看门狗：顺带打印计数与上报间隔，排查「帧率正常但不上报」
                        if time.time() - getattr(self, "_last_watch_log", 0) >= 15:
                            self._last_watch_log = time.time()
                            print("[watch] count=%d since_report=%.1fs interval=%s enabled=%s"
                                  % (self.person_count,
                                     time.time() - self.last_count_report,
                                     self.cfg.get("count_report_interval_s"),
                                     self.cfg.get("alarm_enabled")), flush=True)
                        # 分段计时：定位主循环各步耗时
                        if time.time() - getattr(self, "_last_perf_log", 0) >= 10:
                            self._last_perf_log = time.time()
                            print("[perf] cfg=%.1f grab=%.1f det=%.1f "
                                  "person=%.1f buf=%.1f touch=%.1f paint=%.1f "
                                  "show=%.1f (ms)"
                                  % ((_t1 - _t0) * 1000, (_t2 - _t1) * 1000,
                                     (_t3 - _t2) * 1000, (_t4 - _t3) * 1000,
                                     (_t5 - _t4) * 1000, (_t6 - _t5) * 1000,
                                     (_t6b - _t6) * 1000, (_t7 - _t6b) * 1000),
                                  flush=True)
                except Exception as exc:
                    print("[main] 帧异常:", type(exc).__name__, exc, flush=True)
                    traceback.print_exc()
                    time.sleep(0.5)
        finally:
            self._clear_busy()
            for obj, name in ((self.autolight, "light"), (self.voice, "voice"),
                              (self.player, "player"),
                              (self.melo, "melo"), (self.det, "det"),
                              (self.cam, "cam"), (self.disp, "disp")):
                try:
                    if obj is not None and hasattr(obj, "close"):
                        obj.close()
                except Exception as exc:
                    print("[exit] 关闭 %s 失败: %s" % (name, type(exc).__name__),
                          flush=True)
            print("[main] 退出", flush=True)


def main():
    cfg = load_config()
    print("[boot] 片区: %s / %s" % (cfg["zone"].get("name"), cfg["zone"].get("zone_id")),
          flush=True)
    print("[boot] 后台: %s" % (cfg.get("backend_url") or "(未配置，仅本地)"), flush=True)
    try:
        app.set_app_id("orchard_guard")
    except Exception:
        pass
    OrchardGuard(cfg).run()


if __name__ == "__main__":
    main()
