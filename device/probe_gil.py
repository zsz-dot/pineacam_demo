#!/usr/bin/env python3
"""验证 audio.Recorder.record() 是否阻塞 GIL。

在设备上（Demo 停止时）运行：python3 probe_gil.py
思路：一个线程调用 record(1500)，另一个线程每毫秒计数；
      如果计数在录音期间几乎停滞，说明 record() 持有 GIL。
"""
import threading
import time

from maix import audio

r = audio.Recorder(sample_rate=16000, channel=1)
r.volume(60)

counter = [0]
stop = threading.Event()


def ticker():
    while not stop.is_set():
        counter[0] += 1
        # 用 Python 层面的忙等模拟其他线程要抢解释器
        time.sleep(0.001)


def main():
    # 基线：不录音时的每秒 tick 数
    t = threading.Thread(target=ticker)
    t.start()
    time.sleep(1.0)
    base = counter[0]
    print("BASELINE_TICKS", base, flush=True)

    # 录音期间
    counter[0] = 0
    t0 = time.time()
    pcm = r.record(1500)
    dt = time.time() - t0
    during = counter[0]
    print("DURING_RECORD ticks=%d over %.2fs (len=%s)" % (during, dt, len(pcm)),
          flush=True)

    # 再测一次用更小的 chunk 循环录
    counter[0] = 0
    t0 = time.time()
    for _ in range(5):
        r.record(300)
    dt = time.time() - t0
    print("CHUNKED ticks=%d over %.2fs" % (counter[0], dt), flush=True)

    stop.set()
    t.join(timeout=2)


if __name__ == "__main__":
    main()
