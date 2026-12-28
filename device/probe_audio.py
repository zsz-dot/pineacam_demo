#!/usr/bin/env python3
"""探测：分块录音与拼接（用于实现 VAD 持续监听）。

在设备上（Demo 停止时）运行：python3 probe_audio.py
"""
import time

from maix import audio

r = audio.Recorder(sample_rate=16000, channel=1)
r.volume(60)

t0 = time.time()
pcm = r.record(300)
print("CHUNK_TYPE", type(pcm).__name__, "len", len(pcm),
      "elapsed %.2fs" % (time.time() - t0), flush=True)

a = r.record(200)
b = r.record(200)
try:
    c = a + b
    print("CONCAT_OK", len(c), flush=True)
except Exception as exc:
    print("CONCAT_ERR", type(exc).__name__, exc, flush=True)

t0 = time.time()
for _ in range(10):
    r.record(300)
print("RECORD_10x300MS=%.2fs" % (time.time() - t0), flush=True)
