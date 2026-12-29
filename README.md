# 果园多模态智能感知与游客引导 Demo

松果 CAM（PineaCAM，基于 MaixCAM2 / AX630C）内测 Demo。
本地 NPU 跑 YOLO11 做检测，事件触发后调用云端多模态模型做语义理解，板载麦克风/喇叭/屏幕完成现场交互，事件带点位信息上报到简易后台。

---

## 目录结构

```
pineacam_demo/
├── backend/
│   └── server.py          # 零依赖后台：事件接收 + Web 面板
├── device/
│   ├── orchard_guard.py   # 板端主程序
│   └── config.json        # 板端配置（片区、警戒区、后台地址、知识库）
└── README.md
```

板端部署路径：`/root/orchard/`

---

## 快速开始

### 1. 启动后台

```bash
cd backend
python3 server.py
# http://0.0.0.0:8088/
```

打开浏览器 `http://<本机IP>:8088/` 即可看到实时面板（事件流、片区状态、抓拍图）。

> 可用环境变量：`PORT=8088 HOST=0.0.0.0`

### 2. 配置板端

编辑 `device/config.json`，重点改这三项：

| 字段 | 说明 |
|---|---|
| `backend_url` | 后台地址，如 `http://192.168.31.188:8088`，留空则纯本地不联网 |
| `zone` | 点位信息：`zone_id`、`name`、`lat`、`lng`、`note` |
| `alarm_zone` | 警戒区矩形，`x/y/w/h`，坐标系是摄像头 640×480 |

### 3. 上传并运行

**方式 A：桌面图标启动（推荐，无需 SSH）**

应用包已做成标准 MaixPy 应用 `/maixapp/apps/orchard_guard/`，
在设备屏幕应用列表里找到 **「果园智能感知」（Orchard Guard）** 点一下即可启动。
应用运行期间 launcher 会主动让出屏幕/摄像头；**点屏幕右上角「退出」按钮**可返回桌面。

顶栏按钮（从左到右）：
- **补光灯按钮**（`灯·自动` / `灯·常亮` / `灯·关`）：点一下循环切换。
  亮灯时是黄色实心块，灭灯时是描边块。切换会写回配置。
  **注意：开机固定为「关闭」**（不自动开灯）；本次运行中点的按钮立即生效，
  但重启后会回到关闭状态。
- **在线圆点 + 指标卡**（人数 / FPS）：反映当前状态。
- **退出按钮**（红色）：退出应用返回桌面。
- 点屏幕**其他任意位置** → 触发一次语音提问。

**方式 B：SSH 手动运行**

```bash
ssh root@192.168.31.173           # 密码 sipeed（MaixCAM2 默认）
mkdir -p /root/orchard
# 本机执行
scp device/orchard_guard.py device/config.json root@192.168.31.173:/root/orchard/
```

在板子上运行：

```bash
# 先停掉 launcher，释放显示屏
systemctl stop launcher.service
cd /root/orchard && python3 orchard_guard.py
# 退出后恢复桌面：
systemctl start launcher.service
```

**应用包文件**：`device/app_pkg/`（`app.yaml` + `main.py`，图标在设备上生成）。
`main.py` 通过 `runpy` 加载 `/root/orchard/orchard_guard.py`，业务代码仍独立存放，
改代码只需更新 `/root/orchard/orchard_guard.py`。
新增/修改应用后需在设备上执行 `cd /maixapp/apps && python3 gen_app_info.py` 并重启 launcher。

**方式 C：systemd 常驻（开机自启 + 崩溃自动重启，推荐用于长期运行）**

`device/orchard.service` 已安装并 `enable`：

```bash
systemctl status orchard.service      # 查看状态
systemctl restart orchard.service     # 重启
journalctl -u orchard.service -f      # 实时日志
```

服务会自动 `systemctl stop launcher.service` 释放屏幕，崩溃 5 秒后自动拉起。

> ⚠️ **注意**：systemd 常驻与桌面图标启动**不要同时用**。systemd 常驻时 launcher 已被停掉，
> 桌面上不再有图标可点；要用桌面方式演示时先 `systemctl stop orchard.service`。

**开机自启应用（launcher 方式）**：`echo orchard_guard > /maixapp/auto_start.txt`，
launcher 启动时会自动拉起该应用（日志里能看到 `main.py auto_start`）。

---

## 远程运维指令

后台支持给设备下发指令，板端每 3 秒轮询一次 `GET /api/command?device=<uid>`。

| 动作 | 说明 |
|---|---|
| `restart_app` | 重启 Demo 应用（systemd 常驻时会自动拉起） |
| `reboot` | 重启整机 |
| `speak` | 播报一段文本（`text` 参数） |
| `refresh_config` | 立即重新拉取一次后台配置 |

```bash
# 下发指令
curl -X POST http://127.0.0.1:8088/api/command -H 'Content-Type: application/json' \
  -d '{"device":"0x6a2010244b39f0c4","action":"restart_app"}'
```

看板「设备状态」卡片里每个设备都有对应的按钮。

---

## 数据分析报表（P3）

`GET /api/report` 返回近 24 小时的客流分析，看板「数据分析报表」卡片展示：

- **24 小时客流曲线**（纯 SVG 绘制，不依赖图表库）
- **人次 / 活跃片区 / 越界告警 / 在线设备** 四个统计块
- **繁忙时段 / 空闲时段** Top 列表
- **采摘建议**：基于历史平均客流推荐空闲时段

分析逻辑在 `backend/analytics.py`，只用标准库，可独立运行：

```bash
python3 backend/analytics.py backend/data/events.jsonl
```

---

## API Token 鉴权

后台默认免鉴权（内网演示方便）。公网部署请设置环境变量 `API_TOKEN`：

```bash
API_TOKEN=your-secret python3 server.py
```

设置后 `/api/*` 需要携带 Token，三种方式任选：

```bash
curl -H 'X-Api-Token: your-secret' http://host:8088/api/report
curl -H 'Authorization: Bearer your-secret' http://host:8088/api/report
curl 'http://host:8088/api/report?token=your-secret'
```

`/api/health` 与看板首页保持公开（方便监控探活）。
看板顶部有 Token 输入框，填入后存 localStorage，看板请求会自动带上。

---

## 看板（后台页面）

浏览器打开 `http://127.0.0.1:8088/`（局域网用 `http://<本机IP>:8088/`）。

**页面已独立成 `backend/dashboard.html`**（不再写在 `server.py` 的三引号里）。
改完直接用 `node --check` 校验其中的 `<script>`，不用再担心 Python 引号转义把 JS 弄坏。

设计方向叫「果园值守手账」：浅纸底 + 墨绿，衬线体数字，发丝线分区（不套卡片）。
顶部「今日到访」是唯一视觉重心，右侧一串小指标做账本式对照。

| 区块 | 数据来源 |
|---|---|
| 今日到访 / 曲线 | `/api/report` 的 `visits` 与 `visits_by_hour` |
| 当场人数 | 最近一条 `person_count` 事件 |
| 设备 | `/api/devices`（温度/内存/负载/运行时长，超阈值变色） |
| 片区 / 客流 / 分流 | `/api/stats` `/api/heat` `/api/route` |
| 事件流 | `/api/events?limit=300`，默认滤掉 `person_count` 心跳 |

页面数据全部来自这些接口：

| 卡片 | 接口 | 备注 |
|---|---|---|
| 顶部 KPI | `/api/stats` + `/api/report` | 「人次」用 report 的 visits（不是心跳条数） |
| 片区状态 | `/api/stats` | zones 已摊平成 `zone_id/name/count` |
| 客流热力 | `/api/heat` | 最近 30 分钟趋势 |
| 分流推荐 | `/api/route` | 需 ≥2 个点位且有人数 ≥5 |
| 设备状态 | `/api/devices` | 含温度/内存/负载/运行时长 + 远程指令按钮 |
| 数据分析报表 | `/api/report` | 24h 曲线 / 繁忙空闲时段 / 采摘建议 |
| 实时事件流 | `/api/events` | 默认隐藏 `person_count` 心跳，勾「显示心跳」才显示 |

> ⚠️ 踩坑：页面 JS 里内联 `onclick="cmd(\''+x+'\''...)"` 的引号转义在 Python 三引号里
> 容易被吃掉，产生语法错误会让**整段脚本不执行**（页面永远显示「等待板端上报…」）。
> 现在改用 `data-dev` / `data-cmd` 属性 + 事件委托。改完页面务必用
> `node --check` 校验一次 JS 语法。

### 在抓拍图上画框（警戒区 / 统计区域）

**两种进入方式：**

1. **主动抓拍（推荐）**：设备卡片上点 **「抓拍」** → 设备立刻抓一张当前画面并上报
   → 看板自动打开大图并**直接进入绘制模式**，拖拽画框即可。
   不用等有人经过、不用在历史事件里翻图。
2. 历史事件：事件流里点任意一张已有抓拍图的缩略图。

大图打开后左下角有这些按钮：

| 按钮 | 作用 |
|---|---|
| **⚠ 警戒区（只有1个）** | 红色虚线框。人在框内就报警，**整个系统只有这一个**，画新的会替换旧的 |
| **统计区域（多个）** | 彩色实线框。只统计框内人数并显示在屏幕上，**不报警** |
| **清空** | 清空所有统计区域 |
| **保存并下发** | 把改动写入后台配置并下发给设备，板端 15 秒内拉取生效 |

> ⚠️ 这两个千万别搞混：
> **警戒区**负责报警（旧的大警戒区不删掉的话，人在别处也会报警），
> **统计区域**只负责显示人数。
> 画错了可以在左侧列表点 **「设为警戒区」**，把统计区域直接转成警戒区。

> 设备卡片上的「抓拍」= 下发 `snapshot` 指令（走 `/api/command`，设备每 3 秒轮询）。
> 设备用主循环当前帧编码 JPEG 上报，编码+上报在后台线程，**不影响实时帧率**。
> 上报的事件类型是 `snapshot`（事件流里显示「手动抓拍」），带 `shot_id` 可当普通抓拍图用。

操作步骤：

1. 设备卡片点 **「抓拍」**（或直接点历史事件的缩略图）
2. 若用抓拍：等 1~3 秒，大图会自动打开并已在「绘制区域」模式
3. 在图上按住鼠标拖出矩形松手
   - 「绘制区域」会弹输入框，填名字回车（不填默认「区域N」）
   - 「绘制警戒区」松手即生效，无需命名
4. **点左下角绿色的「保存并下发」** ← 这一步才真正下发，画完不保存等于没画

> 「保存并下发」按钮在弹层的**左下角**，绿色高亮。
> 画完框后按钮会闪一下、状态条会提示「有未保存的改动」，就是提醒你别忘了点它。
> 按 `Esc` 或点右上角「关闭」会关掉弹层，**未保存的改动会丢失**。

### 下发是怎么工作的

保存后链路是这样的：

```
看板 POST /api/config  {regions:[...], alarm_zone:{...}}
   ↓ 写入 backend/data/config.json，版本号 = 内容哈希
设备每 15 秒 GET /api/config 拉一次（内容变了才更新内存）
   ↓
设备画面上画出区域框与警戒区，并按区域统计人数
```

所以：

| 现象 | 说明 |
|---|---|
| 画完没生效 | 没点「保存并下发」——只在浏览器里，没下发 |
| 点了保存，设备还没变 | 正常，设备 15 秒内拉取，等一下即可 |
| 看板提示「有未保存的改动」 | 画了但没保存，黄色提示条提醒你 |
| 看板提示「已下发：N 个区域 + 警戒区，设备 15 秒内生效」 | 已经写进后台配置，设备会自动取 |
| 改了之后设备上的框没消失 | 区域要在左侧列表点 `×` 删除，再保存 |

> ⚠️ 设备本地的 `config.json` **不会**被后台覆盖：后台只下发白名单字段
> （`regions`、`alarm_zone`、`zone`、`kb`、`light_mode` 等），
> 设备端是「后台优先 + 本地兜底」的合并策略。
> 设备内存里的配置才是真正生效的那份。

坐标换算：抓拍图是摄像头原始像素 640×480，页面上显示的尺寸可能不同，
画框时会自动按比例换算回原始像素。所以**只要在图上画，不用算像素坐标**。

> 原有的「配置」面板里仍有 `x/y/w/h` 四个数字输入框（可以手填精确值），
> 画框操作会和它们写同一份 `alarm_zone` 配置。

---

## 设备健康监控

板端每次上报都带 `health` 字段：温度 / 可用内存 / 内存占用率 / 负载 / 运行时长。

| 阈值 | 值 | 行为 |
|---|---|---|
| 芯片温度 | ≥ 70℃ | webhook 告警 + `health` 事件 |
| 可用内存 | < 40MB | webhook 告警 + `health` 事件 |
| 1 分钟负载 | ≥ 8.0 | webhook 告警 + `health` 事件 |

告警做了去重，同一指标持续异常不会反复刷屏。看板设备卡片会显示实时温度/内存/负载/运行时长。

---

## 录像回放（事件前后画面）

板端维护一个**帧环形缓冲**：每秒存 1 帧 JPEG（保留最近 30 秒，实测每帧 5-25KB，
总共不到 1MB）。越界告警上报时，把**事发前 10 秒**的关键帧一起带上。

| 配置 | 默认 | 说明 |
|---|---|---|
| `replay_enabled` | true | 是否附带回放帧 |
| `replay_frames` | 30 | 环形缓冲保留帧数（每秒 1 帧 = 30 秒） |
| `replay_interval_s` | 1.0 | 缓冲采样间隔 |

后台把回放帧存到 `backend/data/shots/`，事件里带 `replay_saved` 字段：

```json
"replay_saved": [
  {"file": "1798384254994_..._r00_m10.jpg", "offset_s": -10},
  {"file": "1798384254998_..._r01_m7.jpg",  "offset_s": -7},
  {"file": "1798384254998_..._r02_m4.jpg",  "offset_s": -4}
]
```

看板上事件流会显示一排缩略图，**点任意一帧即可播放**（每 700ms 切一帧，带蓝色边框指示当前帧）。

> ⚠️ 踩坑记录：时间窗口的符号很容易写反。帧的时间戳在**过去**，
> 所以 `rel = ts - now` 是负数，判断条件必须是 `-before <= rel <= after`。
> 写反了会永远返回 0 帧——`device/test_frame_buffer.py` 就是为此写的单元测试。

---

## 配置项说明

```jsonc
{
  "zone": {                         // 点位信息，随每条事件上报
    "zone_id": "A1",
    "name": "草莓A区",
    "lat": 30.2741,
    "lng": 120.1551,
    "note": "草莓采摘区，含草莓 A/B 两垄"
  },
  "backend_url": "http://192.168.31.188:8088",
  "yolo_model": "/root/models/yolo11n.mud",
  "tts_model": "/root/models/melotts/melotts-zh.mud",

  "person_conf": 0.45,              // YOLO 置信度阈值
  "iou_th": 0.45,
  "alarm_zone": { "x": 60, "y": 150, "w": 520, "h": 330 },
  "alarm_enabled": true,
  "alarm_cooldown_s": 12.0,         // 同一告警的冷却时间，防刷屏

  "count_report_interval_s": 20.0,  // 客流上报间隔
  "qa_always_listen": true,         // 持续监听语音提问

  "test_image": "",                 // 非空时循环播放该图片（演示用）

  "kb": {                           // 本地知识库：命中即答，不花钱不联网
    "草莓还有吗": "草莓A区草莓充足，建议前往A区东侧垄采摘。",
    "卫生间": "园区卫生间在入口广场北侧，直走约80米，蓝色指示牌。"
  },
  "offline_answers": [              // 云端不可用时的兜底话术
    "您好，当前网络不稳定，请稍后再试。"
  ]
}
```

### 演示用静态图模式

现场没有真人入镜时，用 `test_image` 可以稳定复现完整链路：

```jsonc
"test_image": "/root/demo/person.jpg"
```

程序会循环检测这张图、触发告警、播报、抓拍上报。屏幕上会标注「演示图片」。
正式演示时改回 `""` 即恢复真实摄像头。

---

## 技术链路

```
摄像头 640x480
   ↓
AX630C NPU 跑 YOLO11（约 20 FPS，本地，不联网）
   ↓ 命中规则才触发（不是每帧上传）
   ├─ 本地动作：MeloTTS 离线合成 → 扬声器播报；屏幕文字提示
   ├─ 联网分支：MiniCPM-V-4.7-1B（图像理解）/ MiniCPM5-2B（文本问答）
   └─ 上报：抓拍 JPEG + 事件类型 + 点位信息 → POST /api/event
              ↓
        后台 Web 面板
```

### 事件类型

| type | 触发条件 | 说明 |
|---|---|---|
| `intrusion` | 人进入 `alarm_zone` | 抓拍 + 语音告警 + 屏幕提示 |
| `person_count` | 每 20s 上报一次 | 人数 ≥5 时播报分流引导 |
| `qa` | 游客语音提问 | 记录问题与答案 |

---

## 真机实测结论（重要）

这些是在本机验证过的坑，改代码前请先看：

| 事项 | 结论 |
|---|---|
| **NPU 可用性** | 正常。`ax_run_model` 实测 14.5ms/帧（约 68 FPS） |
| **整机管线** | 采集 + 推理 + 显示约 **20 FPS**（`dual_buff=False`），`True` 时约 24 FPS 但不稳 |
| **`dual_buff`** | **必须用 `False`**。`True` 时同一张人像图会在「7 次检出」和「0 次检出」之间随机跳变 |
| **camera 尺寸** | 必须用 `det.input_width/height/format()` 创建，否则推理时进程**静默崩溃**（无 traceback） |
| **`ai_isp`** | 必须先 `app.set_sys_config_kv("npu","ai_isp","0")`，官方 yoloworld 应用同样如此 |
| **静态图检测** | 必须显式传 `fit=image.Fit.FIT_COVER`，默认 fit 会漏检 |
| **`to_bytes()`** | 返回的是原始像素（640×480×3 = 921600），**不是 JPEG**。抓拍要 `img.save()` 落盘再读文件 |
| **推理模型** | `MiniCPM5-2B` 是推理模型，`max_tokens=200` 会被 reasoning 吃光返回空串，**必须 ≥800** |
| **TTS** | 用 `nn.MeloTTS`（不是 `maix.tts`，没有这个模块）。加载约 11s，合成一段话约 0.7s |
| **NPU 并发** | YOLO + MeloTTS 可同时驻留，播音期间仍约 26 FPS。但 TTS 需加锁串行 |
| **中文字体** | 必须 `image.load_font(...)` + `image.set_default_font(...)`，否则中文显示为方块 |
| **显示屏占用** | 运行前 `systemctl stop launcher.service`，否则 `VO init failed` |
| **计数抖动** | 单帧检测人数会抖，用最近 5 帧中位数平滑 |
| **VO 内存池** | 多次异常退出后可能耗尽（`AX_POOL_CreatePool failed`），重启即可恢复 |
| **SenseVoice 孤儿进程** ⚠️ | Demo 被杀时它拉起的常驻 `server.py` **不会退出**，会占住 audiod/VO 内存池，导致下次启动报 `AX_POOL_CreatePool audio_failed`。`orchard.service` 的 `ExecStartPre` 已内置清理（用 `pgrep`+`kill` 精确匹配，**不要用 `pkill -f`，会误杀 systemd 控制进程**）。连续重启 3 次验证通过。 |
| **同步网络 I/O 会拖垮 FPS** | 主循环里**绝对不能同步发 HTTP**！实测同步请求后台（timeout 4~6s）会把 FPS 从 ~30 拖到 3。配置拉取与事件上报都必须放到后台线程。修好后整机稳定 **~30 FPS**。 |
| **重启后设备/事件要能立刻显示** | `_load_existing()` 读回 events.jsonl 后必须 `_events.reverse()`（内存里 `[0]` 才是最新），并从事件里恢复 `_devices`；但**要跳过 offline/online 事件和过旧设备**，否则幽灵设备（换机前的 `pineacam`）会被误判在线并误发离线告警。 |
| **看板页独立成文件** | `backend/dashboard.html`，由 `server.py` 启动时读入。改版式只改它。 |
| **页面 JS 语法错误会全站空白** ⚠️ | 任何一处拼接语法错，整段 `<script>` 不执行，页面所有卡片都停留在「等待板端上报…」。改完用 `curl http://127.0.0.1:8088/` 取回页面，抽出 `<script>` 用 `node --check` 校验。 |
| **`record()` 会持有 GIL** ⚠️ | Python 录音期间 **一直持有 GIL**：实测录 1.5s，同进程另一线程只跑了 1 次 tick（正常 945 次/秒）。所以 ASR 语音必须放**独立子进程**（`asr_worker.py`），否则主循环的 YOLO + 显示被整段卡住，FPS 从 25 掉到 3~9。改成子进程后 FPS 回到 22~41。 |
| **暗光会掉帧** ⚠️ | 夜里光线不足时，摄像头 AE 把曝光拉到 **70ms**，单帧读帧要 100ms，**帧率掉到 10 FPS**。开补光灯（`maix.light.Light()`）后曝光降到 30ms，帧率回到 **34 FPS**。**开机默认关闭**；需要时在屏幕上点补光灯按钮切到 `auto`（按曝光回差判断自动开关）或 `on`（常亮）。 |
| **写配置必须单键** ⚠️ | 不要用内存里的 cfg 整体覆盖写回 `config.json`——曾有一次测试里空 cfg 把生产配置冲成默认值（qa_mode/backend_url 全丢）。已改 `save_config_value(key, value)`：读磁盘 → 改一个键 → 原子替换。 |
| **中文字宽约 8px** | 画 UI 时标签和数值不能并排放，中文字符宽度是 ASCII 的两倍，否则会叠字。竖排卡片最稳。 |
| **摄像头不能并发读** ⚠️ | 摄像头同一时刻只能被一个线程读。**工作线程里调 `cam.read()` 会让整机卡死**（2026-12-28 00:10 实测：告警线程抓拍与主循环撞车 → Wi-Fi ping 不通、SSH 超时、只能断电重启）。工作线程必须用主循环传入的帧副本，`_grab()` 已加 `cam_lock` 兜底。 |

---

## 演示脚本（给客户）

1. **开场**：这是 OpenBMB 松果 CAM 内测板，AX630C 芯片，自带 NPU，本地跑检测。
2. **本地检测**：人走到画面中，屏幕上出现绿色/红色框；进入警戒区变红并提示「越界告警」。
3. **语音告警**：喇叭自动播报「警戒区域内有人进入，请注意安全」（离线合成，断网可用）。
4. **客流引导**：人数超过阈值时播报「当前草莓A区人数较多，建议前往其他采摘区」。
5. **语音问答**：直接问「草莓还有吗」「卫生间在哪」，本地知识库秒答；问园区外的问题走云端模型。
6. **后台展示**：浏览器打开面板，展示刚刚那条告警、抓拍图片、所属片区与坐标。
7. **断网演示**：拔掉网络（或把 `backend_url` 改成不可达地址），YOLO 检测、语音告警、知识库问答全部照常工作；仅云端问答降级为固定话术。

### 现场注意事项

- **户外不要露天淋雨**，没有原生防水，建议遮阳棚下演示。
- **镜头保护盖**记得摘掉（这次调试时画面模糊就是镜头被遮挡）。
- 环境噪音大时语音识别效果差，尽量在相对安静处演示。
- 想快速演示「检测到人 → 告警」而不必真人入镜，用 `test_image` 模式。

---

## 已实现（v0.3）

- **越界告警抗误报**：`alarm_confirm_frames`（默认 3 帧连续确认）+ `alarm_gap_frames`（抗抖动）
  + `alarm_min_area`（最小框面积过滤）+ 与计数共用同一套「有效目标」过滤。
  修复前 9.2 小时产生 81 次误报（告警时平滑人数全为 0），修复后连续运行无告警。
- **语音噪声治理**：`wake_min_rms` / `question_min_rms` 能量门限（实测底噪约 60）+ 识别结果
  有效字符过滤（过滤 `.` / `그.` 等纯杂音）。修复前 9.2 小时 8058 次噪声识别，修复后为 0。
- **作物异常识别**：`crop_check_interval_s` > 0 时定时抓拍，交给 MiniCPM-V 初筛，
  异常才上报 `crop` 事件（模型判断「正常」时不上报）。
- **设备离线检测**：后台每 10 秒巡检，超过 180 秒没有上报即推送离线告警并记 `offline` 事件；
  恢复后记 `online` 事件。
- **告警推送**：设置环境变量 `WEBHOOK_URL` 后，越界/作物异常/离线/上线事件会 POST 到该地址。
- **多节点联动**：`GET /api/route` 给出「拥挤片区 → 空闲片区」的分流推荐；
  `GET /api/devices` 返回各设备在线状态；看板新增分流推荐与设备状态卡片。
  **设备标识改用 `/proc/ax_proc/uid`**（`app.get_app_id()` 在所有设备上都返回
  `pineacam`，无法区分多台设备）。
- **事件补传**：断网时写入 `/root/orchard/outbox.jsonl`，恢复后自动补传。
- **心跳与离线判定修正**：原先只在 `person_count > 0` 时上报，无人时后端会误判设备离线；
  改为**每 20 秒必定上报一次**（0 人也报），后端以此判断设备在线。
- **后台配置可视化**：看板右上角「配置」弹窗可编辑知识库、片区信息、警戒区矩形、告警参数，
  保存到 `backend/data/config.json`；板端每 15 秒拉取一次，变化即**热更新**（无需重启）。
- **后台配置 API**：`GET/POST /api/config`、`GET /api/config/version`。
- **ASR 服务异常退避**：MaixPy 的 SenseVoice 会在后台起常驻服务，模型加载失败时
  `is_ready()` 永远返回 False。已加入退避重试，避免主循环疯狂重试刷屏
  （实测 1 分钟曾刷 300+ 行「ASR 未就绪」）。
- **作物判定收紧**：模型回答「无法判断 / 非作物」时不再误判为异常。
- **作物检查线程安全**：作物检查复用主循环当前帧的副本（仅在需要检查时才复制），
  避免工作线程与主循环抢摄像头。
- **VO 资源池残留（重要踩坑）**：反复杀掉/重启 Demo 会留下 SenseVoice 常驻服务
  （`/root/models/sensevoice-maixcam2/server.py`）等残留进程，占着显示/音频内存池，
  导致下次启动报 `AX_POOL_CreatePool failed` / `VO init failed`。
  处理办法：`pkill -f sensevoice-maixcam2/server.py` 后再启动；如仍不行则重启设备。

## 配置项补充（v0.3）

| 字段 | 默认 | 说明 |
|---|---|---|
| `alarm_confirm_frames` | 3 | 连续 N 帧检出警戒区内有人才告警 |
| `alarm_gap_frames` | 4 | 允许夹杂的漏检帧数，避免一帧漏检就清零 |
| `alarm_min_area` | 1200 | 检测框最小面积（像素），过滤远处小目标误检 |
| `alarm_cooldown_s` | 30 | 告警冷却时间（秒） |
| `count_window_size` | 5 | 计数平滑窗口（帧） |
| `crop_check_interval_s` | 0 | >0 时开启定时作物检查（秒） |
| `crop_prompt` | "" | 作物检查提示词，空则用内置默认 |
| `wake_min_rms` | 260 | 唤醒词录音能量门限 |
| `question_min_rms` | 220 | 提问录音能量门限 |
| `wake_listen_ms` | 1500 | 唤醒词单次录音时长 |
| `wake_interval_s` | 2.5 | 唤醒词轮询间隔（避免 ASR 连轴转拖垮 FPS） |
| `qa_mode` | touch | `touch`=点屏提问（推荐，FPS 稳定 28-30）<br>`wake`=语音唤醒（FPS 会波动到 8-29）<br>`always`=常开监听 |
| `light_mode` | off | 补光灯模式：`auto`=暗光自动开 / `on`=常亮 / `off`=关闭<br>**屏幕上可点顶栏按钮切换**，切换后自动写回配置<br>**开机固定重置为 `off`**（不自动开灯），重启不会保持上次的选择 |
| `light_duty` | 60 | 补光灯亮度百分比 |
| `replay_enabled` | true | 越界告警附带事发前关键帧 |
| `replay_frames` | 30 | 环形缓冲帧数（每秒 1 帧） |
| `replay_interval_s` | 1.0 | 缓冲采样间隔（秒） |

> **性能提示**：`wake` 模式下 ASR 持续录音 + 推理会占用 CPU，实测 FPS 从 30 掉到 8~29 波动。
> 演示建议用 `touch` 模式（默认值），FPS 稳定在 28-30。

## 已知限制（内测阶段）

- **没有本地大模型**：文本问答走云端 API，断网时降级为知识库 + 固定话术。
- **没有接 PMOD 外设**（可选加分项）——`maix.gpio/i2c/spi/uart/pwm` 模块都在。
- **多节点联动仅后台侧**：`/api/route` 与 `/api/devices` 已实现，但只在单台设备上验证过。
- **唤醒词依赖 ASR 文本匹配**：未做声学唤醒模型，噪音大时召回率有限；
  建议现场以触摸触发为主、语音唤醒为辅。
- **远程指令无鉴权**：后台接口未做认证，内网演示够用，**公网部署必须加 Token**。
- **systemd 与桌面图标互斥**：systemd 常驻时 launcher 被停掉，桌面无图标可点。
