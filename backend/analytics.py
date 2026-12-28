#!/usr/bin/env python3
"""客流数据分析（P3）：从事件流里算客流趋势、峰值时段与采摘建议。

只用标准库，可以单独跑测试：
    python3 analytics.py backend/data/events.jsonl
"""
import json
import sys
from collections import defaultdict

DAY = 24 * 60 * 60


def load_events(path):
    """读取 events.jsonl，返回事件列表（跳过坏行）。"""
    out = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def hourly_series(events, zone_id=None):
    """按小时聚合人数采样，返回 {zone_id: {hour: avg_count}}。

    只用 person_count 事件（设备每 20 秒上报一次心跳），
    按「当天第几小时」分桶，取桶内平均人数。
    """
    buckets = defaultdict(list)
    for ev in events:
        if ev.get("type") != "person_count":
            continue
        zone = (ev.get("zone") or {})
        zid = zone.get("zone_id") or "unknown"
        if zone_id and zid != zone_id:
            continue
        count = ev.get("person_count")
        if count is None:
            continue
        ts = ev.get("ts")
        if ts is None:
            continue
        hour = int(ts // 3600) % 24
        buckets[(zid, hour)].append(count)
    series = defaultdict(dict)
    for (zid, hour), vals in buckets.items():
        series[zid][hour] = round(sum(vals) / len(vals), 2)
    return series


def peak_hours(series_by_hour, top=3):
    """找出最忙和最闲的时段。

    返回 (busy_hours, quiet_hours)，元素是 (hour, avg_count) 二元组。
    """
    if not series_by_hour:
        return [], []
    items = sorted(series_by_hour.items())
    busy = sorted(items, key=lambda kv: -kv[1])[:top]
    quiet = sorted(items, key=lambda kv: kv[1])[:top]
    return list(busy), list(quiet)


def hour_label(h):
    return "%02d:00-%02d:00" % (h, (h + 1) % 24)


def daily_report(events):
    """生成日报表：人次、峰值、告警数、设备数、热点片区。"""
    now = max((ev.get("ts") or 0) for ev in events) if events else 0
    start = now - DAY
    recent = [ev for ev in events if (ev.get("ts") or 0) >= start]

    # 人次统计
    # ---------
    # 新固件：事件带 new_entries（每个 20 秒窗口内「人数变多」的累计），
    #         同一个人站着不动不会被重复计数。优先用它。
    # 旧事件：没有 new_entries，只能用相邻采样的人数为正的部分估算
    #         （cnt 比上一采样多出来的人 = 新进来）。
    #         旧的 person_delta 等于当前人数，每 20 秒加一次，会把
    #         站着不动的人反复计数——不能再拿来当人次。
    visits = 0
    zone_visits = defaultdict(int)
    prev = {}          # zone_id -> 上一次采样的人数
    for ev in sorted(recent, key=lambda e: e.get("ts") or 0):
        if ev.get("type") != "person_count":
            continue
        zid = (ev.get("zone") or {}).get("zone_id") or "unknown"
        cnt = ev.get("person_count") or 0
        entries = ev.get("new_entries")
        if entries is None:
            last = prev.get(zid, 0)
            entries = cnt - last if cnt > last else 0
        prev[zid] = cnt
        if entries and entries > 0:
            visits += entries
            zone_visits[zid] += entries

    alarms = defaultdict(int)
    for ev in recent:
        t = ev.get("type")
        if t in ("intrusion", "crop", "offline", "health"):
            alarms[t] += 1

    devices = set()
    for ev in recent:
        if ev.get("device"):
            devices.add(ev["device"])

    # 每小时到访人次（给前端 24h 曲线用）
    visits_by_hour = defaultdict(int)
    prev_c = {}
    for ev in sorted(recent, key=lambda e: e.get("ts") or 0):
        if ev.get("type") != "person_count":
            continue
        zid = (ev.get("zone") or {}).get("zone_id") or "unknown"
        cnt = ev.get("person_count") or 0
        ne = ev.get("new_entries")
        if ne is None:
            last = prev_c.get(zid, 0)
            ne = cnt - last if cnt > last else 0
        prev_c[zid] = cnt
        if ne and ne > 0:
            h = int((ev.get("ts") or 0) // 3600) % 24
            visits_by_hour[h] += ne

    series = hourly_series(recent)
    all_hours = defaultdict(list)
    for zid, per_hour in series.items():
        for h, v in per_hour.items():
            all_hours[h].append(v)
    avg_by_hour = {h: round(sum(v) / len(v), 2) for h, v in all_hours.items()}

    return {
        "window_hours": 24,
        "visits": visits,
        "zone_visits": dict(zone_visits),
        "alarms": dict(alarms),
        "devices": len(devices),
        "avg_by_hour": avg_by_hour,
        "visits_by_hour": {str(h): visits_by_hour.get(h, 0) for h in range(24)},
        "avg_peak": [{"hour": h, "label": hour_label(h), "avg": v}
                     for h, v in peak_hours(avg_by_hour)[0]],
        "avg_quiet": [{"hour": h, "label": hour_label(h), "avg": v}
                      for h, v in peak_hours(avg_by_hour, top=2)[1]],
        "sample_size": len(recent),
    }


def recommendation(avg_by_hour, current_hour=None):
    """基于历史平均客流给出采摘建议。

    规则：优先推荐当前时段之后 3 小时内平均人数最少的时段；
    如果所有时段人数都是 0，说明没有客流数据，此时不做具体时段推荐。
    """
    if not avg_by_hour:
        return {"suggestion": "暂无足够数据", "hour": None}
    if current_hour is None:
        current_hour = int(time_now() // 3600) % 24
    candidates = dict(avg_by_hour)
    # 只看未来 3 小时的数据（跨天也能正确回绕）
    fut = {h: v for h, v in candidates.items()
           if 0 <= (h - current_hour) % 24 <= 3}
    if fut:
        candidates = fut
    best = min(candidates.items(), key=lambda kv: kv[1])
    worst = max(candidates.items(), key=lambda kv: kv[1])
    # 「最拥挤」必须真的有人；全程没人时不能写成「最拥挤 0.0 人」
    peak_busy = max(avg_by_hour.items(), key=lambda kv: kv[1])
    if worst[1] <= 0 or peak_busy[1] <= 0:
        # 全时段都没人：没有客流差异可推荐
        return {
            "hour": current_hour,
            "hour_label": hour_label(current_hour),
            "recommend_hour": best[0],
            "recommend_label": hour_label(best[0]),
            "recommend_avg": best[1],
            "busiest_hour": worst[0],
            "busiest_label": hour_label(worst[0]),
            "busiest_avg": worst[1],
            "suggestion": "近 24 小时暂无客流记录（%s 附近最空闲），"
                          "建议按现场情况安排采摘。" % hour_label(best[0]),
        }
    # 「最拥挤」用全天峰值，而不是未来 3 小时窗口里的最大值
    # （窗口内可能全是 0，那样会写出「最拥挤 0.0 人」）
    return {
        "hour": current_hour,
        "hour_label": hour_label(current_hour),
        "recommend_hour": best[0],
        "recommend_label": hour_label(best[0]),
        "recommend_avg": best[1],
        "busiest_hour": peak_busy[0],
        "busiest_label": hour_label(peak_busy[0]),
        "busiest_avg": peak_busy[1],
        "suggestion": "推荐在 %s 前往采摘（历史平均 %.1f 人），%s 最拥挤（平均 %.1f 人）"
                      % (hour_label(best[0]), best[1],
                         hour_label(peak_busy[0]), peak_busy[1]),
    }


def time_now():
    import time
    return time.time()


def build_report(events):
    """汇总成一份可直接给前端用的报表。"""
    rep = daily_report(events)
    per_zone = hourly_series(events)
    zone_detail = {}
    for zid, per_hour in per_zone.items():
        busy, quiet = peak_hours(per_hour)
        zone_detail[zid] = {
            "hours": per_hour,
            "busy": [{"hour": h, "label": hour_label(h), "avg": v} for h, v in busy],
            "quiet": [{"hour": h, "label": hour_label(h), "avg": v} for h, v in quiet],
        }
    rep["zones"] = zone_detail
    rep["recommendation"] = recommendation(rep["avg_by_hour"])
    return rep


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "backend/data/events.jsonl"
    events = load_events(path)
    rep = build_report(events)
    print(json.dumps(rep, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
