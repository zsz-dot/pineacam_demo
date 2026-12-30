#!/usr/bin/env python3
"""果园多模态智能感知 Demo —— 事件接收后台

零第三方依赖，只用标准库：python3 server.py 即可运行。

提供：
  POST /api/event     接收板端上报事件（JSON）
  GET  /api/events    事件列表（最近 N 条）
  GET  /api/zones     片区状态与客流
  GET  /api/heat      客流热力（各片区人数 + 最近趋势）
  GET  /api/stats     汇总统计
  GET  /               简易 Web 面板（实时轮询）
  GET  /shot/<id>     抓拍图片

数据落在同目录的 data/ 下：events.jsonl（事件流）+ shots/（图片）。
"""

import base64
import json
import os
import threading
import time
import urllib.request
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import analytics

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
SHOTS = os.path.join(DATA, "shots")
EVENTS_FILE = os.path.join(DATA, "events.jsonl")

MAX_EVENTS = 20000        # 内存里保留的事件条数（实测 6000 条仅占 ~2MB）
MAX_REPLAY_FRAMES = 15        # 单事件最多保留的回放帧数
MAX_SHOT_BYTES = 4 * 1024 * 1024
OFFLINE_TIMEOUT_S = 180          # 超过 N 秒没有心跳/事件就视为离线
HEARTBEAT_FIELDS = ("device", "zone_id", "ts")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")   # 告警推送（可选）
# API Token：设置后，/api/* 需要带 X-Api-Token 或 ?token= 才放行。
# 不设置则保持内网演示的免鉴权模式（公网部署必须设置）。
API_TOKEN = os.environ.get("API_TOKEN", "")
# 这些路径不受鉴权限制：健康检查与看板静态页
PUBLIC_PATHS = ("/", "/index.html", "/api/health")
CONFIG_FILE = os.path.join(DATA, "config.json")   # 后台可编辑的配置（知识库 / 分区）

# 允许后台编辑并下发到板端的配置项（白名单）
EDITABLE_KEYS = ("kb", "alarm_zone", "zone", "alarm_enabled", "alarm_cooldown_s",
                 "person_conf", "count_window_size", "alarm_confirm_frames",
                 "alarm_gap_frames", "alarm_min_area", "crop_check_interval_s",
                 "crop_prompt", "alarm_vision_desc", "alarm_vision_prompt",
                 "wake_words", "light_mode", "light_duty",
                 "regions")

# 绘制区域：摄像头像素坐标系（640x480）里的矩形。
# 每项：{id, name, x, y, w, h, color, count, enabled}
# 后台看图手绘矩形 -> 保存 -> 板端按框统计区域内人数。
REGION_COLORS = ("#B4362A", "#2E6B48", "#9A6B12", "#2B5F8C", "#6B3F8C")
REGION_MAX = 32          # 最多 32 个区域，防止配置被写坏

_lock = threading.Lock()
_events = []          # 最近事件（倒序存储的列表，index 0 = 最新）
_counters = defaultdict(int)
_zone_state = {}      # zone_id -> {count, last_seen, status}
_zone_timeline = defaultdict(list)   # zone_id -> [(ts, count)] 最近 30 分钟采样
_devices = {}         # device_id -> {zone_id, last_seen, name}
_offline_alerted = set()            # 已推送过离线告警的设备，避免重复刷
_config = {}          # 后台可编辑配置（仅 EDITABLE_KEYS）

# 报表解读（AI 小结）：后台算好 24h 数字 —— 发给设备 -> 设备用云端模型
# 读成一句话 -> 结果作为 system/insight 事件回来。
# 设备有 MAP 凭证，后台没有，所以模型调用必须由设备代发。
_insight = {"text": "", "ts": 0.0, "request_id": "", "pending": False}


def _load_config():
    """读取后台配置覆盖文件（不存在则为空）。"""
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
            if isinstance(doc, dict):
                _config.update({k: v for k, v in doc.items() if k in EDITABLE_KEYS})
        except Exception:
            pass


def _save_config():
    try:
        os.makedirs(DATA, exist_ok=True)
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_config, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)
        return True
    except Exception:
        return False


def _validate_config(patch):
    """校验并返回规范化后的配置片段；非法字段静默丢弃，避免把脏数据下发到板端。"""
    out = {}
    if not isinstance(patch, dict):
        return out
    if "kb" in patch and isinstance(patch["kb"], dict):
        kb = {}
        for k, v in patch["kb"].items():
            k, v = str(k).strip(), str(v).strip()
            if k and v:
                kb[k[:60]] = v[:300]
        out["kb"] = kb
    if "zone" in patch and isinstance(patch["zone"], dict):
        z = patch["zone"]
        out["zone"] = {
            "zone_id": str(z.get("zone_id", "A1"))[:24],
            "name": str(z.get("name", ""))[:40],
            "lat": float(z.get("lat", 0) or 0),
            "lng": float(z.get("lng", 0) or 0),
            "note": str(z.get("note", ""))[:120],
        }
    if "alarm_zone" in patch and isinstance(patch["alarm_zone"], dict):
        az = patch["alarm_zone"]
        try:
            out["alarm_zone"] = {
                "x": max(0, int(az.get("x", 0))),
                "y": max(0, int(az.get("y", 0))),
                "w": max(1, min(640, int(az.get("w", 520)))),
                "h": max(1, min(480, int(az.get("h", 330)))),
            }
        except (TypeError, ValueError):
            pass
    if "alarm_enabled" in patch:
        out["alarm_enabled"] = bool(patch["alarm_enabled"])
    for key, lo, hi in (("alarm_cooldown_s", 1, 600),
                        ("person_conf", 0.05, 0.95),
                        ("alarm_min_area", 0, 20000),
                        ("alarm_confirm_frames", 1, 30),
                        ("alarm_gap_frames", 0, 60),
                        ("count_window_size", 1, 30),
                        ("crop_check_interval_s", 0, 86400)):
        if key in patch:
            try:
                v = float(patch[key]) if key == "person_conf" else int(patch[key])
                out[key] = max(lo, min(hi, v))
            except (TypeError, ValueError):
                pass
    if "crop_prompt" in patch:
        out["crop_prompt"] = str(patch["crop_prompt"])[:300]
    # 越界告警时用视觉模型描述现场（MiniCPM-V）
    if "alarm_vision_desc" in patch:
        out["alarm_vision_desc"] = bool(patch["alarm_vision_desc"])
    if "alarm_vision_prompt" in patch:
        out["alarm_vision_prompt"] = str(patch["alarm_vision_prompt"])[:300]
    if "wake_words" in patch and isinstance(patch["wake_words"], list):
        out["wake_words"] = [str(w).strip()[:20] for w in patch["wake_words"] if str(w).strip()][:8]
    # 补光灯模式：只接受三个合法值。
    # 之前 light_mode 虽在 EDITABLE_KEYS 里，但这里没有对应分支，
    # POST 会被静默丢弃（saved 里没有它），后台改不动灯的模式。
    if "light_mode" in patch:
        lm = str(patch["light_mode"]).strip().lower()
        if lm in ("auto", "on", "off"):
            out["light_mode"] = lm
    if "light_duty" in patch:
        try:
            out["light_duty"] = max(0, min(100, int(patch["light_duty"])))
        except (TypeError, ValueError):
            pass
    if "regions" in patch and isinstance(patch["regions"], list):
        out["regions"] = _normalize_regions(patch["regions"])
    return out


def _normalize_regions(items):
    """校验并归一化绘制区域列表。

    区域是摄像头像素坐标（640x480）里的矩形，后台手绘产生，
    所以这里要做边界裁剪和去重，防止一个坏框下发到板端。
    """
    out = []
    seen = set()
    for it in items[:REGION_MAX]:
        if not isinstance(it, dict):
            continue
        try:
            x = max(0, min(639, int(it.get("x", 0))))
            y = max(0, min(479, int(it.get("y", 0))))
            w = max(1, min(640 - x, int(it.get("w", 0) or 0)))
            h = max(1, min(480 - y, int(it.get("h", 0) or 0)))
        except (TypeError, ValueError):
            continue
        if w < 4 or h < 4:
            continue                      # 太小的框多半是误点击
        name = str(it.get("name", "")).strip()[:24] or "区域"
        color = str(it.get("color", "")).strip()
        if color not in REGION_COLORS:
            color = REGION_COLORS[len(out) % len(REGION_COLORS)]
        key = (x, y, w, h)
        if key in seen:
            continue                      # 同位置的重复框丢弃
        seen.add(key)
        out.append({
            "id": str(it.get("id", ""))[:32] or ("r%d" % (len(out) + 1)),
            "name": name,
            "x": x, "y": y, "w": w, "h": h,
            "color": color,
            "enabled": bool(it.get("enabled", True)),
        })
    return out


def _check_auth(handler):
    """校验 API Token。返回 True 表示放行。"""
    if not API_TOKEN:
        return True          # 未配置 token → 免鉴权（内网演示模式）
    path = handler.path.split("?")[0]
    if path in PUBLIC_PATHS:
        return True
    # 1) 请求头
    token = handler.headers.get("X-Api-Token") or ""
    # 2) 查询参数
    if not token:
        try:
            qs = parse_qs(urlparse(handler.path).query)
            token = (qs.get("token") or [""])[0]
        except Exception:
            token = ""
    if not token:
        # 3) Bearer 头
        auth = handler.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            token = auth[7:].strip()
    return token == API_TOKEN


def _build_insight_prompt(rep):
    """把 24h 报表数字拼成给云端文本模型的提示词。

    只给模型「事实数字」，让它输出一句话的人工解读。
    不在这里生成结论 —— 结论必须来自模型，前端只展示。
    """
    visits = rep.get("visits") or 0
    alarms = rep.get("alarms") or {}
    by_hour = rep.get("visits_by_hour") or {}
    peak = (rep.get("avg_peak") or [{}])[0]
    quiet = (rep.get("avg_quiet") or [{}])[0]
    rec = (rep.get("recommendation") or {}).get("suggestion") or ""
    hour_lines = []
    for h in sorted(int(k) for k in by_hour.keys()):
        v = by_hour[str(h)] or 0
        if v > 0:
            hour_lines.append("%d点:%d人" % (h, v))
    parts = [
        "你是果园运营的分析助手。请根据下面这份近 24 小时的客流数据，",
        "用一句简洁的中文总结（不超过 60 字）：说明客流高峰在什么时段、",
        "空闲时段是什么时候、有什么运营建议。只输出一句话，不要分点，不要寒暄。",
        "",
        "数据：",
        "今日到访 %d 人次" % visits,
        "各时段人次：%s" % ("，".join(hour_lines) if hour_lines else "暂无"),
        "高峰时段：%s" % (peak.get("label") or "暂无"),
        "空闲时段：%s" % (quiet.get("label") or "暂无"),
        "越界告警 %d 次" % int(alarms.get("intrusion") or 0),
        "作物异常 %d 次" % int(alarms.get("crop") or 0),
    ]
    if rec:
        parts.append("系统规则给出的建议：%s" % rec)
    return "\n".join(parts)


def _push_webhook(title, text, level="warn"):
    """可选：把告警推到群机器人 / 自建服务。失败不影响主流程。"""
    if not WEBHOOK_URL:
        return
    try:
        payload = {"title": title, "text": text, "level": level,
                   "ts": time.time()}
        req = urllib.request.Request(
            WEBHOOK_URL, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


def _touch_device(ev):
    """记录设备最近一次活跃时间与健康指标，用于离线检测和健康监控。"""
    # offline/online 是后台自己写的事件，不代表设备刚刚上报
    if ev.get("type") in ("offline", "online"):
        return
    dev = ev.get("device") or "unknown"
    zone = ev.get("zone") or {}
    d = _devices.setdefault(dev, {"device": dev, "zone_id": zone.get("zone_id"),
                                  "zone_name": zone.get("name"), "last_seen": 0})
    d["last_seen"] = ev.get("ts", time.time())
    if zone.get("zone_id"):
        d["zone_id"] = zone.get("zone_id")
        d["zone_name"] = zone.get("name")
    health = ev.get("health")
    if isinstance(health, dict) and health:
        d["health"] = dict(health)
        d["health_ts"] = ev.get("ts", time.time())
        _check_health(dev, d, health)
    # 绘制区域的人数：板端按区域统计好一起上报
    rc = ev.get("region_counts")
    if isinstance(rc, dict) and rc:
        d["region_counts"] = {str(k): int(v or 0) for k, v in rc.items()}
        d["region_counts_ts"] = ev.get("ts", time.time())
    # 补光灯状态：mode 是配置的模式，on 是此刻是否通电。
    # 实时上报路径也要记，之前只写进了历史恢复路径，
    # 结果 /api/devices 的 light_summary 一直是 Unknown。
    if ev.get("light_mode"):
        d["light_mode"] = ev["light_mode"]
        d["light_on"] = bool(ev.get("light_on"))
    if dev in _offline_alerted:
        _offline_alerted.discard(dev)
        _push_webhook("设备恢复在线", "%s（%s）已恢复上报" % (dev, d.get("zone_name")), "info")
        _append_event({"type": "online", "ts": time.time(), "zone": zone,
                       "desc": "设备 %s 恢复在线" % dev, "device": dev})


# 健康阈值（超过即告警并记 health 事件）
HEALTH_TEMP_WARN = 70.0        # 芯片温度 ℃
HEALTH_MEM_LOW_MB = 40         # 可用内存低于此值告警
HEALTH_LOAD_WARN = 8.0         # 1 分钟负载
_health_alerted = {}           # device -> 最近一次告警的指标名集合，避免刷屏

# 设备远程指令：后台下发 {device: [cmd,...]}，板端轮询 GET /api/command?device=xxx 取走
_commands = {}
_command_results = {}          # device -> 最近一次指令执行结果


def queue_command(dev, action, **params):
    """给设备排一条远程指令（重启应用 / 重启系统 / 播报文本 等）。"""
    with _lock:
        _commands.setdefault(dev, []).append(
            {"action": action, "params": params, "ts": time.time()})
    return True


def take_commands(dev):
    """板端取走自己的待执行指令。"""
    with _lock:
        return _commands.pop(dev, [])


def record_command_result(dev, result):
    with _lock:
        _command_results[dev] = result
    _append_event({"type": "command", "ts": time.time(), "zone": {},
                   "desc": "设备 %s 指令结果: %s" % (dev, result.get("message", "")),
                   "device": dev})


def _check_health(dev, d, health):
    """设备健康巡检：温度过高 / 内存过低 / 负载过高 → webhook 告警 + 事件。"""
    try:
        temp = float(health.get("temp_c") or 0)
        mem_avail = float(health.get("mem_avail_mb") or 0)
        load1 = float(health.get("load1") or 0)
    except (TypeError, ValueError):
        return
    issues = []
    if temp >= HEALTH_TEMP_WARN:
        issues.append(("temperature", "温度 %.1f℃ 偏高" % temp))
    if 0 < mem_avail < HEALTH_MEM_LOW_MB:
        issues.append(("memory", "可用内存仅 %.0fMB" % mem_avail))
    if load1 >= HEALTH_LOAD_WARN:
        issues.append(("load", "负载 %.1f 偏高" % load1))
    prev = _health_alerted.get(dev, set())
    now_issues = {k for k, _ in issues}
    new_issues = [(k, m) for k, m in issues if k not in prev]
    _health_alerted[dev] = now_issues
    for kind, msg in new_issues:
        zone = d.get("zone_id") or "-"
        _push_webhook("设备健康告警", "%s（%s）%s" % (dev, zone, msg), "warn")
        _append_event({"type": "health", "ts": time.time(),
                       "zone": {"zone_id": d.get("zone_id"),
                                "name": d.get("zone_name")},
                       "desc": "设备 %s %s" % (dev, msg), "device": dev,
                       "health": dict(health)})


def _check_offline():
    """定期巡检设备活跃时间，超时则推送离线告警。"""
    now = time.time()
    alerts = []
    with _lock:
        for dev, d in _devices.items():
            if now - d.get("last_seen", 0) > OFFLINE_TIMEOUT_S and dev not in _offline_alerted:
                _offline_alerted.add(dev)
                alerts.append(dict(d))
    for d in alerts:
        _push_webhook("设备离线", "%s（%s）超过 %d 秒没有上报" %
                      (d["device"], d.get("zone_name"), OFFLINE_TIMEOUT_S), "err")
        _append_event({"type": "offline", "ts": time.time(),
                       "zone": {"zone_id": d.get("zone_id"), "name": d.get("zone_name")},
                       "desc": "设备 %s 离线" % d["device"], "device": d["device"]})


def _ensure_dirs():
    os.makedirs(SHOTS, exist_ok=True)


def _load_existing():
    """重启后把历史事件读回来，方便演示时连续展示。"""
    if not os.path.exists(EVENTS_FILE):
        return
    try:
        with open(EVENTS_FILE, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-MAX_EVENTS:]
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        _events.append(ev)
        _counters[ev.get("type", "unknown")] += 1
        _update_zone(ev)
    # 文件是「旧 → 新」追加，内存里 _events[0] 必须是最新
    # （/api/events 直接切片返回）。不倒序的话重启后事件流会从最旧开始，
    # 页面顶部停在几周前的旧事件（实测停在 12/21）。
    _events.reverse()
    # 顺便把设备清单从历史事件里恢复出来（_devices 是内存态，
    # 重启后要等下一次心跳才有数据，看板会空白 20 秒）
    now_ts = time.time()
    for ev in reversed(_events):
        dev = ev.get("device")
        if not dev:
            continue
        # offline 是后台自己写的状态事件，不是设备上报，不能拿它的时间戳
        # 当作 last_seen（否则幽灵设备会被误判成"刚刚还在线"）
        if ev.get("type") in ("offline", "online"):
            continue
        ts = ev.get("ts") or 0
        # 太久没上报的设备（旧固件换机后残留的幽灵设备）不要恢复：
        # 否则重启后离线巡检会把它当成「刚掉线的设备」误发告警。
        # 实测残留过 "pineacam"（最后一次上报是 42 小时前）。
        if now_ts - ts > OFFLINE_TIMEOUT_S * 20:
            continue
        zone = ev.get("zone") or {}
        d = _devices.setdefault(dev, {"device": dev, "zone_id": zone.get("zone_id"),
                                      "zone_name": zone.get("name"), "last_seen": 0})
        if ts >= d.get("last_seen", 0):
            d["last_seen"] = ts
            if zone.get("zone_id"):
                d["zone_id"] = zone.get("zone_id")
                d["zone_name"] = zone.get("name")
            # 补光灯状态：mode 是配置的模式，on 是此刻是否通电。
            # 两个都留着，看板才能区分「配置成常亮」和「灯实际亮着」。
            if ev.get("light_mode"):
                d["light_mode"] = ev["light_mode"]
                d["light_on"] = bool(ev.get("light_on"))
            h = ev.get("health")
            if isinstance(h, dict) and h:
                d["health"] = dict(h)
                d["health_ts"] = ts
            # 绘制区域的人数：板端按区域统计好一起上报
            rc = ev.get("region_counts")
            if isinstance(rc, dict) and rc:
                d["region_counts"] = {str(k): int(v or 0)
                                      for k, v in rc.items()}
                d["region_counts_ts"] = ts


def _update_zone(ev):
    zone = ev.get("zone") or {}
    zid = zone.get("zone_id")
    # 没有片区信息的事件（如远程指令回执）不建立片区条目，
    # 否则会多出一个空片区，污染在线点位统计和热力图。
    if not zid:
        return
    st = _zone_state.setdefault(zid, {"count": 0, "last_seen": 0, "zone": zone})
    st["zone"] = zone
    st["last_seen"] = ev.get("ts", 0)
    delta = ev.get("person_delta", 0)
    if delta:
        st["count"] = max(0, st["count"] + delta)
    if ev.get("type") == "person_count":
        st["count"] = max(0, ev.get("person_count", st["count"]))
    # 客流热力：记录每个片区最近 30 分钟的人数采样，供前端热力图使用
    now = ev.get("ts", 0) or time.time()
    tl = _zone_timeline[zid]
    tl.append((now, st["count"]))
    cutoff = now - 30 * 60
    while tl and tl[0][0] < cutoff:
        tl.pop(0)


def _append_event(ev):
    with _lock:
        _events.insert(0, ev)
        del _events[MAX_EVENTS:]
        _counters[ev.get("type", "unknown")] += 1
        _update_zone(ev)
    try:
        with open(EVENTS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _save_replay(ev):
    """事件里带 replay 帧列表就落盘，返回 replay 文件名列表。

    录像回放：板端在事件上报时附带事发前 N 秒的关键帧（每秒 1 帧）。
    """
    frames = ev.get("replay")
    if not isinstance(frames, list) or not frames:
        return []
    saved = []
    ev["replay"] = []
    for i, fr in enumerate(frames[:MAX_REPLAY_FRAMES]):
        try:
            blob = fr.get("image_b64")
            offset = fr.get("offset_s", 0)
            raw = base64.b64decode(blob, validate=True)
        except Exception:
            continue
        if not raw or len(raw) > MAX_SHOT_BYTES:
            continue
        base = ev.get("shot_id") or ("%d_%s" % (int(time.time() * 1000),
                                                os.urandom(3).hex()))
        name = "%s_r%02d_%s.jpg" % (base, i, str(offset).replace("-", "m"))
        try:
            with open(os.path.join(SHOTS, name), "wb") as fh:
                fh.write(raw)
        except OSError:
            continue
        saved.append({"file": name, "offset_s": offset})
    ev["replay_saved"] = saved
    return saved


def _save_shot(ev):
    """事件里带 base64 抓拍就落盘，返回 shot_id。"""
    blob = ev.pop("image_b64", None)
    if not blob:
        return None
    try:
        raw = base64.b64decode(blob, validate=True)
    except Exception:
        return None
    if not raw or len(raw) > MAX_SHOT_BYTES:
        return None
    shot_id = ev.get("shot_id") or ("%d_%s" % (int(time.time() * 1000), os.urandom(3).hex()))
    ev["shot_id"] = shot_id
    path = os.path.join(SHOTS, shot_id + ".jpg")
    try:
        with open(path, "wb") as fh:
            fh.write(raw)
    except OSError:
        return None
    return shot_id


# 看板页面独立成 dashboard.html：模板里有大量 JS 引号，写在 Python 三引号里
# 容易被转义吞掉（踩过：JS 语法错 → 整段脚本不执行 → 页面全空白）。
# 改文件后用 `node --check` 直接校验，不用再走 Python 字符串。
_dash_path = os.path.join(HERE, "dashboard.html")
with open(_dash_path, "r", encoding="utf-8") as _fh:
    DASH_HTML = _fh.read()



class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # 保持终端干净

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not _check_auth(self):
            return self._send(401, b'{"error":"unauthorized"}',
                              "application/json")
        if u.path in ("/", "/index.html"):
            return self._send(200, DASH_HTML, "text/html; charset=utf-8")
        if u.path == "/api/health":
            now = time.time()
            with _lock:
                devs = [dict(d, online=(now - d.get("last_seen", 0)) <= OFFLINE_TIMEOUT_S)
                        for d in _devices.values()]
            return self._send(200, json.dumps({
                "ok": True,
                "zones": len(_zone_state),
                "devices": devs,
                "events": sum(_counters.values()),
            }, ensure_ascii=False))
        if u.path == "/api/stats":
            with _lock:
                # 前端读的是扁平字段（zone_id / name / count），这里摊平，
                # 之前直接给 {"count","last_seen","zone":{...}} 前端读不到名字
                zones = []
                for zid, st in _zone_state.items():
                    z = st.get("zone") or {}
                    zones.append({
                        "zone_id": z.get("zone_id") or zid,
                        "name": z.get("name") or zid,
                        "lat": z.get("lat"),
                        "lng": z.get("lng"),
                        "note": z.get("note"),
                        "count": st.get("count", 0),
                        "last_seen": st.get("last_seen", 0),
                    })
                stats = {"total": sum(_counters.values()),
                         "by_type": dict(_counters),
                         "zones": zones}
            return self._send(200, json.dumps(stats, ensure_ascii=False))
        if u.path == "/api/events":
            limit = int(q.get("limit", ["50"])[0])
            with _lock:
                evs = _events[:limit]
            return self._send(200, json.dumps({"events": evs}, ensure_ascii=False))
        if u.path == "/api/zones":
            with _lock:
                zs = list(_zone_state.values())
            return self._send(200, json.dumps({"zones": zs}, ensure_ascii=False))
        if u.path == "/api/insight":
            # 报表解读（AI 小结）：设备用云端文本模型把 24h 数字读成一句话。
            # 没有就返回空文本，前端显示「点一下生成解读」。
            with _lock:
                snap = dict(_insight)
            return self._send(200, json.dumps(snap, ensure_ascii=False))
        if u.path == "/api/report":
            # 数据分析报表（P3）：客流趋势 / 峰值时段 / 采摘建议
            try:
                rep = analytics.build_report(list(_events))
            except Exception as exc:
                return self._send(500, json.dumps(
                    {"error": "report failed: %s" % type(exc).__name__},
                    ensure_ascii=False))
            return self._send(200, json.dumps(rep, ensure_ascii=False))
        if u.path == "/api/heat":
            # 客流热力数据：按片区给出人数与最近趋势
            now = time.time()
            out = []
            with _lock:
                for zid, st in _zone_state.items():
                    zone = st.get("zone") or {}
                    tl = [{"t": t, "v": v} for t, v in _zone_timeline.get(zid, [])]
                    out.append({
                        "zone_id": zid,
                        "name": zone.get("name") or zid,
                        "lat": zone.get("lat"),
                        "lng": zone.get("lng"),
                        "count": st.get("count", 0),
                        "last_seen": st.get("last_seen", 0),
                        "stale": (now - st.get("last_seen", 0)) > 120,
                        "trend": tl[-120:],          # 最近 120 个采样点
                    })
            out.sort(key=lambda x: -x["count"])
            return self._send(200, json.dumps({"zones": out, "generated_at": now},
                                              ensure_ascii=False))
        if u.path == "/api/command":
            qs = parse_qs(urlparse(self.path).query)
            dev = (qs.get("device") or [""])[0]
            cmds = take_commands(dev) if dev else []
            return self._send(200, json.dumps({"commands": cmds}, ensure_ascii=False))
        if u.path == "/api/devices":
            now = time.time()
            with _lock:
                ds = []
                for d in list(_devices.values()):
                    if now - d.get("last_seen", 0) > OFFLINE_TIMEOUT_S * 20:
                        continue          # 幽灵设备（很久以前换掉的那台）不展示
                    item = dict(d, online=(now - d.get("last_seen", 0)) <= OFFLINE_TIMEOUT_S)
                    h = d.get("health") or {}
                    item["health_summary"] = {
                        "temp_c": h.get("temp_c"),
                        "mem_avail_mb": h.get("mem_avail_mb"),
                        "mem_used_pct": h.get("mem_used_pct"),
                        "load1": h.get("load1"),
                        "uptime_s": h.get("uptime_s"),
                        "fresh": (now - d.get("health_ts", 0)) <= 120,
                    }
                    # 补光灯：给一个中文标签，前端直接用，不用自己再映射
                    lm = d.get("light_mode")
                    item["light_summary"] = {
                        "mode": lm,
                        "on": bool(d.get("light_on")),
                        "label": {"auto": "自动", "on": "常亮",
                                  "off": "关闭"}.get(lm, "未知"),
                    }
                    ds.append(item)
            return self._send(200, json.dumps({"devices": ds}, ensure_ascii=False))
        if u.path == "/api/regions":
            # 绘制区域：配置里的矩形 + 各设备上报的实时人数
            now = time.time()
            with _lock:
                regs = list(_config.get("regions") or [])
                devs = list(_devices.values())
            # 只统计在线设备的人数。离线设备的旧计数留着会把
            # 早已删掉的区域又「复活」出来（区域 id 只存在设备上报里）。
            counts = {}
            for d in devs:
                if now - d.get("last_seen", 0) > OFFLINE_TIMEOUT_S:
                    continue
                if now - d.get("region_counts_ts", 0) > OFFLINE_TIMEOUT_S:
                    continue
                for rid, n in (d.get("region_counts") or {}).items():
                    counts[rid] = counts.get(rid, 0) + int(n or 0)
            # 只返回配置里定义的区域。设备可能还在报已经删除的区域 id，
            # 那些没有矩形、没有名字，列出来只会让界面多出一堆空条目。
            out = []
            for r in regs:
                item = dict(r)
                item["count"] = int(counts.get(r.get("id"), 0))
                out.append(item)
            return self._send(200, json.dumps({"regions": out}, ensure_ascii=False))
        if u.path == "/api/route":
            # 多节点联动：给出分流推荐（人数最少的空闲片区）
            now = time.time()
            with _lock:
                zones = []
                for zid, st in _zone_state.items():
                    zone = st.get("zone") or {}
                    zones.append({"zone_id": zid, "name": zone.get("name") or zid,
                                  "count": st.get("count", 0),
                                  "online": (now - st.get("last_seen", 0)) <= 120})
            busy = sorted([z for z in zones if z["count"] >= 5], key=lambda x: -x["count"])
            idle = sorted([z for z in zones if z["online"] and z["count"] < 5],
                          key=lambda x: x["count"])
            recs = [{"from": b["zone_id"], "from_name": b["name"], "to": i["zone_id"],
                     "to_name": i["name"], "count": i["count"]}
                    for b in busy for i in idle[:1]]
            return self._send(200, json.dumps({"recommendations": recs,
                                               "zones": zones}, ensure_ascii=False))
        if u.path == "/api/config":
            # 后台配置下发：板端定时拉取，覆盖本地 config.json 的对应字段
            with _lock:
                cfg = dict(_config)
            return self._send(200, json.dumps({"config": cfg}, ensure_ascii=False))
        if u.path == "/api/config/version":
            # 配置版本号（内容哈希），板端只在变化时才拉取
            with _lock:
                raw = json.dumps(_config, sort_keys=True, ensure_ascii=False)
            digest = __import__("hashlib").md5(raw.encode("utf-8")).hexdigest()[:12]
            return self._send(200, json.dumps({"version": digest}, ensure_ascii=False))
        if u.path.startswith("/shot/"):
            name = os.path.basename(u.path[len("/shot/"):])
            # 事件里的 shot_id 不含扩展名（存盘时才加 .jpg），
            # 这里补上，免得调用方漏写扩展名就 404。
            if name and not name.endswith(".jpg"):
                if os.path.isfile(os.path.join(SHOTS, name + ".jpg")):
                    name = name + ".jpg"
            path = os.path.join(SHOTS, name)
            if not name.endswith(".jpg") or not os.path.isfile(path):
                return self._send(404, b'{"error":"not found"}')
            with open(path, "rb") as fh:
                return self._send(200, fh.read(), "image/jpeg")
        return self._send(404, b'{"error":"not found"}')

    def do_POST(self):
        u = urlparse(self.path)
        if not _check_auth(self):
            return self._send(401, b'{"error":"unauthorized"}',
                              "application/json")
        if u.path not in ("/api/event", "/api/config", "/api/command",
                          "/api/insight"):
            return self._send(404, b'{"error":"not found"}')
        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_SHOT_BYTES + 65536:
            return self._send(400, b'{"error":"bad length"}')
        raw = self.rfile.read(n)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            return self._send(400, b'{"error":"bad json"}')
        if not isinstance(body, dict):
            return self._send(400, b'{"error":"bad json"}')

        # 后台配置保存：知识库 / 分区 / 告警参数
        if u.path == "/api/config":
            patch = _validate_config(body)
            with _lock:
                _config.update(patch)
            ok = _save_config()
            with _lock:
                raw_cfg = json.dumps(_config, sort_keys=True, ensure_ascii=False)
            digest = __import__("hashlib").md5(raw_cfg.encode("utf-8")).hexdigest()[:12]
            return self._send(200 if ok else 500,
                              json.dumps({"ok": ok, "saved": list(patch.keys()),
                                          "version": digest}, ensure_ascii=False))

        # 远程指令下发：重启应用 / 重启系统 / 播报 / 刷新配置 / 主动抓拍
        if u.path == "/api/command":
            dev = body.get("device")
            action = body.get("action")
            if not dev or action not in ("restart_app", "reboot", "speak",
                                         "refresh_config", "snapshot",
                                         "crop_check"):
                return self._send(400, json.dumps(
                    {"ok": False, "error": "device 与 action(action=restart_app|reboot|speak|refresh_config|snapshot) 必填"},
                    ensure_ascii=False))
            params = {k: v for k, v in body.items() if k not in ("device", "action")}
            queue_command(dev, action, **params)
            _append_event({"type": "command", "ts": time.time(), "zone": {},
                           "desc": "下发指令 %s 给 %s" % (action, dev), "device": dev})
            return self._send(200, json.dumps({"ok": True, "device": dev,
                                               "action": action}, ensure_ascii=False))

        # 报表解读：后台拼 24h 数字 -> 下发给设备 -> 设备用云端模型读成一句话
        if u.path == "/api/insight":
            try:
                rep = analytics.build_report(list(_events))
            except Exception as exc:
                return self._send(500, json.dumps(
                    {"ok": False, "error": str(exc)}, ensure_ascii=False))
            dev = body.get("device") or ""
            if not dev:
                # 没指定就用最近在线的设备
                now = time.time()
                with _lock:
                    online = [k for k, d in _devices.items()
                              if now - d.get("last_seen", 0) <= OFFLINE_TIMEOUT_S]
                dev = online[0] if online else ""
            if not dev:
                return self._send(400, json.dumps(
                    {"ok": False, "error": "没有在线设备"}, ensure_ascii=False))
            prompt = _build_insight_prompt(rep)
            queue_command(dev, "report_insight", prompt=prompt)
            with _lock:
                _insight["pending"] = True
            _append_event({"type": "command", "ts": time.time(), "zone": {},
                           "desc": "下发报表解读给 %s" % dev, "device": dev})
            return self._send(200, json.dumps(
                {"ok": True, "device": dev, "action": "report_insight"},
                ensure_ascii=False))

        # 事件上报
        ev = body
        ev.setdefault("ts", time.time())
        ev.setdefault("type", "system")
        ev.setdefault("zone", {})
        # 「报表解读」结果：设备代问云端模型后回报，认领到 _insight。
        if ev.get("type") == "insight":
            txt = str(ev.get("insight") or ev.get("desc") or "").strip()
            if txt:
                with _lock:
                    _insight.update({"text": txt[:400], "ts": time.time(),
                                     "pending": False})
            _append_event({"type": "system", "ts": time.time(),
                           "zone": ev.get("zone") or {},
                           "desc": "报表解读已生成", "device": ev.get("device")})
            return self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
        _save_replay(ev)
        _save_shot(ev)
        _touch_device(ev)
        _append_event(ev)
        # 越界告警等关键事件推送到 webhook（可选）
        if ev.get("type") in ("intrusion", "crop", "offline", "online"):
            zone = ev.get("zone") or {}
            _push_webhook(
                {"intrusion": "越界告警", "crop": "作物异常",
                 "offline": "设备离线", "online": "设备上线"}.get(ev["type"], ev["type"]),
                "%s · %s" % (zone.get("name") or zone.get("zone_id") or "-",
                             ev.get("desc", "")),
                "err" if ev.get("type") in ("intrusion", "offline") else "warn")
        return self._send(200, json.dumps({"ok": True, "shot_id": ev.get("shot_id")},
                                         ensure_ascii=False))


def _offline_loop():
    """后台巡检设备离线状态。"""
    while True:
        try:
            _check_offline()
        except Exception:
            pass
        time.sleep(10)


def main():
    _ensure_dirs()
    _load_existing()
    _load_config()
    threading.Thread(target=_offline_loop, daemon=True).start()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8088"))
    srv = ThreadingHTTPServer((host, port), Handler)
    print("果园 Demo 后台已启动: http://%s:%d/" % (host, port))
    print("事件接口: POST http://%s:%d/api/event" % (host, port))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
