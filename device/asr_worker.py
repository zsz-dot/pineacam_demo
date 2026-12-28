#!/usr/bin/env python3
"""ASR 子进程：负责录音 + SenseVoice 识别，通过 stdin/stdout 与主进程通信。

为什么要独立进程
----------------
实测 `audio.Recorder.record()` 会**一直持有 Python GIL**：
录音 1.5 秒期间，同一进程里另一个线程只跑了 1 次 tick（正常 945 次/秒）。
所以如果 ASR 和 YOLO/显示在同一个进程，主循环会被整段卡住，
FPS 从 25 掉到 3~9，界面明显卡顿。

放到子进程后，主进程不再被 `record()` 阻塞，画面保持流畅。

协议（每行一个 JSON）
--------------------
主进程 -> 子进程：
    {"cmd": "listen", "max_ms": 1500, "min_rms": 260}
    {"cmd": "quit"}
子进程 -> 主进程：
    {"event": "ready"}
    {"event": "text", "text": "...", "rms": 72, "ok": true}
    {"event": "error", "error": "..."}

安全兜底：父进程退出后 stdin 会 EOF，子进程读到 EOF 立即退出，
不会像 SenseVoice 的 server.py 那样变成占资源的孤儿。
"""
import json
import math
import os
import signal
import sys
import time

MODEL = os.environ.get("ASR_MODEL", "/root/models/sensevoice-maixcam2/model.mud")


def _rms(data):
    """16-bit PCM 的均方根。"""
    try:
        import array
        raw = data.tobytes() if hasattr(data, "tobytes") else data
        a = array.array("h")
        a.frombytes(raw[: len(raw) // 2 * 2])
        if not a:
            return 0.0
        return math.sqrt(sum(x * x for x in a) / len(a))
    except Exception:
        return 0.0


def _send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _kill_own_children():
    """退出前清掉自己拉起的进程（主要是 SenseVoice 的 server.py）。

    之前踩过坑：Demo 被杀后 server.py 变成孤儿，占住 audiod/VO 内存池，
    导致下次启动报 AX_POOL_CreatePool failed。这里主动收尾。
    """
    try:
        me = os.getpid()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % pid) as fh:
                    parts = fh.read().split()
                # stat: pid (comm) state ppid ...
                ppid = int(parts[3])
            except Exception:
                continue
            if ppid == me:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except Exception:
                    pass
    except Exception:
        pass


def main():
    try:
        from maix import audio, sensevoice
    except Exception as exc:
        _send({"event": "error", "error": "import failed: %s" % exc})
        return 1

    asr = None
    recorder = None
    try:
        asr = sensevoice.Sensevoice(MODEL, stream=False)
        asr.start()
        recorder = audio.Recorder(sample_rate=16000, channel=1)
        recorder.volume(60)
    except Exception as exc:
        _send({"event": "error", "error": "init failed: %s" % exc})
        _kill_own_children()
        return 1

    _send({"event": "ready"})

    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except Exception:
                continue
            if cmd.get("cmd") == "quit":
                break
            if cmd.get("cmd") != "listen":
                continue
            max_ms = int(cmd.get("max_ms", 1500))
            min_rms = float(cmd.get("min_rms", 0))
            try:
                # 等 ASR 就绪（最多 10 秒，避免主进程干等）
                t0 = time.time()
                while not asr.is_ready(block=False) and time.time() - t0 < 10:
                    time.sleep(0.2)
                if not asr.is_ready(block=False):
                    _send({"event": "text", "text": "", "rms": 0.0,
                           "ok": False, "error": "not_ready"})
                    continue
                pcm = recorder.record(max_ms)
                if not pcm:
                    _send({"event": "text", "text": "", "rms": 0.0, "ok": True})
                    continue
                rms = _rms(pcm)
                if min_rms > 0 and rms < min_rms:
                    # 静音：不送模型（送进去只会得到 "." 之类的噪声结果）
                    _send({"event": "text", "text": "", "rms": rms, "ok": True})
                    continue
                res = asr.refer(audio_data=pcm)
                if isinstance(res, str):
                    text = res
                elif isinstance(res, (list, tuple)):
                    text = " ".join(str(x) for x in res)
                elif isinstance(res, dict):
                    text = str(res.get("text", ""))
                else:
                    text = ""
                _send({"event": "text", "text": text.strip(), "rms": rms,
                       "ok": True})
            except Exception as exc:
                _send({"event": "text", "text": "", "rms": 0.0, "ok": False,
                       "error": "%s: %s" % (type(exc).__name__, exc)})
    finally:
        try:
            asr.stop()
        except Exception:
            pass
        _kill_own_children()
    return 0


if __name__ == "__main__":
    sys.exit(main())
