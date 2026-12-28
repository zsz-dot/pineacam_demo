#!/usr/bin/env python3
"""实时看板上报的测试脚本（配合人工测试用）。

用法：
  python3 tools/watch_events.py [秒数] [过滤类型]

每 2 秒拉一次 /api/events，只打印新出现的事件。
"""
import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8088"
seen = set()


def fetch(path):
    with urllib.request.urlopen(BASE + path, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    secs = int(sys.argv[1]) if len(sys.argv) > 1 else 120
    only = sys.argv[2] if len(sys.argv) > 2 else None
    print("监控 %d 秒，%s" % (secs, ("只看 %s" % only) if only else "所有类型"))
    end = time.time() + secs
    while time.time() < end:
        try:
            for ev in fetch("/api/events?limit=30").get("events", []):
                key = (ev.get("ts"), ev.get("type"), ev.get("desc"))
                if key in seen:
                    continue
                seen.add(key)
                if only and ev.get("type") != only:
                    continue
                ts = time.strftime("%H:%M:%S", time.localtime(ev.get("ts", 0)))
                extra = ""
                if ev.get("replay_saved"):
                    extra = " [回放 %d 帧]" % len(ev["replay_saved"])
                if ev.get("shot_id"):
                    extra += " [有抓拍]"
                print("%s %-14s %s%s" % (ts, ev.get("type"),
                                          (ev.get("desc") or "")[:60], extra))
        except Exception as exc:
            print("拉取失败:", exc)
        time.sleep(2)


if __name__ == "__main__":
    main()
