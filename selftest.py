#!/usr/bin/env python3
"""自检脚本：服务启动后运行 python3 selftest.py。

用 X-Forwarded-For 模拟设备（仅从 127.0.0.1 发起时生效），覆盖：
多题库与设备归属 / 档位选择（答 N 题换 M 分钟）/ 逐题即时反馈 /
判卷规则（严格全对 + 正确率达标两种模式，3.11.0）/ 答错当场加题 /
时长重新计时 / 每日上限 / 答错重来与锁定 /
后台鉴权 / 题库校验 / 导入导出 / 备份恢复。

测试会临时新建「自检题库」并改设置，结束时用备份接口整份还原。
"""

import hashlib
import http.cookiejar
import json
import os
import random
import re
import shutil
import sys
import time
import tempfile
import threading
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import ai_bank  # noqa: E402
import auto_bank  # noqa: E402
import feedback  # noqa: E402
import importer  # noqa: E402
import learning  # noqa: E402
import mistakes  # noqa: E402
import progress  # noqa: E402
import qa_audit  # noqa: E402
import qa_review  # noqa: E402
import router_adapter  # noqa: E402
import savings  # noqa: E402
import schedule  # noqa: E402
import store  # noqa: E402
import tizhuang  # noqa: E402

HOST = os.environ.get("WIFIGATE_HOST", "http://127.0.0.1:8080")
SEED = random.randint(1, 250)
IP_MAIN = "10.%d.21.5" % SEED

with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
    CFG = json.load(f)

_jar = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_jar))

passed = 0
failed = 0

TEST_BANK = {
    "name": "自检题库",
    "tiers": [{"questions": 1, "minutes": 30}, {"questions": 2, "minutes": 60}],
    "devices": [],
    "questions": [
        {"type": "single", "text": "自检题：2 + 3 = ?", "options": ["4", "5", "6"],
         "answer": 1, "explain": "2 + 3 = 5。", "stage": "小学", "subject": "数学",
         "star": 1},
        {"type": "single", "text": "自检题：6 × 7 = ?", "options": ["42", "36", "48"],
         "answer": 0, "explain": "6 × 7 = 42。", "stage": "小学", "subject": "数学",
         "star": 1},
        # 3.11.0：答错加题需要题库有富余题，扩到 8 道
        {"type": "single", "text": "自检题：3 + 4 = ?", "options": ["7", "8", "9"],
         "answer": 0, "explain": "3 + 4 = 7。", "stage": "小学", "subject": "数学",
         "star": 1},
        {"type": "single", "text": "自检题：9 - 5 = ?", "options": ["3", "4", "5"],
         "answer": 1, "explain": "9 - 5 = 4。", "stage": "小学", "subject": "数学",
         "star": 1},
        {"type": "single", "text": "自检题：2 × 5 = ?", "options": ["10", "12", "14"],
         "answer": 0, "explain": "2 × 5 = 10。", "stage": "小学", "subject": "数学",
         "star": 1},
        {"type": "single", "text": "自检题：12 ÷ 3 = ?", "options": ["3", "4", "6"],
         "answer": 1, "explain": "12 ÷ 3 = 4。", "stage": "小学", "subject": "数学",
         "star": 1},
        {"type": "single", "text": "自检题：15 - 8 = ?", "options": ["6", "7", "8"],
         "answer": 1, "explain": "15 - 8 = 7。", "stage": "小学", "subject": "数学",
         "star": 1},
        {"type": "single", "text": "自检题：4 × 4 = ?", "options": ["14", "16", "18"],
         "answer": 1, "explain": "4 × 4 = 16。", "stage": "小学", "subject": "数学",
         "star": 1},
    ],
}


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print("PASS  %s %s" % (name, detail))
    else:
        failed += 1
        print("FAIL  %s %s" % (name, detail))


def _open(req, opener):
    if opener is None:
        return urllib.request.urlopen(req, timeout=10)
    return opener.open(req, timeout=10)


def call(path, data=None, ip=None, opener=None):
    headers = {"X-Forwarded-For": ip or IP_MAIN, "Content-Type": "application/json"}
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(HOST + path, data=body, headers=headers)
    try:
        with _open(req, opener) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def admin(path, data=None, ip=None):
    code, raw = call(path, data, ip, _opener)
    return code, _maybe_json(raw)


def _maybe_json(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def answers_of(bank_id):
    """从后台读出某题库的正确答案，用来构造「必定答错」的选项。"""
    code, st = admin("/api/admin/state")
    for b in st.get("banks", []):
        if b["id"] == bank_id:
            return {q["id"]: q["answer"] for q in b["questions"]}
    return {}


def wrong_pick(q, right_map):
    right = right_map.get(q["id"], 0)
    right_list = right if isinstance(right, list) else [right]
    for i in range(len(q["options"])):
        if i not in right_list:
            return [i]
    return [0]


def start(tier, ip=None, target=None):
    payload = {"tier": tier}
    if target:
        payload["target"] = target
    return admin("/api/start", payload, ip)


def answer(qid, choices, ip=None):
    return admin("/api/answer", {"id": qid, "choices": choices}, ip)


def play(round_data, right_ids, ip=None):
    """按给定答案顺序答完一轮，返回最后一次响应。"""
    d = round_data
    last = {}
    guard = 0
    while guard < 40:
        guard += 1
        q = d.get("question")
        if not q:
            break
        right = right_ids.get(q["id"], 0)
        pick = right if isinstance(right, list) else [right]
        code, d = answer(q["id"], pick, ip)
        last = d
        if d.get("done") or not d.get("ok"):
            break
    return last


def main():
    global IP_MAIN
    try:
        code, raw = call("/api/health")
        health = json.loads(raw)
        check("服务可达", code == 200 and health.get("ok") is True,
              "模式=%s，绑定 %s" % (health.get("mode"), health.get("bind")))
        check("已加载题库", int(health.get("questions", 0)) >= 100,
              "%s 套 / %s 道" % (health.get("banks"), health.get("questions")))
    except Exception as exc:
        print("服务未启动：%s" % exc)
        print("请先运行 python3 server.py")
        sys.exit(1)

    target = health.get("lan_ip") or ""
    if health.get("mode") != "mock" and target and not target.startswith("127."):
        IP_MAIN = target       # 真实模式下用本机内网 IP，路由器才查得到 MAC

    # ---- 解析层单测 ----
    device_list = {
        "mac": "6A:B1:04:E6:C1:D8",
        "list": [
            {"mac": "1A:70:07:03:B4:A1", "name": "iPad", "type": 2,
             "authority": {"wan": 0},
             "ip": [{"downspeed": "0", "ip": "192.168.31.252"}]},
            {"mac": "84:D3:28:BC:79:2E", "name": "Huo-2", "type": 2,
             "authority": {"wan": 1}, "ip": [{"ip": "192.168.31.201"}]},
        ],
    }
    hit = router_adapter._find_mac_by_ip(device_list, "192.168.31.252")
    check("嵌套 IP 反查 MAC", hit == "1a:70:07:03:b4:a1", "MAC=%s" % hit)
    check("读取 authority.wan",
          router_adapter.find_authority_wan(device_list, "192.168.31.252") == 0)
    check("设备列表归一化",
          len(router_adapter.normalize_devices(device_list)) == 2)

    original_post = router_adapter._post
    try:
        router_adapter._post = lambda url, data, timeout=6: (
            '{"code":0,"token":"abc123def456",'
            '"url":"/cgi-bin/luci/;stok=abc123def456/web/home"}')
        rcfg = dict(CFG["router"], admin_password="unit-test", stok="")
        adapter = router_adapter.MiWifiAdapter(rcfg, lambda m: None)
        adapter._token_expired = True
        check("stok 失效后自动重登",
              adapter.get_stok(force_refresh=True) == "abc123def456")
        try:
            adapter._check_token('{"code":401,"msg":"Invalid token"}')
            check("401 识别为登录态失效", False)
        except router_adapter.TokenExpired:
            check("401 识别为登录态失效", True)
    finally:
        router_adapter._post = original_post

    # ---- 时长计算单测 ----
    import server as srv  # 只导入，不启动服务
    now = time.time()
    check("剩余时间按分钟向上取整",
          srv.minutes_left({"expire_at": now + 600}) == 10)
    check("永久放行返回 None", srv.minutes_left({"expire_at": 0}) is None)
    check("已过期返回 0", srv.minutes_left({"expire_at": now - 60}) == 0)
    check("今日累计按日期归零",
          srv.granted_today({"day": "2000-01-01", "today_minutes": 99}) == 0)

    # ---- 3.11.0 放行规则单测（纯校验函数，不碰真实数据）----
    s = store.validate_settings({}, {})
    check("放行规则默认：正确率 80% / 每答错加 2 题",
          s["pass_mode"] == "rate" and s["pass_rate_percent"] == 80 and
          s["wrong_add_questions"] == 2)
    s2 = store.validate_settings(
        {"pass_mode": "strict"}, {"pass_rate_percent": 70,
                                  "wrong_add_questions": 5})
    check("未提交的放行规则字段沿用当前值",
          s2["pass_mode"] == "strict" and s2["pass_rate_percent"] == 70 and
          s2["wrong_add_questions"] == 5)
    for name, patch in (("正确率阈值低于 50 被拒绝", {"pass_rate_percent": 40}),
                       ("正确率阈值超过 100 被拒绝", {"pass_rate_percent": 101}),
                       ("答错加题数为负被拒绝", {"wrong_add_questions": -1}),
                       ("答错加题数超过 10 被拒绝", {"wrong_add_questions": 11}),
                       ("未知的放行规则被拒绝", {"pass_mode": "随便填"})):
        try:
            store.validate_settings(patch, {})
            check(name, False)
        except store.StoreError:
            check(name, True)

    # ---- 3.12.0 放行规则存到题库上（校验函数，纯逻辑）----
    ok_bank = {"id": "bank_selftest", "name": "校验用题库",
               "tiers": [{"questions": 1, "minutes": 30}], "devices": [],
               "questions": [{"type": "single", "text": "自检：1 + 1 = ?",
                              "options": ["1", "2"], "answer": 1}]}
    b1 = store.validate_bank(dict(ok_bank, pass_mode="strict",
                                  pass_rate_percent=90, wrong_add_questions=0))
    check("题库可各自保存放行规则（严格 / 90% / 不加题）",
          b1["pass_mode"] == "strict" and b1["pass_rate_percent"] == 90 and
          b1["wrong_add_questions"] == 0)
    b2 = store.validate_bank(ok_bank, pass_default={
        "pass_mode": "rate", "pass_rate_percent": 65, "wrong_add_questions": 3})
    check("题库没带放行规则时沿用默认值（老数据升级行为不变）",
          b2["pass_mode"] == "rate" and b2["pass_rate_percent"] == 65 and
          b2["wrong_add_questions"] == 3)
    for name, patch in (("题库正确率阈值非法被拒绝", {"pass_rate_percent": 10}),
                        ("题库答错加题数非法被拒绝", {"wrong_add_questions": 99}),
                        ("题库未知放行模式被拒绝", {"pass_mode": "随便填"})):
        try:
            store.validate_bank(dict(ok_bank, **patch))
            check(name, False)
        except store.StoreError:
            check(name, True)

    # ---- 答题时段规则单测（纯函数、固定时间戳，不碰真实路由器）----
    # 2026-11-09 是周一，at(0)=周一、at(5)=周六、at(6)=周日
    def at(day, hour, minute=0):
        return time.mktime((2026, 11, 9 + day, hour, minute, 0, 0, 0, -1))

    week = schedule.normalize({
        "enabled": True,
        "days": ["18:00-20:00"] * 5 + ["09:00-22:00"] * 2,
    })
    check("时段规则规范化为周一到周日 7 天",
          len(week["days"]) == 7 and week["days"][0] == [["18:00", "20:00"]])
    check("工作日/周末相同的规则合并显示",
          "周一至周五" in schedule.summary(week) and "周六、周日" in schedule.summary(week))
    st = schedule.window_state(week, at(0, 19))
    check("周一 19:00 允许答题，20:00 结束",
          st["allowed"] and st["ends_hhmm"] == "20:00")
    st = schedule.window_state(week, at(0, 21))
    check("周一 21:00 禁止消费并给出下次时间",
          not st["allowed"] and st["next_label"] == "周二 18:00")
    st = schedule.window_state(week, at(5, 10))
    check("周六按周末规则 09:00-22:00 允许",
          st["allowed"] and st["ends_hhmm"] == "22:00")
    check("时段说明包含下次可消费时间",
          "下次可消费" in schedule.hint(schedule.window_state(week, at(0, 21))))

    night = schedule.normalize({"enabled": True, "days": ["22:00-06:00"] * 7})
    st = schedule.window_state(night, at(0, 23))
    check("跨夜时段 23:00 允许且次日 06:00 结束",
          st["allowed"] and st["ends_hhmm"] == "06:00")
    check("跨夜时段次日凌晨 03:00 仍允许",
          schedule.window_state(night, at(1, 3))["allowed"])
    check("跨夜时段次日中午 12:00 禁止",
          not schedule.window_state(night, at(1, 12))["allowed"])

    full = schedule.normalize({"enabled": True, "days": ["00:00-24:00"] * 7})
    check("00:00-24:00 全天允许",
          schedule.window_state(full, at(2, 3))["allowed"])
    check("未配规则的设备不受限制",
          schedule.window_state(None, at(2, 3))["unlimited"])
    check("启用但整周留空 = 不限制",
          schedule.window_state(
              schedule.normalize({"enabled": True, "days": []}),
              at(2, 3))["unlimited"])
    check("停用规则 = 不限制",
          schedule.window_state(
              schedule.normalize({"enabled": False,
                                  "days": ["18:00-20:00"] * 7}),
              at(2, 3))["unlimited"])

    t = at(0, 19, 30)
    e, hh = schedule.clamp_expire(int(t + 600), week, t)
    check("时段内未超时的放行不截断", e == int(t + 600) and hh is None)
    e, hh = schedule.clamp_expire(int(t + 3600), week, t)
    check("超出本时段的放行被截到时段结束",
          e == int(at(0, 20)) and hh == "20:00")
    e, hh = schedule.clamp_expire(0, week, t)
    check("永久档位被截到本时段结束", e == int(at(0, 20)) and hh == "20:00")
    try:
        schedule.clamp_expire(int(t + 3600), week, at(0, 21))
        check("时段外拒绝放行", False, "没有抛异常")
    except schedule.OutsideSchedule:
        check("时段外拒绝放行", True)
    check("无规则时保留永久放行",
          schedule.clamp_expire(0, None, t) == (0, None))

    for bad in ("25:00-26:00", "18:00", "18:00-18:00", "abc"):
        try:
            schedule.parse_window(bad)
            good = False
        except schedule.ScheduleError:
            good = True
        check("拒绝非法时间段 %s" % bad, good)
    check("坏规则条目在整份加载时被忽略",
          len(schedule.normalize_all({
              "02:00:00:00:00:81": {"days": ["bad"]},
              "02:00:00:00:00:82": {"days": ["18:00-20:00"] * 7},
          })) == 1)

    # ---- 3.17.0 时段更灵活：一天多段 + 免答题自由上网时段 ----
    multi = schedule.normalize({
        "enabled": True,
        "days": ["07:30-08:00, 18:00-20:00", "", "", "", "", "", ""],
    })
    check("一天可以配多个可答题时段",
          multi["days"][0] == [["07:30", "08:00"], ["18:00", "20:00"]],
          str(multi["days"][0]))
    check("免答题时段写法 free:18:00-19:00 能被解析",
          schedule.parse_window("free:18:00-19:00") == ["18:00", "19:00", "free"] and
          schedule.parse_window("free：22:00-06:00") == ["22:00", "06:00", "free"] and
          schedule.parse_window("free:00:00-24:00") == ["00:00", "24:00", "free"])

    mixed = schedule.normalize({
        "enabled": True,
        "days": ["07:30-08:00, free:20:00-21:00", "", "", "", "", "", ""],
    })
    check("可答题与免答题时段可以混在同一天",
          mixed["days"][0] == [["07:30", "08:00"],
                               ["20:00", "21:00", "free"]],
          str(mixed["days"][0]))
    st_free = schedule.window_state(mixed, at(0, 20, 30))
    check("自由上网时段内 free=True，且不用答题",
          st_free["free"] and st_free["allowed"] and
          st_free["free_hhmm"] == "21:00" and not st_free["unlimited"],
          str({k: st_free.get(k) for k in ("free", "allowed", "free_hhmm")}))
    check("自由上网时段结束后恢复禁止",
          not schedule.window_state(mixed, at(0, 21, 30))["allowed"])
    check("消费时段内 free=False",
          not schedule.window_state(mixed, at(0, 7, 45))["free"])
    check("答题页提示会说明自由上网时段",
          "自由上网" in schedule.hint(st_free) and "21:00" in schedule.hint(st_free))
    check("摘要里标出免答题时段",
          "免答题" in schedule.summary(mixed), schedule.summary(mixed))

    overlap = schedule.normalize({
        "enabled": True,
        "days": ["18:00-22:00, free:19:00-20:00", "", "", "", "", "", ""],
    })
    check("重叠时按自由上网算（不用答题）",
          schedule.window_state(overlap, at(0, 19, 30))["free"] and
          schedule.window_state(overlap, at(0, 21, 0))["free"] is False)

    # 免答题时段的放行同样截到时段结束
    t2 = at(0, 20, 30)
    e2, _ = schedule.clamp_expire(int(t2 + 3600), mixed, t2)
    check("自由上网时段里放行也截到时段结束",
          e2 == int(at(0, 21)) and
          schedule.window_state(mixed, t2)["free"])

    # ---- 服务器：自由上网时段自动放行 / 时段结束自动回收 ----
    _saved_adapter, _saved_store = srv.ADAPTER, srv.STORE
    srv.ADAPTER = router_adapter.MockAdapter({}, lambda m: None)

    class _FakeStore:
        def bank_for_mac(self, mac):
            return {"id": "bank_x", "name": "自由时段测试库"}

    srv.STORE = _FakeStore()
    try:
        _now = time.time()
        _free_mac = "aa:bb:cc:dd:ee:31"
        _sched_states = {_free_mac: {
            "limited": True, "free": True, "allowed": True,
            "free_until": _now + 600, "free_start": _now - 60,
            "free_hhmm": "21:00",
        }}
        _grants = {_free_mac: {"mac": _free_mac, "reblocked": True,
                               "manual": True, "reblocked_at": _now - 3600}}
        _ch = srv._sync_free_windows(_grants, _sched_states, _now)
        _rec = _grants.get(_free_mac) or {}
        check("自由上网时段自动放行，并把放行记录写到时段结束",
              _ch and _rec.get("free") is True and
              int(_rec.get("expire_at") or 0) == int(_now + 600) and
              srv.ADAPTER.limit_of(_free_mac)["down"] == 0,
              str({k: _rec.get(k) for k in ("free", "expire_at")}))
        _ch2 = srv._sync_free_windows(_grants, _sched_states, _now)
        check("同一自由时段不会反复调路由器", _ch2 is False)

        # 家长在本时段里手动断过网 → 尊重，不自动放开
        srv._free_opened.clear()
        _ch3 = srv._sync_free_windows(
            {_free_mac: {"mac": _free_mac, "manual": True, "reblocked": True,
                         "reblocked_at": _now - 10}}, _sched_states, _now)
        check("家长在自由时段内手动断网时不会被自动放开", _ch3 is False)
        check("自由时段结束后状态回到禁止，放行记录到点即被回收",
              not schedule.window_state(
                  schedule.normalize({"enabled": True,
                                      "days": ["free:18:00-19:00"] * 7}),
                  at(0, 19, 30))["allowed"])
    finally:
        srv.ADAPTER, srv.STORE = _saved_adapter, _saved_store
        srv._free_opened.clear()

    # ---- 页面与鉴权 ----
    code, raw = call("/")
    check("答题页可访问", code == 200 and "上网先答题" in raw, "HTTP %s" % code)
    check("答题页无家长控制残留", "ctrl-card" not in raw)
    code, raw = call("/admin")
    check("管理后台可访问", code == 200 and "管理后台" in raw, "HTTP %s" % code)
    check("后台含断网/放行控制", "deviceWan" in raw and "已放行" in raw)
    check("后台设备页只显示当前管理对象的受控设备 + 顶部有添加入口",
          "controlled = devices.filter(function (d) {" in raw and
          "d.bank_id === currentBankId" in raw and
          'id="dev-add"' in raw and 'id="dev-add-mac"' in raw and
          'id="dev-add-bank"' in raw and 'id="dev-add-btn"' in raw and
          "function renderAddDevicePicker(" in raw and
          "function addControlledDevice(" in raw and
          "/api/admin/bank/assign" in raw and
          "添加受控设备" in raw and
          "当前管理对象" in raw,
          "列表按当前管理对象过滤，顶部可添加")

    code, res = admin("/api/admin/state")
    check("未登录访问后台被拒", code == 401, "HTTP %s" % code)

    code, res = admin("/api/admin/login", {"password": "definitely-wrong"},
                      ip="10.%d.99.9" % SEED)
    check("错误管理密码被拒", code == 401, "HTTP %s" % code)

    code, res = admin("/api/admin/login",
                      {"password": CFG["server"].get("admin_password", "")})
    check("正确管理密码登录", code == 200 and res.get("ok") is True)

    admin("/api/admin/unlock", {})     # 清掉上次自检留下的锁定，保证可重复运行

    code, st = admin("/api/admin/state")
    ok_state = code == 200 and isinstance(st.get("banks"), list) and st["banks"]
    check("登录后读取多题库", ok_state,
          "%s 套题库" % len(st.get("banks", [])))
    if not ok_state:
        print("后台不可用，后续自检中止")
        sys.exit(1)

    # 上一次异常中断可能留下「自检题库」，先清掉，保证起始状态干净
    for b in list(st["banks"]):
        if b["name"] == TEST_BANK["name"] and len(st["banks"]) > 1:
            admin("/api/admin/bank/delete", {"id": b["id"]})
            code, st = admin("/api/admin/state")

    orig_backup = st
    orig_banks = len(st["banks"])
    orig_settings = st["settings"]
    orig_cap = orig_settings["daily_cap_minutes"]

    grants_path = os.path.join(BASE, "state", "grants.json")
    grants_before = {}
    if os.path.exists(grants_path):
        try:
            grants_before = json.load(open(grants_path, encoding="utf-8"))
        except ValueError:
            grants_before = {}

    # 3.6.0：自检会触碰 AI 配置与学情文件，跑完按原始字节还原
    extra_paths = {}
    for _name in ("ai.json", "learning.json", "auto_bank.json",
                  "savings.json"):
        _p = os.path.join(BASE, "state", _name)
        extra_paths[_p] = (open(_p, "rb").read()
                           if os.path.exists(_p) else None)

    # ---- 设备识别与归属 ----
    code, info = admin("/api/quiz")
    mac = info.get("mac") or ""
    check("识别本机 MAC", code == 200 and bool(mac), "MAC=%s" % mac)
    if mac and os.path.exists(grants_path):
        try:
            grants_now = json.load(open(grants_path, encoding="utf-8"))
        except ValueError:
            grants_now = {}
        if mac in grants_now:
            grants_now.pop(mac, None)
            with open(grants_path, "w", encoding="utf-8") as f:
                json.dump(grants_now, f, ensure_ascii=False, indent=2)
    if info.get("need"):
        check("已归属设备返回题库", bool(info.get("bank", {}).get("name")),
              info.get("bank", {}).get("name", ""))
    elif info.get("pick_target"):
        check("不受控设备可代答", bool(info.get("targets")),
              "可选 %s 台" % len(info.get("targets") or []))
    else:
        check("未归属设备提示不受控", info.get("reason") == "not_managed")

    code, res = start(0)
    if info.get("need"):
        check("已归属时可开始答题", code == 200)
    elif info.get("pick_target"):
        check("代答必须指定目标设备", code == 403, "HTTP %s" % code)
    else:
        check("未归属设备不能开始答题", code == 403, "HTTP %s" % code)

    # 代答：指定目标设备后能正常开局，且题库取自目标设备
    if info.get("pick_target") and info.get("targets"):
        tgt = info["targets"][0]
        code, res = start(0, target=tgt["mac"])
        check("代答指定设备可开局", code == 200, "HTTP %s" % code)
        check("代答题库取自目标设备",
              res.get("bank", {}).get("name") == tgt["bank"]["name"],
              "%s" % res.get("bank", {}).get("name"))
        code, res = start(0, target="02:00:00:00:00:01")
        check("代答拒绝非受控设备", code == 403, "HTTP %s" % code)

    # ---- 新建题库并分配设备 ----
    code, res = admin("/api/admin/bank", dict(TEST_BANK))
    test_bank = res.get("bank") or {}
    check("新建题库", code == 200 and bool(test_bank.get("id")),
          "%s / %s 道" % (test_bank.get("name"), len(test_bank.get("questions", []))))

    def set_pass_rule(**rule):
        """按题库设置放行规则（3.12.0：规则存在题库上，不再走全局设置）。"""
        code, cur_state = admin("/api/admin/state")
        b = next((x for x in (cur_state.get("banks") or [])
                  if x.get("id") == test_bank.get("id")), None)
        if not b:
            return 0, {"ok": False, "detail": "自检题库不存在"}
        b.update(rule)
        return admin("/api/admin/bank", b)

    code, res = admin("/api/admin/bank/assign",
                      {"mac": mac, "bank_id": test_bank.get("id", "")})
    check("设备分配到题库", code == 200 and res.get("result", {}).get("bank_id"),
          res.get("result", {}).get("bank_name", ""))

    # 3.49.0：老流程按「答对直接放行」验证；时间储蓄有单独一段自检（见文件末尾）
    code, res = admin("/api/admin/settings",
                      {"settings": {"savings_mode": "direct"}})
    check("把答题所得切回直接放行（老流程沿用）",
          code == 200 and (res.get("settings") or {}).get("savings_mode") == "direct")

    # ---- 手动断网 / 放行（后台设备页按钮与 gatectl 的服务端接口）----
    code, res = admin("/api/admin/device/wan")
    rows = res.get("devices") or []
    check("手动开关读取设备列表", code == 200 and
          any(d.get("mac") == mac for d in rows),
          "%s 台设备" % len(rows))
    check("设备列表返回服务器时间（倒计时校准）",
          isinstance(res.get("server_now"), (int, float)) and
          res["server_now"] > 0,
          str(res.get("server_now")))
    code, res = admin("/api/admin/device/wan", {"mac": mac, "wan": False})
    check("手动断网接口", code == 200 and
          res.get("record", {}).get("reblocked") is True,
          "HTTP %s" % code)
    code, res = admin("/api/admin/device/wan",
                      {"mac": mac, "wan": True, "minutes": 5})
    check("手动放行接口（5 分钟）", code == 200 and
          res.get("record", {}).get("minutes_left") == 5,
          "剩余 %s 分钟" % res.get("record", {}).get("minutes_left"))
    # 暂时放行时，设备列表里要有可供前端倒计时的到期时间
    code, res = admin("/api/admin/device/wan")
    row = next((d for d in (res.get("devices") or []) if d["mac"] == mac), {})
    check("暂时放行带到期时间", bool(row) and
          row.get("expire_at", 0) > res.get("server_now", 0) and
          row.get("remaining_minutes") == 5,
          "expire=%s 剩余=%s 分" % (row.get("expire_at"),
                                    row.get("remaining_minutes")))
    code, res = admin("/api/admin/device/wan", {"mac": "02:00:00:00:00:02",
                                                "wan": True})
    check("手动开关拒绝不存在设备", code in (404, 502),
          "HTTP %s%s" % (code, "（路由器不可达，按拉取失败处理）"
                         if code == 502 else ""))
    admin("/api/admin/device/wan", {"mac": mac, "wan": False})  # 恢复断网状态

    code, info = admin("/api/quiz")
    tiers = info.get("tiers") or []
    check("答题页拿到本题库档位", code == 200 and len(tiers) == 2,
          " / ".join("%s题→%s分" % (t["questions"], t["minutes"]) for t in tiers))
    check("初始剩余 0 分钟", info.get("remaining_minutes") == 0)

    code, res = start(9)
    check("非法档位被拒绝", code == 400, "HTTP %s" % code)

    # ---- 3.12.0：放行规则存在题库上；本段先把自检题库切回严格模式 ----
    # 验证原有「全对才放行、答错整轮重来」的行为保持不变。
    code, res = set_pass_rule(pass_mode="strict")
    check("后台可按题库切回严格模式（全部答对才放行）",
          code == 200 and (res.get("bank") or {}).get("pass_mode") == "strict",
          str((res.get("bank") or {}).get("pass_mode")))

    # ---- 逐题作答：答错重来 ----
    code, d = start(1)
    check("按档位出题（2 题档）", code == 200 and d.get("total") == 2,
          "本轮 %s 题 / %s 分钟" % (d.get("total"), d.get("minutes")))
    if not (d.get("question") or {}).get("id"):
        print("出题失败，后续自检中止：%s" % (d.get("detail") or d))
        sys.exit(1)
    q1 = d.get("question") or {}
    check("题目不下发答案与解析", "answer" not in q1 and "explain" not in q1)

    right = answers_of(test_bank["id"])
    code, d = answer(q1["id"], wrong_pick(q1, right))
    check("答错即时反馈", code == 200 and d.get("correct") is False)
    check("答错给出正确答案与解析",
          d.get("answer") is not None and bool(d.get("explain")),
          "答案=%s" % d.get("answer"))
    q2 = d.get("question") or {}
    code, d = answer(q2["id"], [right[q2["id"]]])
    check("一轮有错不算通过", d.get("done") is True and d.get("all_correct") is False,
          "错 %s 次" % d.get("wrong_count"))
    check("答错后返回档位以便重来", d.get("tier") == 1)

    code, d = answer("not-a-real-question", [0])
    check("没有轮次时拒绝作答", code == 409, "HTTP %s" % code)

    # ---- 全对 → 按档位放行 ----
    code, d = start(1)
    last = play(d, right)
    check("全部答对触发放行", last.get("all_correct") is True,
          "共 %s 题" % last.get("total"))
    check("按所选档位给时长", last.get("minutes") == 60,
          "本次 +%s 分钟" % last.get("minutes"))
    check("累计剩余 60 分钟", last.get("remaining_minutes") == 60,
          "今日 %s 分钟" % last.get("today_minutes"))
    check("返回到期时间", bool(last.get("expire_at")), str(last.get("expire_at")))
    check("放行返回设备 MAC", last.get("mac") == mac)

    grants = json.load(open(grants_path, encoding="utf-8"))
    rec = grants.get(mac) or {}
    check("放行记录落盘", bool(rec.get("expire_at")),
          "余额 %s 分钟" % rec.get("minutes"))

    code, info = admin("/api/quiz")
    check("答题页显示剩余时间", info.get("remaining_minutes") in (59, 60),
          "%s 分钟" % info.get("remaining_minutes"))

    # ---- 再答一档 → 从现在重新计时（不叠加） ----
    code, d = start(0)
    check("选 1 题档", code == 200 and d.get("total") == 1 and d.get("minutes") == 30)
    last = play(d, right)
    check("再答一档从现在重新计时", last.get("remaining_minutes") in (29, 30),
          "剩余 %s 分钟（原 60 分钟不叠加）" % last.get("remaining_minutes"))

    # ---- 每日上限 ----
    code, res = admin("/api/admin/settings",
                      {"settings": {"daily_cap_minutes": 100,
                                    "note": orig_settings["note"]}})
    check("设置每日上限", code == 200 and res.get("settings", {}).get(
        "daily_cap_minutes") == 100)
    code, d = start(0)
    check("上限内仍可开始答题", code == 200, "今日已得 %s" % info.get("today_minutes"))
    last = play(d, right)
    check("超出上限时按剩余额度发放", last.get("minutes") == 10,
          "本次 +%s 分钟（剩余额度 10）" % last.get("minutes"))
    code, res = start(0)
    check("额度用完拒绝开始", code == 409 and res.get("reason") == "daily_cap",
          res.get("detail", ""))

    admin("/api/admin/settings",
          {"settings": {"daily_cap_minutes": orig_cap,
                        "note": orig_settings["note"]}})

    # 3.48.0：免密进入后台的手机（信任 MAC）
    code, res = admin("/api/admin/settings", {
        "settings": {"admin_trusted": ["AA:BB:CC:DD:EE:FF"],
                     "daily_cap_minutes": orig_cap,
                     "note": orig_settings["note"]}})
    _trusted = (res.get("settings") or {}).get("admin_trusted") or []
    check("可以设置免密进入后台的手机（MAC 列表）",
          code == 200 and _trusted == ["aa:bb:cc:dd:ee:ff"])
    code, st_now = admin("/api/admin/state")
    check("免密手机列表回读到设置里",
          (st_now.get("settings") or {}).get("admin_trusted") ==
          ["aa:bb:cc:dd:ee:ff"])
    _old_rt3 = store.RUNTIME_PATH
    try:
        store.RUNTIME_PATH = os.path.join(tempfile.mkdtemp(prefix="wg-trust-"),
                                          "runtime.json")
        with open(store.RUNTIME_PATH, "w", encoding="utf-8") as f:
            json.dump({"version": 3, "banks": [{
                "id": "bank_trust", "name": "信任测试", "enabled": True,
                "devices": [], "tiers": [{"questions": 1, "minutes": 30}],
                "questions": [{"id": "t1", "type": "single", "text": "1+1=?",
                               "options": ["2", "3"], "answer": 0, "explain": "",
                               "stage": "", "grade": "", "subject": "",
                               "star": 2, "topic": "", "chapter": "", "source": ""}],
            }], "settings": {"admin_trusted": ["aa:bb:cc:dd:ee:ff"]},
                "schedules": {}}, f, ensure_ascii=False)
        _st3 = store.Store()
        _tok = _st3.issue_session()
        check("受信任设备可以直接发后台会话；不信任的设备不行",
              _st3.is_trusted_admin("AA:BB:CC:DD:EE:FF") is True and
              _st3.is_trusted_admin("11:22:33:44:55:66") is False and
              _st3.check_session(_tok) is True)
    finally:
        store.RUNTIME_PATH = _old_rt3
    admin("/api/admin/settings", {
        "settings": {"admin_trusted": [], "daily_cap_minutes": orig_cap,
                     "note": orig_settings["note"]}})

    # 3.50.7：每个档位可以各配放行规则
    _pt_ip = "10.%d.21.66" % SEED
    _ph = hashlib.md5(_pt_ip.encode("utf-8")).hexdigest()
    _pt_mac = "02:%s:%s:%s:%s:%s" % (_ph[0:2], _ph[2:4], _ph[4:6],
                                     _ph[6:8], _ph[8:10])
    _pt_bank = {
        "name": "档位规则自检",
        "tiers": [
            {"questions": 1, "minutes": 30, "pass_mode": "strict"},
            {"questions": 2, "minutes": 60, "pass_mode": "rate",
             "pass_rate_percent": 70, "wrong_add_questions": 0},
        ],
        "devices": [_pt_mac],
        "questions": [
            {"type": "single", "text": "档位规则自检：1+1=?", "options": ["2", "3"],
             "answer": 0, "explain": "", "stage": "小学", "subject": "数学",
             "star": 1},
            {"type": "single", "text": "档位规则自检：2+2=?", "options": ["3", "4"],
             "answer": 1, "explain": "", "stage": "小学", "subject": "数学",
             "star": 1},
        ],
    }
    code, res = admin("/api/admin/bank", _pt_bank)
    _pt_id = (res.get("bank") or {}).get("id", "")
    _pt_tiers = (res.get("bank") or {}).get("tiers") or []
    check("每个奖励档位可各配放行规则（3.50.7）",
          code == 200 and len(_pt_tiers) == 2 and
          _pt_tiers[0].get("pass_mode") == "strict" and
          _pt_tiers[1].get("pass_mode") == "rate" and
          _pt_tiers[1].get("pass_rate_percent") == 70,
          str([(t.get("pass_mode"), t.get("pass_rate_percent"))
               for t in _pt_tiers]))
    code, quiz = admin("/api/quiz")
    _tg = next((t for t in quiz.get("targets") or []
                if t.get("mac") == _pt_mac), {})
    check("答题页下发的档位带各自规则（3.50.7）",
          ((_tg.get("tiers") or [{}])[0].get("pass_rule") or {}).get("mode")
          == "strict" and
          ((_tg.get("tiers") or [{}, {}])[1].get("pass_rule") or {}).get("rate")
          == 70)
    _pt_ans = {q["id"]: q["answer"] for q in (res.get("bank") or {}).get("questions") or []}
    code, rnd = start(0, target=_pt_mac)
    _q = rnd.get("question") or {}
    _right = _pt_ans.get(_q.get("id"), 0)
    _wrong = [i for i in range(len(_q.get("options") or []))
              if i != (_right[0] if isinstance(_right, list) else _right)][0]
    code, fb = answer(_q.get("id"), [_wrong])
    check("档位规则：strict 档答错一轮不通过（3.50.7）",
          fb.get("done") is True and fb.get("all_correct") is False,
          str({k: fb.get(k) for k in ("done", "all_correct")}))
    code, rnd = start(1, target=_pt_mac)
    _last = {}
    for _ in range(2):
        _q = rnd.get("question") or {}
        if not _q:
            break
        _a = _pt_ans.get(_q.get("id"), 0)
        code, _last = answer(_q.get("id"), _a if isinstance(_a, list) else [_a])
        rnd = _last
        if _last.get("done"):
            break
    check("档位规则：rate 档按自己的阈值通过（3.50.7）",
          _last.get("done") is True and _last.get("all_correct") is True and
          _last.get("pass_rate_percent") == 70,
          str({k: _last.get(k) for k in ("done", "all_correct", "pass_rate_percent")}))
    if _pt_id:
        admin("/api/admin/bank/delete", {"id": _pt_id})

    # ---- 3.12.0 正确率放行：答错当场加题 + 达标放行（配在题库上）----
    code, res = set_pass_rule(pass_mode="rate", pass_rate_percent=80,
                              wrong_add_questions=2)
    check("题库可以配成正确率放行（80% / 每答错加 2 题）",
          code == 200 and (res.get("bank") or {}).get("pass_mode") == "rate"
          and (res.get("bank") or {}).get("pass_rate_percent") == 80
          and (res.get("bank") or {}).get("wrong_add_questions") == 2)

    # 给自检题库加一个 5 题档，让「答错还能达标」有稀释空间
    code, cur = admin("/api/admin/state")
    tb = next((b for b in cur.get("banks") or []
               if b.get("id") == test_bank.get("id")), {})
    tb["tiers"] = (tb.get("tiers") or []) + [{"questions": 5, "minutes": 30}]
    code, res = admin("/api/admin/bank", tb)
    check("题库新增 5 题档位",
          code == 200 and len((res.get("bank") or {}).get("tiers") or []) == 3)

    code, info = admin("/api/quiz")
    pr = info.get("pass_rule") or {}
    check("答题页按本题库下发放行规则（模式/阈值/加题数）",
          pr.get("mode") == "rate" and pr.get("rate") == 80 and pr.get("add") == 2,
          str(pr))
    tgt_pr = ((info.get("targets") or [{}])[0] or {}).get("pass_rule") or {}
    check("可选设备列表里每台设备带自己题库的放行规则",
          bool(tgt_pr) and tgt_pr == pr, str(tgt_pr))

    # 全局设置里的那份只作为新题库的默认值，不能盖掉题库自己的规则
    admin("/api/admin/settings", {"settings": {
        "pass_mode": "strict", "pass_rate_percent": 60,
        "wrong_add_questions": 0, "daily_cap_minutes": orig_cap,
        "note": orig_settings["note"]}})
    code, info = admin("/api/quiz")
    pr2 = info.get("pass_rule") or {}
    check("判卷按题库自己的规则，全局设置只作新题库默认值",
          pr2.get("mode") == "rate" and pr2.get("rate") == 80 and
          pr2.get("add") == 2, str(pr2))
    admin("/api/admin/settings", {"settings": {
        "pass_mode": "rate", "pass_rate_percent": 80,
        "wrong_add_questions": 2, "daily_cap_minutes": orig_cap,
        "note": orig_settings["note"]}})

    right = answers_of(test_bank["id"])

    # ① 答错当场加题：5 题档答错第 1 题 → 本轮 5 → 7 题，继续作答
    code, d = start(2)
    q1 = d.get("question") or {}
    code, d = answer(q1["id"], wrong_pick(q1, right))
    check("答错当场追加 2 题（本轮 5 → 7）",
          d.get("ok") is True and d.get("done") is False and
          d.get("added_questions") == 2 and d.get("total") == 7 and
          bool(d.get("question")), "加 %s 题 / 共 %s 题"
          % (d.get("added_questions"), d.get("total")))
    last = play(d, right)
    check("正确率 86% ≥ 80%，答错一题也能达标放行",
          last.get("done") is True and last.get("all_correct") is True and
          last.get("accuracy_percent") == 86 and last.get("minutes") == 30,
          "正确率 %s%%" % last.get("accuracy_percent"))
    check("达标放行同样按档位给时长",
          bool(last.get("expire_at")) and
          last.get("remaining_minutes") in (29, 30),
          "剩余 %s 分钟" % last.get("remaining_minutes"))

    # ② 不达标：2 题档答错 1 题 → 4 题里对 3 道 = 75% < 80%，需要重来
    code, d = start(1)
    q1 = d.get("question") or {}
    code, d = answer(q1["id"], wrong_pick(q1, right))
    check("小档位同样当场加题（2 → 4）",
          d.get("done") is False and d.get("added_questions") == 2 and
          d.get("total") == 4)
    last = play(d, right)
    check("75% < 80% 不算通过，需要重来",
          last.get("done") is True and last.get("all_correct") is False and
          last.get("accuracy_percent") == 75 and
          last.get("pass_rate_percent") == 80 and last.get("pass_mode") == "rate",
          "正确率 %s%% / 阈值 %s%%"
          % (last.get("accuracy_percent"), last.get("pass_rate_percent")))

    # ③ 边界：正确率恰好等于阈值也放行（≥ 判定）
    code, res = set_pass_rule(pass_rate_percent=75)
    check("题库阈值可以单独调成 75", code == 200 and
          (res.get("bank") or {}).get("pass_rate_percent") == 75)
    code, d = start(1)
    q1 = d.get("question") or {}
    code, d = answer(q1["id"], wrong_pick(q1, right))
    last = play(d, right)
    check("正确率恰好达到阈值也放行（≥ 判定）",
          last.get("all_correct") is True and last.get("accuracy_percent") == 75,
          "正确率 %s%%" % last.get("accuracy_percent"))
    set_pass_rule(pass_rate_percent=80)

    # ---- 题库校验 ----
    bad = dict(TEST_BANK, id=test_bank.get("id"),
               tiers=[{"questions": 99, "minutes": 30}])
    code, res = admin("/api/admin/bank", bad)
    check("档位题数超过题库被拒绝", code == 400, res.get("detail", "")[:40])
    bad2 = dict(TEST_BANK, id=test_bank.get("id"),
                tiers=[{"questions": 1, "minutes": 30}])
    del bad2["questions"]
    bad2["questions"] = [TEST_BANK["questions"][0], {"type": "single", "text": ""}]
    code, res = admin("/api/admin/bank", bad2)
    check("空题干被拒绝", code == 400, res.get("detail", "")[:40])

    code, res = admin("/api/admin/bank/delete", {"id": "bank_不存在"})
    check("删除不存在的题库被拒", code == 400, res.get("detail", "")[:30])

    # ---- 导入 / 导出 ----
    sample = ("题型,学段,年级,科目,题干,选项A,选项B,选项C,选项D,答案,解析,难度\n"
              "单选,小学,二年级,数学,自检题：7+8=?,13,14,15,16,C,7+8=15,1\n"
              "判断,小学,三年级,科学,自检题：月亮会发光。,正确,错误,,,错,反射太阳光,1\n")
    code, res = admin("/api/admin/import",
                      {"text": sample, "preview": True,
                       "bank_id": test_bank.get("id")})
    check("导入预览识别正确",
          code == 200 and res.get("parsed") == 2 and not res.get("errors"),
          "识别 %s 题" % res.get("parsed"))

    code, res = admin("/api/admin/import",
                      {"text": sample, "mode": "append",
                       "bank_id": test_bank.get("id")})
    check("导入指定题库成功", code == 200 and res.get("added") == 2,
          "该题库共 %s 题" % res.get("total"))

    code, res = admin("/api/admin/import",
                      {"text": sample, "mode": "append",
                       "bank_id": test_bank.get("id")})
    check("重复导入按题干去重",
          code == 200 and res.get("added") == 0 and res.get("skipped") == 2)

    code, res = admin("/api/admin/import",
                      {"text": "这不是表格", "format": "csv",
                       "bank_id": test_bank.get("id")})
    check("无法识别的数据被拒绝", code == 400, "HTTP %s" % code)

    code, raw = call("/api/admin/template.csv", opener=_opener)
    check("模板可下载", code == 200 and "题型" in raw and "题干" in raw,
          "%s 字节" % len(raw))

    code, raw = call("/api/admin/export.csv?bank=" + test_bank.get("id", ""),
                     opener=_opener)
    check("按题库导出 CSV", code == 200 and "自检题" in raw, "%s 字节" % len(raw))

    code, raw = call("/api/admin/export.json", opener=_opener)
    backup = _maybe_json(raw)
    check("备份包含全部题库",
          code == 200 and len(backup.get("banks") or []) >= 2,
          "%s 套" % len(backup.get("banks") or []))

    # ---- 解除归属 ----
    admin("/api/admin/bank/assign", {"mac": mac, "bank_id": ""})
    code, info = admin("/api/quiz")
    check("解除归属后不用答题", info.get("need") is False)
    code, res = start(0)
    check("不受控设备无法开始答题", code == 403, "HTTP %s" % code)

    # ---- 答错次数锁定（放最后，会锁 60 秒）----
    admin("/api/admin/bank/assign",
          {"mac": mac, "bank_id": test_bank.get("id")})
    # 3.12.0：锁定语义按「整轮重来」验证，先把自检题库切回严格模式；
    # 前面正确率模式的用例已累计错误计数，这里清零保持用例独立。
    set_pass_rule(pass_mode="strict")
    code, res = admin("/api/admin/unlock", {})
    check("清零答题错误计数（后台一键解锁）",
          code == 200 and res.get("ok") is True)
    limit = int(CFG["server"]["max_wrong_per_window"])
    right = answers_of(test_bank["id"])
    for i in range(limit):
        code, d = start(0)
        q = d.get("question") or {}
        if not q:
            break
        code, r = answer(q["id"], wrong_pick(q, right))
        check("答错一轮不计通过 #%s" % (i + 1),
              r.get("done") is True and r.get("all_correct") is False,
              "剩余 %s 次" % r.get("remain"))
    code, res = start(0)
    check("超出错误次数后锁定", code == 429, "HTTP %s" % code)

    # ---- AI 出题与学情接口（3.6.0；题库改动由下面的整份还原清理）----
    code, cur_state = admin("/api/admin/state")
    ai_bank_id = (cur_state.get("banks") or [{}])[0].get("id", "")
    code, res = admin("/api/admin/ai/config")
    aicfg = res.get("config") or {}
    check("AI 配置接口返回服务商预设与当前进度",
          code == 200 and bool(aicfg.get("presets")) and
          bool((aicfg.get("progress") or {}).get("label")),
          (aicfg.get("progress") or {}).get("label", ""))
    check("AI 配置永不回显 api_key 字段",
          "api_key" not in (res.get("config") or {}))
    check("AI 配置提供广州教材版本选项", len(aicfg.get("textbooks") or []) >= 3)

    code, res = admin("/api/admin/ai/config", {
        "provider": "deepseek", "api_key": "sk-selftest-abcdefgh",
        "textbook": "人教版（全科目）", "progress_auto": False,
        "term_scope": "第 1—2 单元（自检用）",
    })
    aicfg = res.get("config") or {}
    check("后台填写 API Key 只回显后四位",
          code == 200 and aicfg.get("has_key") is True and
          aicfg.get("key_hint") == "sk-****efgh" and
          "sk-selftest" not in json.dumps(res, ensure_ascii=False),
          aicfg.get("key_hint", ""))
    check("手动教学进度范围保存到配置",
          aicfg.get("progress_auto") is False and
          (aicfg.get("progress") or {}).get("scope") == "第 1—2 单元（自检用）")
    code, res = admin("/api/admin/ai/config", {"api_key": "sk-****efgh"})
    check("打码 Key 不会覆盖已保存密钥",
          (res.get("config") or {}).get("key_hint") == "sk-****efgh")
    code, res = admin("/api/admin/ai/config", {"clear_key": True})
    check("清除 Key 后配置显示未配置",
          (res.get("config") or {}).get("has_key") is False)
    code, res = admin("/api/admin/ai/test", {})
    check("未配置 Key 时测试连接如实报错", code == 502 and
          "API Key" in (res.get("detail") or ""), res.get("detail", "")[:40])

    # 3.51.5：离线模板出题已移除（自动/手动的 auto 模式失败直接报错，不再退回离线）
    code, res = admin("/api/admin/ai/generate", {
        "spec": {"stage": "小学", "grade": "四年级", "subject": "数学",
                 "count": 2, "mode": "auto"},
        "bank_id": ai_bank_id, "focus_weak": False})
    check("没配 Key 时 AI 出题直接报错、不回退离线模板（3.51.5）",
          code == 502 and "API Key" in (res.get("detail") or ""),
          str(res.get("detail"))[:60])

    code, res = admin("/api/admin/ai/generate", {
        "spec": {"stage": "小学", "grade": "四年级", "subject": "数学",
                 "count": 6, "mode": "offline"},
        "bank_id": ai_bank_id, "focus_weak": False,
    })
    qs = res.get("questions") or []
    qtypes = {q.get("type") for q in qs}
    check("离线生成单选/多选/判断混合题",
          code == 200 and len(qs) == 6 and qtypes == {"single", "multi", "judge"},
          str(sorted(qtypes)))
    check("生成题带知识点与来源",
          all(q.get("topic") and q.get("source") for q in qs))
    # 广州本地情境改成「固定随机种子」的纯函数用例，避免偶尔抽不到地名导致偶发失败
    _rnd = random.getstate()
    try:
        random.seed(20261114)
        _off = ai_bank.offline_generate(
            {"stage": "小学", "grade": "四年级",
             "subjects": ["语文", "数学"], "count": 20, "mode": "offline"})
    finally:
        random.setstate(_rnd)
    check("离线题含广州本地情境（20 道里必有）",
          len(_off) >= 10 and
          any(any(w in q.get("text", "") for w in
                  ("广州", "珠江", "早茶", "陈家祠", "白云山")) for q in _off),
          "生成 %s 道" % len(_off))
    check("生成结果携带当前教学进度",
          bool((res.get("progress") or {}).get("scope")))

    # 3.24.0：出题范围（地区/学段年级/进度/教材）挂在管理对象上，出题自动带上
    code, st2 = admin("/api/admin/state")
    _b0 = [b for b in (st2.get("banks") or []) if b["id"] == ai_bank_id][0]
    code, res = admin("/api/admin/bank", dict(
        _b0, region="广东省广州市", stage="小学", grade="五年级",
        progress_auto=False, term_scope="第 1—2 单元（自检范围）"))
    check("题库可保存出题范围（地区/学段年级/进度）",
          code == 200 and res["bank"]["region"] == "广东省广州市" and
          res["bank"]["stage"] == "小学" and res["bank"]["grade"] == "五年级" and
          res["bank"]["progress_auto"] is False and
          res["bank"]["term_scope"] == "第 1—2 单元（自检范围）",
          str((res.get("bank") or {}).get("detail")))
    code, pr = admin("/api/admin/progress?bank=" + ai_bank_id)
    check("进度接口按管理对象返回范围与推断教材",
          code == 200 and (pr.get("progress") or {}).get("scope") ==
          "第 1—2 单元（自检范围）" and pr.get("region") == "广东省广州市" and
          "广州地区常用" in (pr.get("textbook") or ""),
          (pr.get("textbook") or "")[:16])
    code, gen2 = admin("/api/admin/ai/generate", {
        "spec": {"subjects": ["数学"], "count": 2, "mode": "offline"},
        "bank_id": ai_bank_id, "focus_weak": False})
    check("AI 出题自动使用管理对象的出题范围",
          code == 200 and
          ((gen2.get("progress") or {}).get("scope") == "第 1—2 单元（自检范围）"))
    admin("/api/admin/bank", dict(
        _b0, region="广东省广州市", stage="", grade="",
        progress_auto=True, term_scope=""))
    code, res = admin("/api/admin/ai/apply",
                      {"questions": [], "bank_id": ai_bank_id})
    check("没有预览题时入库被拒绝", code == 400)
    code, res = admin("/api/admin/ai/apply",
                      {"questions": qs[:2], "bank_id": ai_bank_id, "mode": "append"})
    check("预览题目可追加进题库", code == 200 and res.get("added") == 2,
          "新增 %s 道" % res.get("added"))

    code, res = admin("/api/admin/learning")
    check("学情接口按题库汇总（3.18.0 起按人，不按设备）",
          code == 200 and isinstance(res.get("banks"), list) and
          all(b.get("bank_id") for b in res["banks"]) and
          all(("rounds" in b and "perfect" in b) for b in res["banks"]))
    _lb = (res.get("banks") or [{}])[0].get("bank_id") or ""
    code, res = admin("/api/admin/learning?bank=" + _lb)
    detail = res.get("detail") or {}
    check("学情明细含正确率/弱项/错题字段",
          code == 200 and detail.get("learner") == _lb and
          all(k in detail for k in
              ("accuracy", "weak", "wrong", "due_count")))
    # 3.34.0：学科分析（哪一门更弱）
    for _i in range(12):
        learning.record_answer("bank_subj_test", {
            "id": "subj%d" % _i, "text": "学科题%d" % _i, "type": "single",
            "options": ["A", "B"], "answer": 0,
            "subject": "数学" if _i < 6 else "英语",
            "topic": "知识点%d" % _i}, (_i < 6 and _i != 0))
    code, res = admin("/api/admin/learning?bank=bank_subj_test")
    _dsub = res.get("detail") or {}
    check("学情按学科分析并指出最弱学科（只列还有错题的学科）",
          code == 200 and _dsub.get("weakest_subject") == "英语" and
          any(s.get("subject") == "数学" and s.get("wrong_count") == 1
              for s in _dsub.get("subjects") or []) and
          any(s.get("subject") == "英语" and s.get("accuracy") == 0.0
              for s in _dsub.get("subjects") or []))
    # 3.39.0：删掉某学科的错题记录
    _del_before = learning.ability("bank_subj_test").get("wrong_count")
    _removed = learning.delete_wrong_by_subject("bank_subj_test", "英语")
    _after = learning.ability("bank_subj_test")
    check("可以只删某个学科的错题记录",
          _removed >= 1 and _after.get("wrong_count") == _del_before - _removed and
          all(w.get("subject") != "英语" for w in _after.get("wrong") or []))
    check("删光某科错题后，学科分析里不再显示这一科（3.41.0）",
          all(s.get("subject") != "英语" for s in _after.get("subjects") or []))
    code, res = admin("/api/admin/learning/wrong/delete",
                      {"bank_id": "bank_subj_test", "subject": "数学"})
    check("删除某科错题接口可用（只删该科）",
          code == 200 and res.get("ok") is True and
          all(w.get("subject") != "数学"
              for w in (res.get("detail") or {}).get("wrong") or []))
    learning.clear("bank_subj_test")

    # 3.47.0：每道题统计 + 学习统计（天/周/月/科目）
    _old_l4 = learning.PATH
    try:
        learning.PATH = os.path.join(tempfile.mkdtemp(prefix="wg-stats-"), "learning.json")
        _now = time.time()
        for _i, _ok in enumerate([True, False, True]):
            learning.record_answer("bank_stats", {
                "id": "st1", "text": "统计题", "type": "single",
                "options": ["A", "B"], "answer": 0, "subject": "数学",
                "topic": "加法"}, _ok, ts=_now - _i * 86400)
        learning.record_answer("bank_stats", {
            "id": "st2", "text": "英语题", "type": "judge",
            "options": ["正确", "错误"], "answer": 0, "subject": "英语",
            "topic": "时态"}, False, ts=_now)
        _qs = learning.question_stats("bank_stats")
        check("每道题统计做过/答对/答错次数",
              _qs.get("st1", {}).get("total") == 3 and _qs["st1"]["right"] == 2 and
              _qs["st1"]["wrong"] == 1 and _qs["st2"]["total"] == 1 and
              _qs["st2"]["wrong"] == 1)
        _ls = learning.stats("bank_stats", now=_now)
        check("学习统计按天/周/月/科目聚合",
              len(_ls["day"]) == 30 and len(_ls["week"]) == 12 and
              len(_ls["month"]) == 12 and
              any(r["total"] == 1 for r in _ls["day"]) and
              {x["subject"] for x in _ls["subjects"]} == {"数学", "英语"} and
              all("accuracy" in r for r in _ls["day"]))
    finally:
        learning.PATH = _old_l4

    code, res = admin("/api/admin/question/stats?bank=" + _lb)
    check("题目统计接口返回每道题的次数",
          code == 200 and isinstance(res.get("stats"), dict))
    code, res = admin("/api/admin/learning/stats?bank=" + _lb)
    check("学习统计接口返回天/周/月/科目序列",
          code == 200 and all(k in res for k in
                              ("day", "week", "month", "subjects")) and
          len(res["day"]) == 30 and len(res["week"]) == 12 and len(res["month"]) == 12)

    # 3.34.0：错题本里编辑题目 + 学生异议反馈
    _b34 = (cur_state.get("banks") or [{}])[0]
    _q34 = (_b34.get("questions") or [{}])[0]
    _qid34 = _q34.get("id")
    learning.record_answer(_b34["id"], {
        "id": _qid34, "text": _q34.get("text", ""),
        "type": _q34.get("type", "single"),
        "options": _q34.get("options") or [],
        "answer": _q34.get("answer", 0),
        "subject": _q34.get("subject", ""), "topic": _q34.get("topic", "")}, False)
    code, res = admin("/api/admin/question/update", {
        "bank_id": _b34["id"], "qid": _qid34,
        "question": {"text": _q34.get("text", "") + "（已改）",
                     "explain": "改过的解析", "topic": "自检考点",
                     "chapter": "第1章 自检"}})
    _upd = res.get("question") or {}
    check("后台可修改单道题（错题本编辑用）",
          code == 200 and _upd.get("text", "").endswith("（已改）") and
          _upd.get("topic") == "自检考点", str(res)[:120])
    _wrong34 = next((w for w in (learning.ability(_b34["id"]).get("wrong") or [])
                     if w.get("qid") == _qid34), None)
    check("改题目会同步更新错题本里的题面",
          _wrong34 is not None and "已改" in (_wrong34.get("text") or ""))
    admin("/api/admin/question/update", {
        "bank_id": _b34["id"], "qid": _qid34,
        "question": {"text": _q34.get("text", ""),
                     "explain": _q34.get("explain", ""),
                     "topic": _q34.get("topic", ""),
                     "chapter": _q34.get("chapter", "")}})

    code, _raw_fb = call("/api/feedback", {"id": _qid34, "text": "测试题",
                                            "note": "答案好像不对"})
    res = _maybe_json(_raw_fb)
    check("答题页可提交题目异议反馈", code == 200 and res.get("ok") is True,
          str(res)[:120])
    code, res = admin("/api/admin/feedback")
    _fb = res.get("items") or []
    check("后台能看到题目反馈（含学生/题目/说明）",
          code == 200 and any(f.get("note") == "答案好像不对" for f in _fb) and
          any(f.get("qid") == _qid34 for f in _fb))
    _fid = next((f["id"] for f in _fb if f.get("note") == "答案好像不对"), "")
    code, res = admin("/api/admin/feedback/resolve", {"id": _fid, "status": "done"})
    check("反馈可标记已处理",
          code == 200 and any(f.get("id") == _fid and f.get("status") == "done"
                              for f in res.get("items") or []))
    admin("/api/admin/feedback/delete", {"id": _fid})
    # 3.40.0：不写说明也能一键反馈
    code, _raw_fb2 = call("/api/feedback", {"id": _qid34, "text": "无说明测试"})
    _res2 = _maybe_json(_raw_fb2)
    code2, _fb2 = admin("/api/admin/feedback")
    _empty = next((f for f in (_fb2.get("items") or [])
                   if f.get("text") == "无说明测试"), None)
    check("学生反馈不写说明也能提交，后台能看到", code == 200 and _res2.get("ok") is True and
          _empty is not None and (_empty.get("note") or "") == "",
          str(_res2)[:80])
    if _empty:
        admin("/api/admin/feedback/delete", {"id": _empty["id"]})
    # 3.42.0：反馈按管理对象过滤
    _fb_a = feedback.add(mac="", bank_id="bank_fb_a", qid="q", text="A题", note="")
    _fb_b = feedback.add(mac="", bank_id="bank_fb_b", qid="q", text="B题", note="")
    _only_a = feedback.listing(bank="bank_fb_a")
    check("题目反馈按管理对象过滤（3.42.0）",
          bool(_only_a) and all(x.get("bank_id") == "bank_fb_a" for x in _only_a) and
          any(x.get("id") == _fb_a["id"] for x in _only_a) and
          all(x.get("id") != _fb_b["id"] for x in _only_a))
    code, res = admin("/api/admin/feedback?bank=bank_fb_a")
    check("后台反馈接口支持按管理对象查询",
          code == 200 and bool(res.get("items")) and
          all(f.get("bank_id") == "bank_fb_a" for f in res.get("items") or []))
    feedback.delete(_fb_a["id"])
    feedback.delete(_fb_b["id"])

    # 3.50.9：学生反馈 → AI 审核 → 答案有误删题 / 重复反馈不再调 AI
    _old_qa_path, _old_fb_path = qa_audit.PATH, feedback.PATH
    _old_forget = learning.forget_question
    _qa_dir = tempfile.mkdtemp(prefix="wg-qa-")
    qa_audit.PATH = os.path.join(_qa_dir, "qa_audit.json")
    feedback.PATH = os.path.join(_qa_dir, "feedback.json")
    try:
        _qa_qs = [
            {"id": "qa_bad", "type": "single", "text": "1+1=?", "options": ["1", "2"],
             "answer": 0, "explain": "", "stage": "小学", "subject": "数学", "star": 1},
            {"id": "qa_ok", "type": "single", "text": "2+2=?", "options": ["3", "4"],
             "answer": 1, "explain": "", "stage": "小学", "subject": "数学", "star": 1},
            {"id": "qa_nokey", "type": "single", "text": "3+3=?", "options": ["5", "6"],
             "answer": 1, "explain": "", "stage": "小学", "subject": "数学", "star": 1},
        ]

        class _QAStore:
            def __init__(self):
                self.bank_obj = {"id": "bank_qa",
                                 "questions": [dict(x) for x in _qa_qs]}
                self.deleted = []

            def bank(self, bid):
                return self.bank_obj if bid == "bank_qa" else None

            def delete_question(self, bid, qid):
                if any(q["id"] == qid for q in self.bank_obj["questions"]):
                    self.bank_obj["questions"] = [
                        q for q in self.bank_obj["questions"] if q["id"] != qid]
                    self.deleted.append(qid)
                    return True
                return False

        _st_qa = _QAStore()
        _calls = []

        def _fake_ai(q):
            _calls.append(q["id"])
            if q["id"] == "qa_bad":
                return {"answer_ok": False, "confidence": "high",
                        "analysis": "选项 B 才是正确答案。", "suggested_answer": "B",
                        "model": "fake", "provider": "fake"}
            return {"answer_ok": True, "confidence": "high",
                    "analysis": "答案与解析一致。", "suggested_answer": "",
                    "model": "fake", "provider": "fake"}

        learning.forget_question = lambda qid: None
        _fb_bad = feedback.add(mac="qa", bank_id="bank_qa", qid="qa_bad",
                               text="1+1=?", note="")
        _r1 = qa_review.review_feedback(_st_qa, _fb_bad["id"], analyzer=_fake_ai)
        _a1 = qa_audit.get("qa_bad") or {}
        check("AI 判定答案有误时自动删题并留分析（3.50.9）",
              _r1.get("ok") is True and _r1.get("deleted") is True and
              _st_qa.deleted == ["qa_bad"] and _a1.get("status") == "bad" and
              _a1.get("answer_ok") is False and
              "选项 B" in (_a1.get("analysis") or ""))
        _fb_dup = feedback.add(mac="qa", bank_id="bank_qa", qid="qa_bad",
                               text="1+1=?", note="")
        _r2 = qa_review.review_feedback(_st_qa, _fb_dup["id"], analyzer=_fake_ai)
        _a_dup = qa_audit.get("qa_bad") or {}
        check("同一道题重复反馈不再送 AI（3.50.9）",
              len(_calls) == 1 and _r2.get("cached") is True and
              _fb_dup["id"] in (_a_dup.get("feedback_ids") or []))
        _fb_ok = feedback.add(mac="qa", bank_id="bank_qa", qid="qa_ok",
                              text="2+2=?", note="")
        _r3 = qa_review.review_feedback(_st_qa, _fb_ok["id"], analyzer=_fake_ai)
        _a3 = qa_audit.get("qa_ok") or {}
        check("AI 判定答案正确时保留题目并保存分析（3.50.9）",
              _r3.get("ok") is True and _r3.get("deleted") is False and
              _a3.get("status") == "ok" and _a3.get("answer_ok") is True and
              "答案与解析一致" in (_a3.get("analysis") or ""))
        _fb_nokey = feedback.add(mac="qa", bank_id="bank_qa", qid="qa_nokey",
                                 text="3+3=?", note="")
        _r4 = qa_review.review_feedback(_st_qa, _fb_nokey["id"],
                                        cfg={"api_key": ""})
        _item4 = feedback.get(_fb_nokey["id"]) or {}
        check("没配 AI Key 时不缓存、提示去配置（3.50.9）",
              _r4.get("reason") == "no_key" and
              bool(_item4.get("analysis_error")))
        _old_chat = ai_bank._chat

        def _fake_chat(cfg, system, user, max_tokens=0, temperature=0):
            return ('{"answer_ok": true, "confidence": "low", '
                    '"analysis": "OK", "suggested_answer": ""}', 0.1)

        ai_bank._chat = _fake_chat
        try:
            _an = ai_bank.analyze_question(_qa_qs[1],
                                           {"api_key": "x", "model": "fake"})
            check("AI 审核结果能解析出结论与分析（3.50.9）",
                  _an.get("answer_ok") is True and _an.get("analysis") == "OK")
        finally:
            ai_bank._chat = _old_chat
    finally:
        qa_audit.PATH = _old_qa_path
        feedback.PATH = _old_fb_path
        learning.forget_question = _old_forget

    code, _raw = call("/api/feedback", {"id": "no_such_qid_qa",
                                        "text": "AI 审核测试"})
    _resp = _maybe_json(_raw)
    check("反馈提交后会标记送 AI 审核（3.50.9）",
          code == 200 and _resp.get("ok") is True and
          _resp.get("analyzing") is True, str(_resp)[:80])
    code, res = admin("/api/admin/feedback")
    _fb_item = next((x for x in res.get("items") or []
                     if x.get("text") == "AI 审核测试"), {})
    check("后台反馈列表带 AI 审核字段（3.50.9）",
          "audit" in _fb_item and "q_exists" in _fb_item)
    if _fb_item.get("id"):
        admin("/api/admin/feedback/delete", {"id": _fb_item["id"]})

    # 3.36.0：错题分析页（原因/学科/知识点/题型）
    _old_l3 = learning.PATH
    try:
        learning.PATH = os.path.join(tempfile.mkdtemp(prefix="wg-mk-"),
                                     "learning.json")
        if os.path.exists(learning.PATH):
            os.remove(learning.PATH)
        _mkq1 = {"id": "mkq1", "text": "1+1=?", "type": "single",
                 "options": ["2", "3"], "answer": 0, "subject": "数学",
                 "topic": "加法", "chapter": "第1章 加法", "star": 1}
        _mkq2 = {"id": "mkq2", "text": "英语题", "type": "judge",
                 "options": ["正确", "错误"], "answer": 0, "subject": "英语",
                 "topic": "时态", "star": 2}
        learning.record_answer("bank_mk", _mkq1, False)
        learning.record_answer("bank_mk", _mkq1, False)
        learning.record_answer("bank_mk", _mkq2, False)
        import mistakes as _mk
        _an = _mk.analyze({"id": "bank_mk", "name": "错题分析库",
                           "questions": [_mkq1, _mkq2]})
        check("错题分析：汇总 / 学科 / 知识点 / 原因",
              _an["summary"]["total"] == 2 and _an["summary"]["high_freq"] == 1 and
              any(x["subject"] == "数学" for x in _an["subjects"]) and
              any(x["topic"] == "加法" and x["wrong_count"] == 2 for x in _an["topics"]) and
              any("「加法」" in c for c in _an["causes"]) and
              _an["wrong"][0]["qid"] == "mkq1")
    finally:
        learning.PATH = _old_l3

    code, res = admin("/api/admin/mistakes?bank=" + _lb)
    check("后台错题分析接口返回汇总与建议",
          code == 200 and res.get("ok") is True and
          isinstance(res.get("summary"), dict) and
          isinstance(res.get("causes"), list))
    code, raw_mk = call("/api/mistakes")
    _pub = _maybe_json(raw_mk)
    check("学生端错题本接口可用（设备不在清单时如实说明）",
          code == 200 and ("ok" in _pub) and
          (_pub.get("ok") is True or _pub.get("reason") == "not_managed"))
    code, raw_mkpage = call("/mistakes")
    check("学生端「我的错题本」页面可访问",
          code == 200 and "我的错题本" in raw_mkpage and "/api/mistakes" in raw_mkpage)

    code, res = admin("/api/admin/learning/clear", {"bank_id": _lb})
    check("清空指定题库（人）学情接口可用",
          code == 200 and res.get("ok") is True)

    # 3.19.0：错题本下载（CSV / JSON）
    import admin_api as _api_mod
    _unit = [{"type": "judge", "text": "1+1=2", "options": ["正确", "错误"],
              "answer": 0, "count": 2, "last_wrong": 1700000000, "due_at": 0,
              "status": "待安排", "subject": "数学", "topic": "加减法",
              "explain": "对", "qid": "x1"}]
    _csv_unit = _api_mod.mistakes_csv(_unit, "测试库")
    check("错题 CSV 含表头/答案/解析且带 BOM",
          _csv_unit.startswith("\ufeff") and "题干" in _csv_unit and
          "1+1=2" in _csv_unit and "正确" in _csv_unit and "测试库" in _csv_unit)

    learning.record_answer("bank_csv_test", {
        "id": "csvq1", "text": "错题本导出 2+3=?", "type": "single",
        "options": ["4", "5", "6"], "answer": 1, "explain": "2+3=5",
        "subject": "数学", "topic": "加减法", "star": 1}, False)
    code, raw_csv = call("/api/admin/learning/wrong?bank=bank_csv_test",
                         opener=_opener)
    check("错题本可下载为 CSV（Excel 直接打开）",
          code == 200 and raw_csv.startswith("\ufeff") and
          "错题本导出 2+3=?" in raw_csv and "题目ID" in raw_csv and
          "csvq1" in raw_csv, "HTTP %s" % code)
    code, raw_json = call(
        "/api/admin/learning/wrong?bank=bank_csv_test&format=json",
        opener=_opener)
    try:
        _j = json.loads(raw_json)
    except ValueError:
        _j = {}
    check("错题本可下载为 JSON 原始明细",
          code == 200 and len(_j.get("wrong") or []) == 1 and
          (_j.get("wrong") or [{}])[0].get("qid") == "csvq1")
    learning.clear("bank_csv_test")
    code, res = admin("/api/admin/learning/clear", {})
    check("清空学情缺少 MAC 被拒绝", code == 400)

    # ---- 3.10.0 自动补题接口：每个题库一套规则（全程离线，不联网、不消耗 Key）----
    st_banks = cur_state.get("banks") or []
    if len(st_banks) < 2:            # 只有一套题库时临时造一套，验证完由还原清理
        seed_q = dict((st_banks[0].get("questions") or [{}])[0])
        seed_q["id"] = "junior_seed"
        code, res = admin("/api/admin/bank",
                          {"name": "自检第二题库", "questions": [seed_q]})
        junior_bank_id = (res.get("bank") or {}).get("id", "")
    else:
        junior_bank_id = st_banks[1]["id"]

    code, res = admin("/api/admin/auto-bank")
    ab_status = res.get("status") or {}
    check("自动出题接口返回规则列表/状态/题库/选项",
          code == 200 and res.get("ok") is True and
          all(k in res for k in ("rules", "status", "banks", "options")) and
          bool((res.get("options") or {}).get("stages")))
    check("状态卡按题库分行：每个题库都有未做过/阈值/下次触发",
          isinstance(ab_status.get("banks"), list) and
          len(ab_status["banks"]) >= 2 and
          all(all(k in row for k in
                  ("bank_id", "bank_name", "fresh", "threshold", "next_text",
                   "state_text", "subjects", "auto_questions", "configured"))
              for row in ab_status["banks"]))
    check("状态卡含合并运行记录与 Key 状态",
          isinstance(ab_status.get("runs"), list) and "has_key" in ab_status)
    code, res = admin("/api/admin/auto-bank", {"threshold": 2})
    check("非法触发阈值被后台拒绝",
          code == 400 and "阈值" in (res.get("detail") or ""))

    code, before = admin("/api/admin/state")
    bank_before = next((b for b in before.get("banks", [])
                        if b["id"] == ai_bank_id), {})
    manual_before = len([q for q in bank_before.get("questions", [])
                         if not str(q.get("source") or "").startswith("auto-")])

    code, res = admin("/api/admin/auto-bank", {
        "enabled": False, "threshold": 30, "cooldown_minutes": 5,
        "count": 3, "mode": "offline", "max_auto": 5,
        "bank_id": ai_bank_id, "stage": "小学", "grade": "四年级",
        "subjects": ["数学", "英语"], "topics": "",
        "mix": {"single": 1, "multi": 1, "judge": 1},
    })
    p_rule = next((r for r in res.get("rules") or []
                   if r["bank_id"] == ai_bank_id), {})
    check("保存小学库的自动出题规则（保持关闭，避免自检期间被触发）",
          code == 200 and p_rule.get("count") == 3 and
          p_rule.get("max_auto") == 5 and p_rule.get("enabled") is False)
    check("自动出题科目多选可保存并回读",
          p_rule.get("subjects") == ["数学", "英语"],
          str(p_rule.get("subjects")))

    code, res = admin("/api/admin/auto-bank", {
        "enabled": False, "threshold": 20, "cooldown_minutes": 10,
        "count": 5, "mode": "offline", "max_auto": 10,
        "bank_id": junior_bank_id, "stage": "初中", "grade": "八年级",
        "subjects": ["物理", "英语"], "topics": "浮力",
    })
    j_rule = next((r for r in res.get("rules") or []
                   if r["bank_id"] == junior_bank_id), {})
    p_rule2 = next((r for r in res.get("rules") or []
                    if r["bank_id"] == ai_bank_id), {})
    check("初中库可以保存另一套不同的要求（阈值/学段/科目/知识点）",
          code == 200 and j_rule.get("threshold") == 20 and
          j_rule.get("stage") == "初中" and j_rule.get("grade") == "八年级" and
          j_rule.get("subjects") == ["物理", "英语"] and
          j_rule.get("topics") == "浮力")
    check("保存初中库规则不影响小学库已存的规则",
          p_rule2.get("count") == 3 and p_rule2.get("threshold") == 30 and
          p_rule2.get("subjects") == ["数学", "英语"])
    code, res = admin("/api/admin/auto-bank")
    rows = {r["bank_id"]: r for r in (res.get("status") or {}).get("banks") or []}
    check("状态表里两库各自的阈值/科目一目了然",
          rows.get(junior_bank_id, {}).get("threshold") == 20 and
          rows.get(ai_bank_id, {}).get("threshold") == 30 and
          rows.get(junior_bank_id, {}).get("subjects") == ["物理", "英语"])

    added_total, run_ok = 0, True
    for _i in range(3):
        code, res = admin("/api/admin/auto-bank/run", {"bank_id": ai_bank_id})
        run = res.get("run") or {}
        run_ok = run_ok and code == 200 and bool(run.get("ok"))
        added_total += int(run.get("added") or 0)
    check("立即试跑自动生成并直接入库，无需人工勾选题",
          run_ok and added_total >= 3, "累计入库 %s 道" % added_total)

    code, after = admin("/api/admin/state")
    bank_after = next((b for b in after.get("banks", [])
                       if b["id"] == ai_bank_id), {})
    qs_after = bank_after.get("questions", [])
    autos = [q for q in qs_after
             if str(q.get("source") or "").startswith("auto-")]
    manual_after = len(qs_after) - len(autos)
    check("自动题带来源标记且不超过上限",
          0 < len(autos) <= 5, "%s 道自动题" % len(autos))
    check("淘汰自动题不会动内置题 / 手动入库的题",
          manual_after == manual_before,
          "人工题 %s → %s" % (manual_before, manual_after))

    code, res = admin("/api/admin/auto-bank")
    ab_runs = (res.get("status") or {}).get("runs") or []
    check("每次执行都留下可追溯的运行记录（含所属题库）",
          len(ab_runs) >= 3 and
          all(r.get("reason") == "manual" and r.get("at_text") and
              r.get("bank_name") and "added" in r for r in ab_runs[:3]),
          "%s 条" % len(ab_runs))
    check("合并运行记录最多保留 30 条", len(ab_runs) <= 30)
    code, res = admin("/api/admin/auto-bank/clear", {})
    check("可清空运行记录", code == 200 and
          ((res.get("status") or {}).get("runs") == []))
    code, res = admin("/api/admin/auto-bank/remove",
                      {"bank_id": junior_bank_id})
    check("删除初中库规则后只剩小学库一条",
          code == 200 and [r["bank_id"] for r in res.get("rules") or []] ==
          [ai_bank_id])
    code, res = admin("/api/admin/auto-bank/run", {"bank_id": junior_bank_id})
    check("规则已删除的题库试跑被明确提示先保存",
          code == 409 and "保存" in (res.get("detail") or ""),
          (res.get("detail") or "")[:40])
    # 自检结束前明确关闭，避免残留一个开启的规则
    admin("/api/admin/auto-bank", {"enabled": False, "bank_id": ai_bank_id})

    # ---- 3.49.0 时间储蓄：答题存入 / 消费释放 / 家长奖励 ----
    _sav_real_path = savings.PATH
    _sav_tmp = tempfile.mkdtemp(prefix="wg-savings-")
    savings.PATH = os.path.join(_sav_tmp, "savings.json")
    try:
        _s1 = savings.credit("bank_unit", 20, reason="答对 2 题")
        check("储蓄单元：存入按分钟累加",
              _s1.get("ok") is True and _s1.get("minutes") == 20,
              str(_s1.get("minutes")))
        _s2 = savings.credit("bank_unit", 20, reason="答对 2 题", cap=30)
        check("储蓄单元：每日上限只补剩下的额度",
              _s2.get("added") == 10 and _s2.get("minutes") == 30 and
              _s2.get("clamped") is True, str(_s2.get("added")))
        _s3 = savings.credit("bank_unit", 5, reason="再答一轮", cap=30)
        check("储蓄单元：额度用完后再存被拒",
              _s3.get("ok") is False and _s3.get("reason") == "daily_cap")
        _s4 = savings.debit("bank_unit", 12, reason="释放 12 分钟")
        check("储蓄单元：释放扣减余额",
              _s4.get("ok") is True and _s4.get("minutes") == 18,
              str(_s4.get("minutes")))
        _s5 = savings.debit("bank_unit", 999, reason="超支")
        check("储蓄单元：余额不足时拒绝释放",
              _s5.get("ok") is False and _s5.get("reason") == "insufficient" and
              _s5.get("minutes") == 18)
        _s6 = savings.credit("bank_unit", 15, kind="reward", reason="做家务",
                             count_toward_day=False)
        check("储蓄单元：家长奖励不占孩子的每日额度",
              _s6.get("ok") is True and _s6.get("minutes") == 33 and
              _s6.get("earned_today") == 30, str(_s6.get("earned_today")))
        check("储蓄单元：明细按时间倒序（新的在前）",
              [e.get("kind") for e in (_s6.get("ledger") or [])[:3]] ==
              ["reward", "release", "quiz"],
              str([e.get("kind") for e in (_s6.get("ledger") or [])[:3]]))
        savings.drop_bank("bank_unit")
        check("储蓄单元：删除学生清掉其余额",
              savings.state_of("bank_unit")["minutes"] == 0)
        check("储蓄单元：非法分钟数被拒绝",
              savings.credit("bank_unit", 0).get("ok") is False and
              savings.debit("bank_unit", -5).get("ok") is False)
        savings.credit("bank_unit", 33, kind="reward", reason="导出测试",
                       count_toward_day=False)
        _bak = savings.export_all()
        savings.drop_bank("bank_unit")
        _imp = savings.import_all(_bak)
        check("储蓄单元：随整份备份导出/导入不丢余额（3.50.1）",
              savings.state_of("bank_unit")["minutes"] == 33 and
              _imp.get("banks") == 1,
              str(savings.state_of("bank_unit")["minutes"]))
        savings.remember_reward("做家务", 10)
        savings.remember_reward("倒垃圾", 10)
        _ps = savings.remember_reward("做家务", 15)
        check("奖励行为记成下拉选项、重复的合并次数（3.50.2）",
              len(_ps) == 2 and _ps[0].get("reason") == "做家务" and
              _ps[0].get("minutes") == 15 and _ps[0].get("count") == 2,
              str([(p.get("reason"), p.get("minutes"), p.get("count"))
                   for p in _ps]))
        check("奖励选项也随整份备份导出（3.50.2）",
              any(p.get("reason") == "做家务"
                  for p in (savings.export_all().get("presets") or [])))
        _pn = savings.remember_reward("扣时间", -10)
        check("储蓄单元：负数奖惩也记成下拉选项（3.50.3）",
              any(p.get("reason") == "扣时间" and p.get("minutes") == -10
                  for p in _pn))
        _ev = savings.log("day", bank_id="bank_unit")
        check("储蓄单元：时间记录按天汇总获得/扣除（3.50.3）",
              len(_ev["buckets"]) == 30 and _ev["totals"]["earned"] >= 30 and
              bool(_ev["records"]),
              str(_ev["totals"]))
        with open(savings.PATH, "w", encoding="utf-8") as _f:
            json.dump({"banks": {"bank_old": {
                "minutes": 10, "day": "", "earned_today": 0, "spent_today": 0,
                "ledger": [{"at": int(time.time()), "minutes": 10,
                            "kind": "reward", "reason": "旧奖励",
                            "by": "家长"}]}}}, _f, ensure_ascii=False)
        _oldlog = savings.log("day")
        check("老账本自动补成时间记录（3.50.4）",
              any(r.get("reason") == "旧奖励" for r in _oldlog["records"]) and
              _oldlog["totals"]["earned"] == 10, str(_oldlog["totals"]))
    finally:
        savings.PATH = _sav_real_path
        shutil.rmtree(_sav_tmp, ignore_errors=True)
        try:
            savings.drop_bank("bank_unit")
        except Exception:
            pass

    # 用自检题库跑一遍完整闭环（先把它恢复成已知档位：1 题 = 30 分钟）
    code, res = admin("/api/admin/bank",
                      dict(TEST_BANK, id=test_bank.get("id")))
    check("储蓄测试前重置自检题库", code == 200)
    admin("/api/admin/bank/assign",
          {"mac": mac, "bank_id": test_bank.get("id", "")})
    code, res = admin("/api/admin/settings", {"settings": {
        "savings_mode": "savings", "daily_cap_minutes": 0}})
    check("后台可切换「答题所得先进时间储蓄」",
          code == 200 and (res.get("settings") or {}).get("savings_mode") == "savings")
    code, res = admin("/api/admin/settings", {"settings": {"savings_mode": "乱填"}})
    check("非法答题所得去向被拒绝", code == 400)

    admin("/api/admin/unlock", {})
    savings.drop_bank(test_bank.get("id", ""))
    admin("/api/admin/device/wan", {"mac": mac, "wan": False})
    code, info = admin("/api/quiz")
    check("储蓄模式下发到答题页（余额 0）",
          info.get("savings_mode") == "savings" and info.get("savings_minutes") == 0,
          str(info.get("savings_minutes")))

    _right = answers_of(test_bank.get("id", ""))
    code, rnd = start(0)
    last = play(rnd, _right)
    check("答对后先存进时间储蓄，不直接放行",
          last.get("saved") is True and last.get("saved_minutes") == 30 and
          not last.get("expire_at"),
          str({k: last.get(k) for k in ("saved", "saved_minutes", "expire_at")}))
    code, info = admin("/api/quiz")
    check("答题页/接口读到可消费余额", info.get("savings_minutes") == 30,
          str(info.get("savings_minutes")))
    _tgt = next((t for t in info.get("targets") or []
                 if t.get("mac") == mac), {})
    check("受控设备列表带各自学生的储蓄余额",
          _tgt.get("savings_minutes") == 30, str(_tgt.get("savings_minutes")))

    code, res = admin("/api/savings/release", {"minutes": 10})
    check("消费 10 分钟：放行并扣减余额",
          code == 200 and res.get("ok") is True and res.get("minutes") == 10 and
          res.get("savings_minutes") == 20 and bool(res.get("expire_at")),
          str(res.get("savings_minutes")))
    code, res = admin("/api/savings/release", {"minutes": 10})
    check("设备在线时拒绝重复消费",
          code == 409 and res.get("reason") == "already", str(res.get("reason")))
    code, res = admin("/api/savings/release", {"minutes": 0})
    check("消费 0 分钟被拒绝", code == 400)

    code, res = admin("/api/admin/savings/reward",
                      {"bank": test_bank.get("id"), "minutes": 15,
                       "note": "做家务"})
    check("后台可自定义行为奖励并存入储蓄",
          code == 200 and (res.get("saved") or {}).get("minutes") == 35,
          str((res.get("saved") or {}).get("minutes")))
    code, res = admin("/api/admin/savings/reward",
                      {"bank": test_bank.get("id"), "minutes": 5, "note": ""})
    check("奖励必须写原因", code == 400)
    code, res = admin("/api/admin/savings/reward",
                      {"bank": "bank_不存在", "minutes": 5, "note": "x"})
    check("给不存在的学生奖励被拒绝", code == 400)

    code, home = admin("/api/admin/home")
    _row = next((s for s in home.get("students") or []
                 if s.get("bank") == test_bank.get("id")), None)
    check("后台首页按学生列出余额与设备",
          code == 200 and bool(_row) and _row.get("savings_minutes") == 35 and
          bool(_row.get("devices")),
          str(_row and _row.get("savings_minutes")))
    check("后台首页带奖励明细",
          any(e.get("kind") == "reward" for e in (_row or {}).get("ledger") or []))
    _dev = ((_row or {}).get("devices") or [{}])[0]
    check("首页设备带当前状态与到期时间（3.50.6）",
          "state" in _dev and "expire_at" in _dev and
          "remaining_minutes" in _dev and _dev.get("state") == "online" and
          (_dev.get("expire_at") or 0) > 0,
          str({k: _dev.get(k) for k in ("state", "remaining_minutes", "expire_at")}))
    check("奖励后自动记住行为，首页下拉能选到（3.50.2）",
          any(p.get("reason") == "做家务"
              for p in (home.get("reward_presets") or [])))
    code, res = admin("/api/savings/release", {"minutes": 999})
    check("释放超过余额被拒绝",
          code == 409 and res.get("reason") == "insufficient" and
          res.get("savings_minutes") == 35, str(res.get("detail"))[:40])

    # 3.50.1：并发消费必须串行，不能「少扣多放」
    admin("/api/admin/device/wan", {"mac": mac, "wan": False})
    _bid = test_bank.get("id", "")
    _before = savings.state_of(_bid)["minutes"]
    _race = {}

    def _race_release(key, minutes):
        _race[key] = admin("/api/savings/release", {"minutes": minutes},
                           ip=IP_MAIN)

    _t1 = threading.Thread(target=_race_release, args=("a", 1))
    _t2 = threading.Thread(target=_race_release, args=("b", _before))
    _t1.start()
    _t2.start()
    _t1.join()
    _t2.join()
    _ok = [r for r in _race.values()
           if r[0] == 200 and (r[1] or {}).get("ok")]
    _ok_min = sum((r[1] or {}).get("minutes") or 0 for r in _ok)
    _after = savings.state_of(_bid)["minutes"]
    check("并发消费只成功一次，不会少扣多放（3.50.1）",
          len(_ok) == 1 and _before - _after == _ok_min,
          "扣减 %s / 成功放行 %s / 成功次数 %s"
          % (_before - _after, _ok_min, len(_ok)))
    admin("/api/admin/device/wan", {"mac": mac, "wan": False})

    # 3.50.1：孩子不能消费别的同学名下的设备
    _other_ip = "10.%d.21.99" % SEED
    _oh = hashlib.md5(_other_ip.encode("utf-8")).hexdigest()
    _other_mac = "02:%s:%s:%s:%s:%s" % (_oh[0:2], _oh[2:4], _oh[4:6],
                                        _oh[6:8], _oh[8:10])
    code, res = admin("/api/admin/bank", {
        "name": "跨库消费自检", "tiers": [{"questions": 1, "minutes": 10}],
        "devices": [_other_mac],
        "questions": [{"type": "single", "text": "跨库自检 1+1=?",
                       "options": ["1", "2"], "answer": 1, "explain": "",
                       "stage": "小学", "subject": "数学", "star": 1}]})
    _other_bid = (res.get("bank") or {}).get("id") or ""
    code, res = admin("/api/savings/release",
                      {"minutes": 1, "target": _other_mac}, ip=IP_MAIN)
    check("不能消费别的学生的储蓄（3.50.1）",
          code == 403 and res.get("reason") == "other_student",
          str(res.get("detail"))[:40])
    if _other_bid:
        admin("/api/admin/bank/delete", {"id": _other_bid})

    # 3.50.3：负数 = 扣除时间；余额不够时扣到 0 为止
    admin("/api/admin/savings/reward", {
        "bank": test_bank.get("id"), "minutes": 50, "note": "自检补余额"})
    _bal = savings.state_of(test_bank.get("id", ""))["minutes"]
    check("负数奖惩测试前先补 50 分钟余额", _bal >= 50, str(_bal))
    code, res = admin("/api/admin/savings/reward", {
        "bank": test_bank.get("id"), "minutes": -5, "note": "超时未关机"})
    check("负分钟数=扣除时间（3.50.3）",
          code == 200 and res.get("action") == "deduct" and
          res.get("amount") == 5 and res.get("balance") == _bal - 5,
          str({k: res.get(k) for k in ("action", "amount", "balance")}))
    check("扣时间的负原因也进「最近奖惩」下拉（3.50.3）",
          any(p.get("reason") == "超时未关机" and p.get("minutes") == -5
              for p in (res.get("reward_presets") or [])))
    code, res = admin("/api/admin/savings/reward", {
        "bank": test_bank.get("id"), "minutes": -1440, "note": "全部扣掉"})
    check("扣到余额 0 为止（不会扣成负数）（3.50.3）",
          code == 200 and res.get("action") == "deduct" and
          res.get("amount") == _bal - 5 and res.get("balance") == 0,
          str({k: res.get(k) for k in ("amount", "balance")}))
    code, res = admin("/api/admin/savings/log?period=day&bank=" +
                      test_bank.get("id", ""))
    _kinds = {e.get("kind") for e in res.get("records") or []}
    check("时间记录接口返回天/周/月汇总与明细（3.50.3）",
          code == 200 and res.get("ok") is True and
          len(res.get("buckets") or []) == 30 and
          "punish" in _kinds and "reward" in _kinds and
          (res.get("totals") or {}).get("spent", 0) >= 5,
          str({k: res.get(k) for k in ("period", "totals", "total_events")}))
    code, res = admin("/api/admin/savings/log?period=month")
    check("时间记录支持每月维度（3.50.3）",
          code == 200 and len(res.get("buckets") or []) == 12 and
          len(res.get("banks") or []) >= 1)

    # 切回 direct：保持原来的「答对直接放行」
    admin("/api/admin/unlock", {})
    admin("/api/admin/settings", {"settings": {"savings_mode": "direct"}})
    admin("/api/admin/device/wan", {"mac": mac, "wan": False})
    code, rnd = start(0)
    last = play(rnd, _right)
    check("切回直接放行模式后答对立刻放行",
          last.get("all_correct") is True and not last.get("saved") and
          bool(last.get("expire_at")), str(last.get("expire_at")))
    savings.drop_bank(test_bank.get("id", ""))

    # ---- 3.51.0：答题用时 + 答对 3 次不再出题 ----
    _tm_ip = "10.%d.21.77" % SEED
    _tmh = hashlib.md5(_tm_ip.encode("utf-8")).hexdigest()
    _tm_mac = "02:%s:%s:%s:%s:%s" % (_tmh[0:2], _tmh[2:4], _tmh[4:6],
                                     _tmh[6:8], _tmh[8:10])
    _tm_defs = [
        {"type": "single", "text": "用时自检 1+1=?", "options": ["2", "3"],
         "answer": 0, "explain": "", "stage": "小学", "subject": "数学", "star": 1},
        {"type": "single", "text": "用时自检 2+2=?", "options": ["4", "5"],
         "answer": 0, "explain": "", "stage": "小学", "subject": "数学", "star": 1},
        {"type": "single", "text": "用时自检 3+3=?", "options": ["6", "7"],
         "answer": 0, "explain": "", "stage": "小学", "subject": "数学", "star": 1},
        {"type": "single", "text": "用时自检 4+4=?", "options": ["8", "9"],
         "answer": 0, "explain": "", "stage": "小学", "subject": "数学", "star": 1},
    ]
    code, res = admin("/api/admin/bank", {
        "name": "用时与掌握自检", "tiers": [{"questions": 1, "minutes": 10}],
        "devices": [_tm_mac], "questions": _tm_defs})
    _tm_id = (res.get("bank") or {}).get("id", "")
    _tm_qs = (res.get("bank") or {}).get("questions") or []
    _tm_ans = {q["id"]: q["answer"] for q in _tm_qs}
    check("用时/掌握自检题库创建", code == 200 and len(_tm_qs) == 4)
    code, rnd = start(0, target=_tm_mac)
    _tq = rnd.get("question") or {}
    _ta = _tm_ans.get(_tq.get("id"), 0)
    code, fb1 = admin("/api/answer", {
        "id": _tq.get("id"),
        "choices": _ta if isinstance(_ta, list) else [_ta],
        "elapsed_ms": 1500}, ip=IP_MAIN)
    check("提交答案时带上用时（3.51.0）", code == 200 and fb1.get("ok") is True,
          str(code))
    code, _ld = admin("/api/admin/learning?bank=" + _tm_id)
    _detail = (_ld or {}).get("detail") or {}
    check("学情接口记录平均答题用时（3.51.0）",
          abs(float(_detail.get("avg_secs") or 0) - 1.5) < 0.01,
          str(_detail.get("avg_secs")))
    code, _qs = admin("/api/admin/question/stats?bank=" + _tm_id)
    _st = ((_qs or {}).get("stats") or {}).get(_tq.get("id")) or {}
    check("题目统计记录平均用时（3.51.0）",
          abs(float(_st.get("avg_secs") or 0) - 1.5) < 0.01 and
          _st.get("time_n") == 1, str(_st.get("avg_secs")))
    # 3.51.1：连续答对 2 次 = 已掌握；答错清零重算
    _mid = _tm_qs[0]["id"]
    learning.record_answer(_tm_id, _tm_qs[0], False, secs=2.0)
    learning.record_answer(_tm_id, _tm_qs[0], True, secs=2.0)
    code, _qs = admin("/api/admin/question/stats?bank=" + _tm_id)
    _st2 = ((_qs or {}).get("stats") or {}).get(_mid) or {}
    check("连续答对 1 次还不算掌握（3.51.1）",
          _st2.get("mastered") is False and _st2.get("streak") == 1,
          str(_st2.get("streak")))
    learning.record_answer(_tm_id, _tm_qs[0], True, secs=2.0)
    code, _qs = admin("/api/admin/question/stats?bank=" + _tm_id)
    _st2 = ((_qs or {}).get("stats") or {}).get(_mid) or {}
    check("连续答对 2 次标记已掌握（3.51.1）",
          _st2.get("mastered") is True and _st2.get("streak") == 2,
          str(_st2.get("streak")))
    learning.record_answer(_tm_id, _tm_qs[0], False, secs=2.0)
    code, _qs = admin("/api/admin/question/stats?bank=" + _tm_id)
    _st3 = ((_qs or {}).get("stats") or {}).get(_mid) or {}
    check("答错一次连续答对清零、不再算掌握（3.51.1）",
          _st3.get("mastered") is False and _st3.get("streak") == 0,
          str(_st3.get("streak")))
    learning.record_answer(_tm_id, _tm_qs[0], True, secs=2.0)
    learning.record_answer(_tm_id, _tm_qs[0], True, secs=2.0)
    _seen = []
    for _k in range(3):
        code, rnd = start(0, target=_tm_mac)
        _seen.append((rnd.get("question") or {}).get("id"))
    check("已掌握的题目不再进入正常组卷（3.51.1）",
          all(x and x != _mid for x in _seen), str(_seen))
    # 未掌握的题不够时，才用已掌握的题兜底
    for _q in _tm_qs:
        learning.record_answer(_tm_id, _q, True, secs=1.0)
        learning.record_answer(_tm_id, _q, True, secs=1.0)
    code, rnd = start(0, target=_tm_mac)
    check("未掌握的不够时已掌握题兜底（3.51.1）",
          code == 200 and (rnd.get("question") or {}).get("id") in _tm_ans,
          str(code))
    admin("/api/admin/bank/delete", {"id": _tm_id})
    admin("/api/admin/learning/clear", {"bank_id": _tm_id})

    with open(os.path.join(BASE, "static", "admin.html"), encoding="utf-8") as _f:
        _adm_t = _f.read()
    check("后台题目列表展示平均用时与已掌握标记（3.51.1）",
          "平均用时 " in _adm_t and "已掌握 · 连续答对 " in _adm_t and
          "mastered_count" in _adm_t)
    check("学情页展示平均用时（3.51.1）",
          "平均用时<b>" in _adm_t and "已掌握<b>" in _adm_t)

    # 纯函数单测：record_answer 记时间和连续答对清零
    _old_ll = learning.PATH
    try:
        learning.PATH = os.path.join(tempfile.mkdtemp(prefix="wg-time-"),
                                     "learning.json")
        _uq = {"id": "q_tm", "text": "计时测试 1+1=?", "options": ["2", "3"],
               "answer": 0, "subject": "数学", "stage": "小学",
               "type": "single", "topic": "加法"}
        learning.record_answer("bank_t", _uq, True, secs=2.5)
        learning.record_answer("bank_t", _uq, True, secs=3.5)
        learning.record_answer("bank_t", _uq, False, secs=1.0)
        _us = learning.question_stats("bank_t").get("q_tm") or {}
        check("答题时间逐题记入历史并算平均（3.51.0）",
              _us.get("time_n") == 3 and
              abs((_us.get("avg_secs") or 0) - 2.3) < 0.05,
              str(_us.get("avg_secs")))
        check("答错后连续答对计数清零（3.51.1）",
              _us.get("streak") == 0 and _us.get("mastered") is False,
              str(_us.get("streak")))
        learning.record_answer("bank_t", _uq, True, secs=2.0)
        _us = learning.question_stats("bank_t").get("q_tm") or {}
        check("连续答对 1 次还不算掌握（unit，3.51.1）",
              _us.get("streak") == 1 and _us.get("mastered") is False)
        learning.record_answer("bank_t", _uq, True, secs=2.0)
        _us = learning.question_stats("bank_t").get("q_tm") or {}
        check("连续答对 2 次后掌握（unit，3.51.1）",
              _us.get("streak") == 2 and _us.get("mastered") is True)
        _uo = {"id": "q_other", "text": "另一题", "options": ["A", "B"],
               "answer": 0, "subject": "数学", "type": "single", "topic": "加法"}
        _picked = learning.pick_questions([_uq, _uo], "bank_t", 1)
        check("pick_questions 不再抽已掌握题（3.51.1）",
              len(_picked) == 1 and _picked[0]["id"] == "q_other",
              str([q.get("id") for q in _picked]))
        _picked2 = learning.pick_questions([_uq], "bank_t", 1)
        check("只剩已掌握题时可兜底出题（3.51.1）",
              len(_picked2) == 1 and _picked2[0]["id"] == "q_tm")
    finally:
        learning.PATH = _old_ll

    # ---- 3.51.3：永久「做过」记录 + AI 输出长度不够的根因修复 ----
    _old_ll3 = learning.PATH
    try:
        learning.PATH = os.path.join(tempfile.mkdtemp(prefix="wg-seen-"),
                                     "learning.json")
        _spool = [{"id": "qs%d" % i, "text": "看见测试 %d" % i,
                   "options": ["A", "B"], "answer": 0, "subject": "数学",
                   "type": "single", "topic": "加法"} for i in range(5)]
        for _q in _spool[:3]:
            learning.record_answer("bank_seen", _q, True, secs=1.0)
        _sd = learning._load()
        # 模拟 history 上限滚动：只剩最后 1 条
        _sd["learners"]["bank_seen"]["history"] = \
            _sd["learners"]["bank_seen"]["history"][-1:]
        learning._save(_sd)
        _doneset = learning.done_qids("bank_seen")
        check("history 滚出上限后，做过的题仍算做过（3.51.3）",
              {"qs0", "qs1", "qs2"} <= _doneset, str(sorted(_doneset))[:80])
        # 老学情文件里还没有 seen 字段时：done_qids 也要能从 history/错题本推出来
        with open(learning.PATH, "w", encoding="utf-8") as _f:
            json.dump({"learners": {"bank_legacy": {
                "history": [{"qid": "ql1", "ok": True, "ts": 1}],
                "wrong": [{"qid": "ql2"}]}}}, _f, ensure_ascii=False)
        check("旧学情还没有 seen 时 done_qids 从 history 推算（3.51.4）",
              {"ql1", "ql2"} <= learning.done_qids("bank_legacy"))
    finally:
        learning.PATH = _old_ll3

    _old_ai_load = ai_bank.load_config
    _old_ai_chat = ai_bank._chat
    try:
        _fakecfg = dict(ai_bank.DEFAULTS)
        _fakecfg.update({"api_key": "test-key", "model": "fake-model",
                         "provider": "deepseek"})
        ai_bank.load_config = lambda: dict(_fakecfg)
        _cap = {}

        def _fake_chat(cfg, system, user, max_tokens=3600, temperature=0.9):
            _cap["max_tokens"] = max_tokens
            return ('[{"type":"single","text":"截断测试 1+1=?","options":["2","3"],'
                    '"answer":0,"subject":"数学","explain":"","star":2}]', 0.1)

        ai_bank._chat = _fake_chat
        try:
            ai_bank.generate({"stage": "小学", "grade": "三年级",
                              "subject": "数学", "subjects": ["数学"],
                              "count": 30, "mode": "ai"})
        except Exception:
            pass
        check("30 道题 AI 生成给足 max_tokens（3.51.3）",
              _cap.get("max_tokens", 0) >= 8000, str(_cap.get("max_tokens")))
    finally:
        ai_bank.load_config = _old_ai_load
        ai_bank._chat = _old_ai_chat

    _old_urlopen = ai_bank.urllib.request.urlopen

    class _FakeTrunc:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"choices": [{
                "message": {"content": "x"}, "finish_reason": "length"}]}
            ).encode("utf-8")

    try:
        ai_bank.urllib.request.urlopen = lambda *a, **k: _FakeTrunc()
        _trunc_msg = ""
        try:
            ai_bank._chat({"api_key": "x", "base_url": "https://x/v1",
                           "model": "m", "timeout": 10}, "s", "u")
        except ai_bank.AIError as _e:
            _trunc_msg = str(_e)
        check("AI 输出被截断时报出明确原因（3.51.3）",
              "截断" in _trunc_msg, _trunc_msg[:40])
    finally:
        ai_bank.urllib.request.urlopen = _old_urlopen

    # ---- 3.51.5：离线模板出题移除 + 清理旧离线题 ----
    with open(os.path.join(BASE, "static", "admin.html"), encoding="utf-8") as _f:
        _adm_off = _f.read()
    with open(os.path.join(BASE, "ai_bank.py"), encoding="utf-8") as _f:
        _ai_src_off = _f.read()
    check("离线出题入口与自动降级已移除（3.51.5）",
          "ai-gen-offline" not in _adm_off and "auto-mode" not in _adm_off and
          "用离线模板生成" not in _adm_off and
          "自动改用离线模板" not in _adm_off and
          'cfg.get("auto_offline")' not in _ai_src_off and
          '"auto_offline"' not in _ai_src_off)

    code, _offres = admin("/api/admin/bank", {
        "name": "离线清理自检",
        "tiers": [{"questions": 1, "minutes": 10}],
        "devices": [],
        "questions": [
            {"type": "single", "text": "清理离线自检 1+1=?",
             "options": ["2", "3"], "answer": 0, "stage": "小学",
             "subject": "数学", "star": 1, "source": "offline"},
            {"type": "single", "text": "清理离线自检 2+2=?",
             "options": ["4", "5"], "answer": 0, "stage": "小学",
             "subject": "数学", "star": 1, "source": "auto-offline"},
            {"type": "single", "text": "清理离线自检 3+3=?",
             "options": ["6", "7"], "answer": 0, "stage": "小学",
             "subject": "数学", "star": 1, "source": "ai"},
        ]})
    _offbid = (_offres.get("bank") or {}).get("id", "")
    code, _cl = admin("/api/admin/question/cleanup-offline", {})
    check("清理旧离线模板题接口（3.51.5）",
          code == 200 and _cl.get("ok") is True and
          (_cl.get("by_bank") or {}).get("离线清理自检") == 2,
          str(_cl.get("by_bank")))
    code, _st_after = admin("/api/admin/state")
    _offbank = next((b for b in _st_after.get("banks") or []
                     if b.get("id") == _offbid), {})
    check("清理后只留下 AI 题（3.51.5）",
          len(_offbank.get("questions") or []) == 1 and
          (_offbank.get("questions") or [{}])[0].get("source") == "ai")
    if _offbid:
        admin("/api/admin/bank/delete", {"id": _offbid})

    # ---- 还原 ----
    code, res = admin("/api/admin/backup/import", {"data": orig_backup})
    check("备份整份还原", code == 200 and res.get("ok") is True,
          str(res.get("summary")))
    code, st = admin("/api/admin/state")
    check("题库数量已还原", len(st.get("banks", [])) == orig_banks,
          "%s 套" % len(st.get("banks", [])))
    check("每日上限已还原",
          st["settings"]["daily_cap_minutes"] == orig_cap)

    try:
        with open(grants_path, "w", encoding="utf-8") as f:
            json.dump(grants_before, f, ensure_ascii=False, indent=2)
    except OSError:
        pass

    admin("/api/admin/unlock", {})

    # ---- 设备答题时段：后台保存/读取/删除 + 答题入口拦截 ----
    # 用不存在的 MAC 且不给它任何放行记录，守护线程不会去动真实路由器
    sch_mac = "02:00:00:00:00:88"
    wday = time.localtime().tm_wday
    blocked_days = ["00:00-24:00"] * 7
    blocked_days[wday] = []                       # 今天整天不可答题
    first_bank_id = ((st.get("banks") or [{}])[0]).get("id", "")
    code, res = admin("/api/admin/bank/assign",
                      {"mac": sch_mac, "bank_id": first_bank_id})
    check("时段测试设备临时归属题库", code == 200, res.get("detail", ""))

    code, res = admin("/api/admin/schedule", {
        "mac": sch_mac,
        "schedule": {"enabled": True, "days": blocked_days},
    })
    check("保存按周时段规则", code == 200 and res.get("ok") is True,
          res.get("detail", ""))
    code, res = admin("/api/admin/schedules")
    sst = (res.get("status") or {}).get(sch_mac) or {}
    check("读取时段规则与当前状态",
          code == 200 and sch_mac in (res.get("schedules") or {}) and
          sst.get("limited") and not sst.get("allowed"),
          sst.get("next_label", ""))
    check("时段状态返回翻转时间供前端自动刷新", bool(sst.get("change_at")))
    code, res = start(0, target=sch_mac)
    check("时段外照样可以答题（3.50.0：时段只限制消费）",
          code == 200, res.get("detail", "")[:60])

    # 3.50.1：direct 模式（答对直接放行）禁止时段不能开始答题
    admin("/api/admin/settings", {"settings": {"savings_mode": "direct"}})
    code, res = start(0, target=sch_mac)
    check("direct 模式禁止时段不能开始答题（3.50.1）",
          code == 403 and res.get("reason") == "outside_schedule",
          str(res.get("detail"))[:50])
    admin("/api/admin/settings", {"settings": {"savings_mode": "savings"}})

    # 3.50.0：消费受时段限制
    code, res = admin("/api/admin/savings/reward",
                      {"bank": first_bank_id, "minutes": 30, "note": "自检时段"})
    check("时段测试前先给该学生存 30 分钟", code == 200 and
          (res.get("saved") or {}).get("minutes") == 30,
          str((res.get("saved") or {}).get("minutes")))
    code, res = admin("/api/savings/release",
                      {"minutes": 5, "target": sch_mac})
    check("时段外不能消费（答题不受影响）",
          code == 403 and res.get("reason") == "outside_schedule",
          str(res.get("detail"))[:50])
    check("时段外消费失败不影响储蓄余额",
          admin("/api/admin/home")[1].get("students") and
          next((x for x in admin("/api/admin/home")[1]["students"]
                if x["bank"] == first_bank_id), {}).get("savings_minutes") == 30)
    _code, _raw = call("/api/admin/export.json", opener=_opener)
    _backup_now = _maybe_json(_raw)
    _sav_bk = (_backup_now.get("savings") or {}).get("banks") or {}
    check("整份备份 JSON 带上时间储蓄（3.50.1）",
          isinstance(_backup_now.get("savings"), dict) and
          (_sav_bk.get(first_bank_id) or {}).get("minutes") == 30,
          str((_sav_bk.get(first_bank_id) or {}).get("minutes")))

    code, res = admin("/api/admin/schedule", {
        "mac": sch_mac,
        "schedule": {"enabled": True, "days": ["00:00-24:00"] * 7},
    })
    check("改为全天允许并保存", code == 200 and
          (res.get("status") or {}).get("allowed") is True)
    code, res = start(0, target=sch_mac)
    check("时段内可以开始答题", code == 200, "HTTP %s" % code)
    admin("/api/admin/device/wan", {"mac": sch_mac, "wan": False})
    code, res = admin("/api/savings/release",
                      {"minutes": 5, "target": sch_mac})
    check("时段内可以消费", code == 200 and res.get("ok") is True and
          res.get("minutes") == 5 and res.get("savings_minutes") == 25,
          str(res.get("savings_minutes")))

    # 时段快结束时消费：放行截到时段结束，只扣实际用到的分钟
    _now = time.localtime()
    _now_min = _now.tm_hour * 60 + _now.tm_min
    if _now_min < 1436:
        _s = max(0, _now_min - 10)
        _e = _now_min + 3
        _short = ["", "", "", "", "", "", ""]
        _short[_now.tm_wday] = "%02d:%02d-%02d:%02d" % (
            _s // 60, _s % 60, _e // 60, _e % 60)
        admin("/api/admin/device/wan", {"mac": sch_mac, "wan": False})
        code, res = admin("/api/admin/schedule", {
            "mac": sch_mac,
            "schedule": {"enabled": True, "days": _short},
        })
        check("可消费时段只留 3 分钟也能保存", code == 200)
        code, res = admin("/api/savings/release",
                          {"minutes": 25, "target": sch_mac})
        _granted = int(res.get("minutes") or 0)
        check("跨过时段结束的消费被截到时段结束",
              code == 200 and res.get("ok") is True and
              res.get("ends_hhmm") == "%02d:%02d" % (_e // 60, _e % 60) and
              0 < _granted <= 4,
              "granted=%s ends=%s" % (_granted, res.get("ends_hhmm")))
        check("只扣实际用到的分钟，其余留在储蓄里",
              res.get("savings_minutes") == 25 - _granted,
              str(res.get("savings_minutes")))

    # 3.17.0：免答题自由上网时段——后台保存后 status 里 free=True
    now_lt = time.localtime()
    today_win = "%02d:%02d-%02d:%02d" % (
        max(0, now_lt.tm_hour) % 24, 0 if now_lt.tm_hour == 23 else 0,
        0, 0)
    # 用一个「覆盖现在」的自由时段：今天 00:00-24:00 全免答题
    free_days = [""] * 7
    free_days[time.localtime().tm_wday] = "free:00:00-24:00"
    code, res = admin("/api/admin/schedule", {
        "mac": sch_mac, "schedule": {"enabled": True, "days": free_days},
    })
    check("后台可以保存免答题自由上网时段", code == 200 and
          res.get("ok") is True and
          "免答题" in ((res.get("status") or {}).get("summary") or ""),
          str(res.get("detail", ""))[:40])
    code, res = admin("/api/admin/schedules")
    sst2 = (res.get("status") or {}).get(sch_mac) or {}
    pub2 = srv.schedule_public(sst2) if sst2 else {}
    check("自由上网时段内 status.free=True 且 hint 说明无需答题",
          sst2.get("free") is True and "自由上网" in (pub2.get("hint") or ""),
          str({k: pub2.get(k) for k in ("free", "hint")})[:80])
    code, res = admin("/api/admin/schedule", {
        "mac": sch_mac, "schedule": {"enabled": True, "days": ["bad"]},
    })
    check("非法时间段被后台拒绝", code == 400, res.get("detail", "")[:40])
    code, res = admin("/api/admin/schedule",
                      {"mac": sch_mac, "schedule": None})
    check("删除时段规则", code == 200 and res.get("schedule") is None)
    code, res = admin("/api/admin/schedules")
    check("删除后规则不再存在", sch_mac not in (res.get("schedules") or {}))
    code, res = admin("/api/admin/schedule", {"mac": sch_mac})
    check("缺少规则内容时明确报错", code == 400)
    admin("/api/admin/bank/assign", {"mac": sch_mac, "bank_id": ""})

    # ---- 3.18.0 学情按题库（人）而不是设备 ----
    code, res = admin("/api/admin/learning")
    _lbanks = res.get("banks") or []
    check("学情列表按题库返回（不再按设备）",
          code == 200 and _lbanks and all(b.get("bank_id") for b in _lbanks),
          "%s 个题库" % len(_lbanks))
    code, res = admin("/api/admin/learning?bank=" + first_bank_id)
    check("学情明细按题库查询",
          code == 200 and isinstance(res.get("detail"), dict) and
          res["detail"].get("learner") == first_bank_id,
          str((res.get("detail") or {}).get("learner")))

    code, res = admin("/api/admin/logout", {})
    code2, res2 = admin("/api/admin/state")
    check("退出登录后会话失效", code == 200 and code2 == 401)

    # ---- 前端调用约定检查（防止再次把 options 当 data 传给 api()）----
    with open(os.path.join(BASE, "static", "admin.html"), encoding="utf-8") as f:
        admin_html = f.read()
    bad = re.search(r"api\(\s*['\"][^'\"]+['\"]\s*,\s*\{[^{}]*\b(?:method|body)\s*:",
                    admin_html, re.S)
    check("后台前端 api() 调用约定正确", bad is None,
          (bad.group(0)[:50].replace("\n", " ") if bad else ""))
    check("后台设备名旁有倒计时占位", "className = 'cd'" in admin_html and
          "data-mac" in admin_html)
    check("后台倒计时每秒刷新且到期自动更新",
          "setInterval(tickCountdowns, 1000)" in admin_html and
          "setTimeout(refreshDevices, 1500)" in admin_html)
    check("后台有按周时段设置弹窗与接口",
          "openSchedule" in admin_html and "/api/admin/schedule" in admin_html
          and "data-preset" in admin_html)
    check("后台设备页显示可消费/禁止消费状态",
          "sch-tag" in admin_html and "禁止消费" in admin_html and
          "schChangePending" in admin_html)
    with open(os.path.join(BASE, "static", "index.html"), encoding="utf-8") as f:
        index_html = f.read()
    check("答题页处理时段外提示并到点自动刷新",
          "outside_schedule" in index_html and
          "scheduleAutoRefresh" in index_html and
          "现在不在可消费时段" in index_html)

    # ---- 3.50.0 时段只限制消费 ----
    check("答题页不再按时段藏题目（3.50.0）",
          "现在不是答题时间" not in index_html and
          "现在不在可消费时段" in index_html and
          "答题不限时间" in index_html)
    check("答题页有可消费时段提示与跨时段结束的提醒弹窗",
          'id="sav-win"' in index_html and "function winStateOf(" in index_html and
          'id="sav-mask"' in index_html and "function openWinWarn(" in index_html and
          "仍然释放" in index_html and "会跨过时段结束" in index_html)
    check("后台把时段改叫「可消费时段」",
          "可消费时段" in admin_html and "可答题时段" not in admin_html and
          "禁止答题" not in admin_html and "可消费" in admin_html)
    with open(os.path.join(BASE, "server.py"), encoding="utf-8") as _f:
        _srv350 = _f.read()
    _start_src = _srv350[_srv350.index("def _start"):_srv350.index("def _answer")]
    check("服务端只拦消费、不拦答题（3.50.0；3.50.1 起 direct 模式例外）",
          "savings 模式答题随时都能答" in _srv350 and
          "if earn_mode() == \"direct\":" in _start_src and
          "outside_schedule" in _start_src and
          '"ends_at": st.get("ends_at")' in _srv350 and
          "schedule.hint(st)" in _srv350,
          "savings 模式不拦，direct 模式保留")

    # ---- 3.49.0 时间储蓄：答题页 / 后台首页 / 服务端 ----
    check("答题页有时间储蓄卡片与消费入口",
          'id="sav-card"' in index_html and 'id="sav-min"' in index_html and
          'id="sav-use"' in index_html and 'id="sav-custom"' in index_html and
          "function renderSavings(" in index_html and
          "function releaseSavings(" in index_html and
          "/api/savings/release" in index_html and "存入时间储蓄" in index_html)
    check("答题页按「存入储蓄 / 直接放行」显示不同说明",
          "function earnMode(" in index_html and "存入储蓄" in index_html and
          "即可放行" in index_html and "savings_ledger" in index_html)
    check("后台首页奖惩表单带「最近奖惩」下拉（3.50.2 / 3.50.3）",
          "hrew-preset" in admin_html and "最近奖惩" in admin_html and
          "rewardPresets" in admin_html and
          "select[data-preset]" in admin_html and
          "奖惩时间" in admin_html and 'min="-1440"' in admin_html)
    check("后台每档有独立放行规则控件（3.50.7）",
          "tier-rule" in admin_html and "答错加" in admin_html and
          "tiers[i].pass_rate_percent = rule.rate" in admin_html)
    check("档位规则不再有模式下拉，100% 就等于必须全对（3.50.8）",
          "正确率达标" not in admin_html and
          "正确率 ≥" in admin_html and
          "rule.mode === 'strict' || Number(rule.rate) >= 100" in index_html)
    check("答题页按档位显示各自放行规则（3.50.7）",
          "function tierRule(" in index_html and
          "function tiersVary(" in index_html and
          "tierRule(t, tier)" in index_html)
    check("首页设备状态有倒计时（上网中显示剩余时间）（3.50.6）",
          "function startHomeTicker(" in admin_html and
          "function devStateHtml(" in admin_html and
          "data-expire" in admin_html and "上网中" in admin_html and
          "fmtLeft" in admin_html)
    check("后台有「时间记录」页签（每天/每周/每月）（3.50.3）",
          'id="tabbtn-log"' in admin_html and 'id="tab-log"' in admin_html and
          "function loadSavingsLog(" in admin_html and
          "function renderSavingsLog(" in admin_html and
          'data-logp="day"' in admin_html and 'data-logp="week"' in admin_html and
          'data-logp="month"' in admin_html and "时间记录" in admin_html)
    check("后台首页有学生卡片、进入管理与奖励入口",
          'id="tabbtn-home"' in admin_html and 'id="tab-home"' in admin_html and
          'id="home-cards"' in admin_html and "function loadHome(" in admin_html and
          "function enterStudent(" in admin_html and
          "function saveReward(" in admin_html and "进入管理" in admin_html and
          "/api/admin/savings/reward" in admin_html and "/api/admin/home" in admin_html)
    check("后台首页是默认页签",
          'id="tab-quiz" class="card" style="display:none"' in admin_html and
          "if (name === 'home') loadHome();" in admin_html and
          "'home', 'quiz', 'questions'" in admin_html)
    check("系统设置可切换答题所得去向",
          'id="earn-mode"' in admin_html and
          "savings_mode: el('earn-mode').value" in admin_html)
    with open(os.path.join(BASE, "server.py"), encoding="utf-8") as _f:
        _srv_src = _f.read()
    check("服务端接入时间储蓄并支持消费",
          "import savings" in _srv_src and
          "savings.credit(" in _srv_src and "savings.debit(" in _srv_src and
          "/api/savings/release" in _srv_src and "count_cap=False" in _srv_src and
          "earned_today_for(" in _srv_src)

    # ---- device_list_raw 登录态失效自动重登（离线单元测试，不碰真实路由器）----
    real_get, real_post = router_adapter._get, router_adapter._post
    try:
        seq = {"n": 0}

        def fake_get(url, timeout=6):
            seq["n"] += 1
            if seq["n"] == 1:
                # 模拟缓存的 stok 失效：路由器返回 code=401
                return json.dumps({"code": 401, "msg": "token expired"})
            return json.dumps({"list": [{"mac": "02:00:00:00:00:09"}]})

        def fake_post(url, data, timeout=6):
            # 模拟重新登录成功，返回带新 stok 的跳转地址
            return json.dumps({"url": "/cgi-bin/luci/;stok=NEWTOK/api/x"})

        router_adapter._get = fake_get
        router_adapter._post = fake_post
        cfg = {"base_url": "http://router.test",
               "login_path": "/login",
               "device_list_path": "/dl/{stok}",
               "device_list_fallback_path": "",
               "admin_password": "x"}
        ad = router_adapter.MiWifiAdapter(cfg, lambda m: None)
        raw = json.loads(ad.device_list_raw())
        check("设备列表登录态失效自动重登",
              seq["n"] == 2 and bool(raw.get("list")),
              "401 后重登一次，第 %s 次成功" % seq["n"])

        seq["n"] = 0
        ad2 = router_adapter.MiWifiAdapter(dict(cfg, admin_password=""),
                                          lambda m: None)
        ad2._cached_stok = "OLDTOKEN"
        try:
            ad2.device_list_raw()
            check("无法重登时设备列表如实报错", False, "没有抛异常")
        except router_adapter.TokenExpired:
            check("无法重登时设备列表如实报错", True)
        except Exception as exc:  # noqa: BLE001
            check("无法重登时设备列表如实报错", False, repr(exc))
    finally:
        router_adapter._get, router_adapter._post = real_get, real_post

    # ---- AI 出题 / 学情离线单元测试（用临时目录，不碰真实 state、不联网）----
    tmp = tempfile.mkdtemp(prefix="wg-ai-selftest-")
    old_l, old_a = (learning.STATE, learning.PATH), (ai_bank.STATE, ai_bank.CONFIG_PATH)
    old_ab = (auto_bank.STATE, auto_bank.PATH)
    try:
        learning.STATE, learning.PATH = tmp, os.path.join(tmp, "learning.json")
        ai_bank.STATE, ai_bank.CONFIG_PATH = tmp, os.path.join(tmp, "ai.json")
        auto_bank.STATE, auto_bank.PATH = tmp, os.path.join(tmp, "auto_bank.json")

        def ts(y, m, d, h=10):
            return time.mktime((y, m, d, h, 0, 0, 0, 0, -1))

        p = progress.current_progress(ts(2026, 11, 14))
        check("11 月推断为第一学期·期中前后",
              p["term_key"] == "autumn" and p["week"] == 11 and
              p["phase"] == "期中前后", p["label"])
        check("3 月推断为第二学期",
              progress.current_progress(ts(2027, 3, 15))["term_key"] == "spring")
        check("7 月推断为暑假（复习范围）",
              progress.current_progress(ts(2026, 7, 20))["vacation"] == "summer" and
              "复习" in progress.current_progress(ts(2026, 7, 20))["scope"])
        p = progress.current_progress(ts(2026, 11, 14), scope="第 1—3 单元（分数）")
        check("手动教学进度范围优先于自动推断",
              p["manual_scope"] == "第 1—3 单元（分数）" and
              p["scope"] == p["manual_scope"])
        plines = "\n".join(progress.prompt_lines(
            {"stage": "小学", "grade": "五年级", "subject": "数学",
             "textbook": progress.DEFAULT_TEXTBOOK}, p))
        check("进度段落含学期/范围/教材/不超纲",
              all(w in plines for w in ("第一学期", "第 1—3 单元", "教材", "不超纲")))
        pr = ai_bank.build_prompt(
            {"stage": "小学", "grade": "五年级", "subject": "数学", "count": 9},
            ai_bank.split_mix(9))
        check("命题 prompt 含进度/广州/三种题型",
              "【教学进度" in pr and "广东省广州市" in pr and
              all(w in pr for w in ("单选题", "多选题", "判断题")))

        ai_bank.save_config({"api_key": "sk-unit-1234wxyz"})
        check("密钥只回显后四位", ai_bank.public_config()["key_hint"] == "sk-****wxyz")
        check("配置接口不含明文密钥",
              "sk-unit-1234wxyz" not in json.dumps(ai_bank.public_config()))
        ai_bank.save_config({"api_key": "sk-****wxyz"})
        check("打码输入不覆盖已存密钥",
              ai_bank.load_config()["api_key"] == "sk-unit-1234wxyz")
        ai_bank.save_config({"clear_key": True})
        check("清除密钥生效", not ai_bank.load_config()["api_key"])

        gen_qs = ai_bank.offline_generate(
            {"stage": "小学", "grade": "四年级", "subject": "数学", "count": 12})
        clean = store.validate_questions(gen_qs)
        check("离线随机出题 12 道且题干不重复",
              len(gen_qs) == 12 and len({q["text"] for q in gen_qs}) == 12)
        check("生成题保留 topic/source 且通过题库校验",
              len(clean) == 12 and all(c["topic"] and c["source"] for c in clean) and
              all(clean[i]["topic"] == gen_qs[i]["topic"] for i in range(12)))
        mix = ai_bank.split_mix(9)
        check("题型自动分配覆盖三种且总数正确",
              sum(mix.values()) == 9 and all(mix.get(k, 0) > 0 for k in
                                             ("single", "multi", "judge")))
        raw_ai = [
            {"type": "single", "text": "广州塔高约 600 米，600 = ?",
             "options": ["6×10²", "6×10³", "0.6×10³", "60×10"], "answer": "A",
             "explain": "600 = 6×10²。", "topic": "科学记数法"},
            {"type": "multi", "text": "哪些是岭南水果？",
             "options": ["荔枝", "龙眼", "牡丹", "菠萝"], "answer": "A,B,D",
             "explain": "荔枝龙眼菠萝为岭南水果。", "topic": "乡土地理"},
            {"type": "judge", "text": "广州是广东省省会。",
             "options": ["正确", "错误"], "answer": "正确",
             "explain": "广州是省会。", "topic": "乡土地理"},
            {"type": "single", "text": "bad", "options": ["a"], "answer": 0},
        ]
        parsed = ai_bank.normalize_ai_questions(
            raw_ai, {"stage": "初中", "grade": "八年级", "subject": "数学"})
        check("AI 返回解析字母/中文答案并剔除非题",
              len(parsed) == 3 and parsed[0]["answer"] == 0 and
              parsed[1]["answer"] == [0, 1, 3] and parsed[2]["answer"] == 0,
              str([q["answer"] for q in parsed]))
        # 3.8.1：模型常把真换行写进 JSON 字符串，严格解析会整批作废并降级离线
        raw_ctrl = ('[{"type":"single","text":"第一行\n第二行","options":["A","B"],'
                    '"answer":"A","explain":"说明\t带制表符","topic":"分数"}]')
        parsed_ctrl = ai_bank._extract_json(raw_ctrl)
        check("AI 返回带裸换行的 JSON 也能解析",
              len(parsed_ctrl) == 1 and "第二行" in parsed_ctrl[0]["text"],
              json.dumps(parsed_ctrl, ensure_ascii=False)[:80])

        # ---- 3.9.0 出题科目可多选 ----
        check("科目多选解析：顿号/逗号/数组/去重/回落",
              ai_bank.normalize_subjects("数学、语文，英语") == ["数学", "语文", "英语"] and
              ai_bank.normalize_subjects(["数学", "数学", "科学"]) == ["数学", "科学"] and
              ai_bank.normalize_subjects("") == ["数学"] and
              ai_bank.normalize_subjects(["科学", "历史"]) == ["科学", "历史"])
        # 3.14.4：科目上限不再卡 6 科；3.37.0 加「道法」，现在 10 科可以全选
        check("10 个科目可以全部勾选（含道法，不再卡科数）",
              "道法" in ai_bank.SUBJECTS and
              ai_bank.MAX_SUBJECTS == len(ai_bank.SUBJECTS) and
              ai_bank.normalize_subjects(["道德与法治"]) == ["道法"] and
              ai_bank.normalize_subjects("政治、语文") == ["道法", "语文"] and
              ai_bank.normalize_subjects(ai_bank.SUBJECTS) == ai_bank.SUBJECTS,
              str(len(ai_bank.normalize_subjects(ai_bank.SUBJECTS))))
        check("多科目题量平均分配",
              ai_bank.allocate(30, 3) == [10, 10, 10] and
              ai_bank.allocate(10, 3) == [4, 3, 3], str(ai_bank.allocate(10, 3)))
        multi_spec = {"stage": "小学", "grade": "四年级",
                      "subjects": ["数学", "语文", "英语"], "count": 9}
        multi_qs = ai_bank.offline_generate(multi_spec)
        subj_count = {}
        for q in multi_qs:
            subj_count[q["subject"]] = subj_count.get(q["subject"], 0) + 1
        check("离线多科出题：每科都有且总量正好",
              len(multi_qs) == 9 and set(subj_count) == {"数学", "语文", "英语"} and
              all(v == 3 for v in subj_count.values()), str(subj_count))
        multi_prompt = ai_bank.build_prompt(dict(multi_spec), ai_bank.split_mix(9))
        check("多科目 prompt 写明每科题量与 subject 约束",
              "混合以下科目" in multi_prompt and "数学 3 道" in multi_prompt and
              "语文 3 道" in multi_prompt and
              "subject 字段只能写实际所属的那一科" in multi_prompt)
        ai_multi = ai_bank.normalize_ai_questions(
            [{"type": "single", "text": "1+1=?", "options": ["1", "2", "3", "4"],
              "answer": 0, "subject": "数学（四年级）"}],
            {"stage": "小学", "subjects": ["数学", "语文"], "count": 1})
        check("多科目下科目名归一化，数字答案 0 不再被丢",
              len(ai_multi) == 1 and ai_multi[0]["subject"] == "数学" and
              ai_multi[0]["answer"] == 0,
              str([(q["subject"], q["answer"]) for q in ai_multi]))

        M = "02:00:00:00:00:66"
        pool = [{"id": "q%02d" % i, "text": "题%d" % i, "subject": "数学",
                 "type": ["single", "multi", "judge"][i % 3],
                 "topic": "分数" if i < 10 else ("小数" if i < 20 else "加减法"),
                 "options": ["A", "B"], "answer": 0, "explain": ""}
                for i in range(30)]
        for i in range(4):
            learning.record_answer(M, pool[i], False)
        for i in range(10, 15):
            learning.record_answer(M, pool[i], i < 14)
        for i in range(20, 24):
            learning.record_answer(M, pool[i], True)
        ability = learning.ability(M)
        check("学情统计总题数/正确率/错题数",
              ability["total"] == 13 and ability["wrong_count"] == 5 and
              ability["accuracy"] == round(8 / 13, 3),
              "%s 题 / %s 错题 / %s 正确率" %
              (ability["total"], ability["wrong_count"], ability["accuracy"]))
        check("弱项识别（分数掌握度最低）",
              bool(ability["weak"]) and ability["weak"][0]["topic"] == "分数",
              str([w["topic"] for w in ability["weak"]]))
        later = time.time() + 3 * 3600
        check("错题按间隔安排到期复习", learning.ability(M, later)["due_count"] >= 4)
        topic_hits, over_cap = {}, 0
        for _ in range(200):
            picked = learning.pick_questions(pool, M, 6, later)
            c = {}
            for q in picked:
                k = learning.topic_of(q)
                c[k] = c.get(k, 0) + 1
                topic_hits[k] = topic_hits.get(k, 0) + 1
            if c and max(c.values()) > 3:
                over_cap += 1
        check("弱项加权出题但单知识点不占满一轮",
              topic_hits.get("分数", 0) > topic_hits.get("加减法", 0) and
              over_cap == 0, "超上限 %s/200 次" % over_cap)
        one = learning.pick_questions(pool, M, 6, later)
        check("一轮题型混合且不重复",
              len({q["id"] for q in one}) == len(one) and
              len({q["type"] for q in one}) >= 2)

        # ---- 3.13.0 组卷四层优先级：错题 → 新题 → 毕业错题 → 已会题 ----
        check("组卷配额按 20/70/5/5 分配（新题 70%）",
              learning._quotas(10, learning.PICK_RATIOS) == [2, 7, 1, 0] and
              learning._quotas(6, learning.PICK_RATIOS) == [1, 4, 1, 0] and
              learning._quotas(1, learning.PICK_RATIOS) == [0, 1, 0, 0] and
              learning._quotas(5, learning.PICK_RATIOS) == [1, 4, 0, 0],
              str(learning._quotas(5, learning.PICK_RATIOS)))
        # 造一题「毕业错题」：错过一次，之后连对两次移出错题本
        for ok in (False, True, True):
            learning.record_answer(M, pool[17], ok)

        def _tier_of(qid):
            """按 M 的学情判断该题属于哪一层（A 错题 / B 新题 / C 毕业 / D 已会）。"""
            if qid in ("q00", "q01", "q02", "q03", "q14"):
                return "A"
            if qid == "q17":
                return "C"
            if qid in ("q10", "q11", "q12", "q13",
                       "q20", "q21", "q22", "q23"):
                return "D"
            return "B"

        mix_ok, buckets = True, {}
        for _i in range(3):          # 乱序出题，多跑几次防偶然
            picked10 = learning.pick_questions(pool, M, 10, later)
            buckets = {}
            for q in picked10:
                k = _tier_of(q["id"])
                buckets[k] = buckets.get(k, 0) + 1
            # 3.51.2：新题比例 70% → 10 题 = 错题 2 + 新题 7 + 毕业错题 1（空）
            # + 已会题 0；q17 连续对 2 次已掌握被排除，空出的 1 个名额顺延给错题 → 3/7
            if buckets != {"A": 3, "B": 7}:
                mix_ok = False
                break
        check("新题占 70%：10 题 = 3 错题 + 7 新题（已掌握题排除，3.51.2）",
              mix_ok and all(q.get("id") != "q17" for q in picked10),
              str(buckets))

        # 错题只有 2 道时：新题 70% 的配额 4 道照拿，错题名额顺延补齐 → 2 错题 + 4 新题
        # （M2 只做过 q10/q20 两道错题，且属不同知识点，避免单知识点上限影响）
        M2 = "02:00:00:00:00:77"
        learning.record_answer(M2, pool[10], False)
        learning.record_answer(M2, pool[20], False)
        p2 = learning.pick_questions(pool, M2, 6, later)
        p2_ids = {q["id"] for q in p2}
        check("错题不够时新题仍占 4/6 且份额顺延给错题（3.51.2）",
              len(p2) == 6 and len(p2_ids) == 6 and
              len(p2_ids & {"q10", "q20"}) == 2 and
              len(p2_ids - {"q10", "q20"}) == 4,
              str(sorted(p2_ids)))
        learning.clear(M2)

        check("清空学情后无残留设备",
              learning.clear(M) and learning.all_devices() == [])
        check("清空按题库（人）也能清",
              learning.clear("bank_x") is False)

        # ---- 3.18.0 学情按「人」（题库）而不是设备 ----
        _mtmp = tempfile.mkdtemp()
        _old_state, _old_path = learning.STATE, learning.PATH
        try:
            learning.STATE = _mtmp
            learning.PATH = os.path.join(_mtmp, "learning.json")
            with open(learning.PATH, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "devices": {
                    "aa:bb:cc:dd:ee:01": {
                        "history": [
                            {"qid": "qa", "ok": True, "ts": 1, "topic": "分数",
                             "subject": "数学"},
                            {"qid": "qb", "ok": False, "ts": 2, "topic": "分数",
                             "subject": "数学"}],
                        "wrong": [{"qid": "qb", "count": 1, "last_wrong": 2,
                                   "due_at": 0, "review_ok": 0, "text": "Q",
                                   "topic": "分数", "subject": "数学"}],
                        "topics": {"分数": {"right": 1, "wrong": 1, "ema": 0.5,
                                            "last": 2}},
                        "rounds": {"total": 1, "perfect": 0, "last": 2},
                    },
                    "aa:bb:cc:dd:ee:02": {
                        "history": [{"qid": "qc", "ok": True, "ts": 3,
                                     "topic": "小数", "subject": "数学"}],
                        "wrong": [],
                        "topics": {"小数": {"right": 1, "wrong": 0,
                                            "ema": 0.85, "last": 3}},
                        "rounds": {"total": 1, "perfect": 1, "last": 3},
                    },
                }}, f)
            _moved = learning.migrate_bank_keys({
                "aa:bb:cc:dd:ee:01": "bank_a",
                "aa:bb:cc:dd:ee:02": "bank_a",
            })
            _a = learning.ability("bank_a")
            check("同一题库下多台设备的学情迁移合并成一个人",
                  _moved and _a["total"] == 3 and _a["wrong_count"] == 1 and
                  _a["rounds"] == 2 and
                  {t["topic"] for t in _a["topics"]} == {"分数", "小数"},
                  str({k: _a[k] for k in ("total", "wrong_count", "rounds")}))
            check("迁移只做一次", learning.migrate_bank_keys({}) is False)
            check("「做过」按人统计，别的题库互不影响",
                  learning.done_qids("bank_a") == {"qa", "qb", "qc"} and
                  learning.done_qids("bank_b") == set() and
                  learning.done_qids() >= {"qa", "qb", "qc"})
            check("按人取目标难度（bank_target_star）",
                  learning.bank_target_star("bank_a") >= 1 and
                  learning.bank_target_star("bank_none") == 0)
        finally:
            learning.STATE, learning.PATH = _old_state, _old_path
        dev_gen = ai_bank.generate_for_device(
            {"count": 6, "mode": "offline", "subject": "数学"},
            {"weak": [{"topic": "分数"}], "wrong": []})
        check("按设备弱项生成专项题", len(dev_gen["questions"]) == 6)

        # ---- 3.24.0 出题范围挂在管理对象上 ----
        _sc = ai_bank.scope_from_bank({"region": "广东省广州市", "stage": "小学",
                                       "grade": "四年级", "progress_auto": False,
                                       "term_scope": "第 1—2 单元"})
        check("管理对象的出题范围能转成出题参数",
              _sc.get("region") == "广东省广州市" and _sc.get("stage") == "小学" and
              _sc.get("grade") == "四年级" and _sc.get("scope") == "第 1—2 单元")
        _prompt = ai_bank.build_prompt(
            {"stage": "小学", "grade": "四年级", "subjects": ["数学"], "count": 3,
             "region": "广东省广州市"}, {"single": 2, "judge": 1})
        check("prompt 用管理对象的地区与年级",
              "广东省广州市" in _prompt and "四年级" in _prompt and
              "本地元素" in _prompt and "珠江" in _prompt)
        # ---- 3.32.0 题庄题库：纯函数（不联网）----
        check("题庄：广州地区各科教材版本选择",
              tizhuang.region_key("广东省广州市") == "guangdong" and
              tizhuang.region_preferred_editions("广东省广州市", 2)[0] == "人教新版" and
              tizhuang.region_preferred_editions("广东省广州市", 3)[0] == "教科版（广州）" and
              tizhuang.region_preferred_editions("上海市", 2)[0] == "沪教新版")
        check("题庄：学期与已学章节推断",
              tizhuang.semester_of({"term": "第一学期（秋季）"}) == "上" and
              tizhuang.semester_of({"term": "第二学期（春季）"}) == "下" and
              [c["name"] for c in tizhuang.learned_chapters(
                  [{"name": "第%d章" % i} for i in range(1, 11)], 11)] ==
              ["第%d章" % i for i in range(1, 7)])
        _tz_item = {"id": 1, "title_html": "下面哪个是偶数？", "question_type": "选择题",
                    "options": {"A": "3", "B": "4", "C": "5"}, "answer": "B",
                    "analysis_html": "4 是偶数。", "knowledges": "偶数、奇数",
                    "difficulty": 2.0}
        _tz_q = tizhuang.convert_question(_tz_item, "数学", "小学", "三年级")
        check("题庄：选择题转成我们的单选格式",
              _tz_q and _tz_q["type"] == "single" and _tz_q["options"] == ["3", "4", "5"] and
              _tz_q["answer"] == 1 and _tz_q["topic"] == "偶数、奇数" and
              _tz_q["source"] == "题庄" and _tz_q["id"].startswith("tz"))
        _tz_judge = tizhuang.convert_question(
            {"id": 2, "title_html": "1 是质数．（判断对错）", "question_type": "判断题",
             "options": {}, "answer": "×", "analysis_html": "1 既不是质数也不是合数。"},
            "数学", "小学", "三年级")
        check("题庄：判断题转成判断格式",
              _tz_judge and _tz_judge["type"] == "judge" and
              _tz_judge["options"] == ["正确", "错误"] and _tz_judge["answer"] == 1)
        # 重复导入时补章节：模拟同一道题第二次导入
        _old_rt2 = store.RUNTIME_PATH
        try:
            store.RUNTIME_PATH = os.path.join(tmp, "rt-chapter.json")
            with open(store.RUNTIME_PATH, "w", encoding="utf-8") as f:
                json.dump({"version": 3, "banks": [{
                    "id": "bank_ch", "name": "补章节", "enabled": True, "devices": [],
                    "tiers": [{"questions": 1, "minutes": 30}],
                    "questions": [{"id": "q1", "type": "single", "text": "同一道题",
                                   "options": ["1", "2"], "answer": 0, "explain": "",
                                   "stage": "", "grade": "", "subject": "", "star": 2,
                                   "topic": "", "chapter": "", "source": ""}],
                }], "settings": {}, "schedules": {}}, f, ensure_ascii=False)
            _st = store.Store()
            _res2 = _st.apply_questions("bank_ch", [{
                "text": "同一道题", "type": "single", "options": ["1", "2"], "answer": 0,
                "topic": "加法", "chapter": "第1章 时、分、秒"}])
            _q2 = _st.bank("bank_ch")["questions"][0]
            check("重复导入同一道题会把缺失的章节补上",
                  _res2["added"] == 0 and _q2["chapter"] == "第1章 时、分、秒" and
                  _q2["topic"] == "加法")
        finally:
            store.RUNTIME_PATH = _old_rt2
        check("题庄：抽题时记录章节，供判断超纲",
              tizhuang.convert_question(
                  {"id": 7, "title_html": "下面哪个数是偶数？", "question_type": "选择题",
                   "options": {"A": "3", "B": "4"}, "answer": "B"},
                  "数学", "小学", "三年级", chapter="第1章 时、分、秒")["chapter"] ==
              "第1章 时、分、秒")
        _chq = store.validate_question(
            {"text": "1+1=?", "type": "single", "options": ["2", "3"],
             "answer": 0, "chapter": "第1章 时、分、秒", "topic": "加法"})
        check("题目模型保存「章节」字段，CSV 可用「章节」列",
              _chq["chapter"] == "第1章 时、分、秒" and
              importer.HEADER_ALIAS.get("章节") == "chapter")
        _aiq = ai_bank.normalize_ai_questions(
            [{"text": "下面哪个数能被 3 整除？", "type": "single",
              "options": ["1", "2", "3"], "answer": 2,
              "topic": "整除", "chapter": "第2章 因数与倍数", "star": 2, "explain": "3 能被 3 整除"}],
            {"stage": "小学", "grade": "五年级", "subjects": ["数学"]})
        check("AI 题目保留章节字段",
              len(_aiq) == 1 and _aiq[0]["chapter"] == "第2章 因数与倍数")
        check("已学范围要求 AI 写 chapter",
              "chapter 字段" in ai_bank.build_prompt(
                  {"stage": "小学", "grade": "三年级", "subjects": ["数学"], "count": 3,
                   "scope_chapters": ["数学：第1章 时、分、秒"]},
                  {"single": 2, "judge": 1}))
        check("题庄：知识点名称去掉「小学语文知识点》」前缀",
              tizhuang._clean_topic("小学语文知识点》阅读理解###") == "阅读理解" and
              tizhuang._clean_topic("时、分、秒") == "时、分、秒")
        check("AI prompt 带「已学章节」硬约束",
              "【已学范围】" in ai_bank.build_prompt(
                  {"stage": "小学", "grade": "三年级", "subjects": ["数学"], "count": 3,
                   "scope_chapters": ["数学：第1章 时、分、秒、第2章 万以内的加法和减法（一）"]},
                  {"single": 2, "judge": 1}) and
              "第2章 万以内的加法和减法（一）" in ai_bank.build_prompt(
                  {"stage": "小学", "grade": "三年级", "subjects": ["数学"], "count": 3,
                   "scope_chapters": ["数学：第1章 时、分、秒、第2章 万以内的加法和减法（一）"]},
                  {"single": 2, "judge": 1}))
        check("题庄：填空题/解答题不硬转",
              tizhuang.convert_question(
                  {"id": 3, "title_html": "填空 ____", "question_type": "填空题",
                   "options": {}, "answer": "5"}, "数学", "小学", "三年级") is None and
              tizhuang.convert_question(
                  {"id": 4, "title_html": "解答题", "question_type": "解答题",
                   "options": {}, "answer": "略"}, "数学", "小学", "三年级") is None)

        check("教材按地区自动推断（不再手填）",
              progress.textbook_for_region("广东省广州市").startswith("广州地区常用") and
              "上海教育" in progress.textbook_for_region("上海市") and
              "人教版" in progress.textbook_for_region("某某市"),
              progress.textbook_for_region("广东省广州市")[:16])

    # ---- 3.15.0 自适应难度：按最近正确率调星级（目标正确率 ≥90%）----
        d85 = {"history": [{"ok": True}] * 17 + [{"ok": False}] * 3, "diff": 3.0}
        check("正确率 85% → 降半星", learning.adjust_difficulty(d85) == 2.5,
              str(learning.adjust_difficulty(d85)))
        d90 = {"history": [{"ok": True}] * 18 + [{"ok": False}] * 2, "diff": 3.0}
        check("正确率正好 90% 不调整", learning.adjust_difficulty(d90) == 3.0)
        d100 = {"history": [{"ok": True}] * 20, "diff": 3.0}
        check("正确率 100% → 升 0.25 星", learning.adjust_difficulty(d100) == 3.25,
              str(learning.adjust_difficulty(d100)))
        check("难度上限 5 星不会超",
              learning.adjust_difficulty(
                  {"history": [{"ok": True}] * 20, "diff": 5.0}) == 5.0 and
              learning.difficulty_of({"diff": 5.0})[1] == 5)
        check("难度下限 1 星不会破",
              learning.adjust_difficulty(
                  {"history": [{"ok": False}] * 20, "diff": 1.0}) == 1.0 and
              learning.difficulty_of({"diff": 1.0})[1] == 1)
        check("星级四舍五入（1.5→2★、2.5→3★）",
              learning.difficulty_of({"diff": 1.5})[1] == 2 and
              learning.difficulty_of({"diff": 2.5})[1] == 3)
        check("老数据没 diff 时按最近正确率给起点",
              learning.difficulty_of(
                  {"history": [{"ok": True}] * 8 + [{"ok": False}] * 2})[1] == 2 and
              learning.difficulty_of(
                  {"history": [{"ok": True}] * 2 + [{"ok": False}] * 8})[1] == 1,
              "80%→2★，20%→1★")
        check("只按最近 20 题算，不受历史拖累",
              learning.recent_accuracy(
                  {"history": [{"ok": False}] * 50 + [{"ok": True}] * 20}) == 1.0)

        # 端到端：答错多 → 星级降到 1；连着答对 → 星级升上去
        DL = "02:00:00:00:00:88"
        for i in range(10):
            learning.record_answer(DL, {"id": "dl%d" % i, "text": "难度 %d" % i,
                                        "subject": "数学", "topic": "分数"}, False)
        al = learning.ability(DL)
        check("连着答错 → 出题星级降到 1 星",
              al["target_star"] == 1 and al["recent_accuracy"] == 0.0,
              "star=%s acc=%s" % (al["target_star"], al["recent_accuracy"]))
        for i in range(25):
            learning.record_answer(DL, {"id": "dlr%d" % i, "text": "难度R %d" % i,
                                        "subject": "数学", "topic": "分数"}, True)
        al2 = learning.ability(DL)
        check("连着答对 → 出题星级升上来",
              al2["target_star"] > al["target_star"],
              "star=%s" % al2["target_star"])
        learning.clear(DL)

        # 组卷也照顾难度：目标 1 星时优先挑 1 星题
        DX = "02:00:00:00:00:99"
        for i in range(10):
            learning.record_answer(DX, {"id": "dx%d" % i, "text": "起始 %d" % i,
                                        "subject": "数学", "topic": "分数"}, False)
        topics = ["分数", "小数", "图形", "方程", "统计"]
        pool_star = ([{"id": "easy%d" % i, "text": "简单 %d" % i, "subject": "数学",
                       "star": 1, "topic": topics[i % 5], "options": ["1", "2"],
                       "answer": 0, "type": "single"} for i in range(5)] +
                     [{"id": "hard%d" % i, "text": "难 %d" % i, "subject": "数学",
                       "star": 5, "topic": topics[i % 5], "options": ["1", "2"],
                       "answer": 0, "type": "single"} for i in range(5)])
        picked_star = learning.pick_questions(pool_star, DX, 4)
        check("组卷优先出接近目标难度的题（目标 1 星 → 都是 1 星题）",
              picked_star and all(int(q["star"]) == 1 for q in picked_star),
              str([q.get("star") for q in picked_star]))
        learning.clear(DX)

        # 出题侧：prompt 写进难度要求、离线题按目标打星、按设备弱项带难度
        star_prompt = ai_bank.build_prompt(
            {"stage": "小学", "grade": "四年级", "subjects": ["数学"],
             "count": 5, "star": 4}, {"single": 3, "multi": 1, "judge": 1})
        check("prompt 写明目标难度（让孩子约 90% 能做对）",
              "以 4 星为主" in star_prompt and "90%" in star_prompt and
              '"star":4' in star_prompt)
        off_qs = ai_bank.offline_generate(
            {"stage": "小学", "grade": "四年级", "subjects": ["数学"],
             "count": 3, "star": 4})
        check("离线模板也按目标难度打星",
              off_qs and all(q.get("star") == 4 for q in off_qs),
              str([q.get("star") for q in off_qs]))
        dev_star = ai_bank.generate_for_device(
            {"count": 3, "mode": "offline", "subject": "数学"},
            {"weak": [], "wrong": [], "target_star": 1, "difficulty": 1.0})
        check("针对设备出题会带上它的目标难度",
              dev_star["questions"] and
              all(q.get("star") == 1 for q in dev_star["questions"]))

        # ---- 3.10.0 自动补题：多题库规则、阈值触发与冷却的纯逻辑 ----
        from datetime import datetime
        ab_now = datetime(2026, 11, 14, 11, 0,
                          tzinfo=auto_bank.TZ).timestamp()
        check("时间按广州（UTC+8）显示",
              auto_bank.fmt_ts(ab_now) == "2026-11-14 11:00")
        try:
            auto_bank.normalize({"threshold": 3})
            check("非法触发阈值被拒绝", False)
        except auto_bank.AutoBankError:
            check("非法触发阈值被拒绝", True)
        ab_cfg = auto_bank.normalize({"enabled": True, "threshold": 30,
                                      "cooldown_minutes": 30})
        check("冷却结束时刻 = 本次时刻 + 冷却间隔",
              auto_bank.cooldown_until(ab_cfg, ab_now) - ab_now == 30 * 60)
        check("未启用时不安排冷却",
              auto_bank.cooldown_until(
                  auto_bank.normalize({"enabled": False}), ab_now) == 0)
        ab_multi = auto_bank.normalize({"subjects": ["数学", "英语"]})
        check("自动出题支持科目多选（含兼容字段）",
              ab_multi["subjects"] == ["数学", "英语"] and
              ab_multi["subject"] == "数学、英语", str(ab_multi["subjects"]))
        check("旧配置只有单科目时自动补成列表",
              auto_bank.normalize({"subject": "语文"})["subjects"] == ["语文"] and
              auto_bank.normalize({"subjects": ["语文", "语文"]})["subjects"] == ["语文"])

        # 守护线程的核心路径：两套题库两套规则，各补各的、互不影响。
        # 临时 runtime + 临时学情，不碰真实数据。
        old_rt = store.RUNTIME_PATH
        try:
            store.RUNTIME_PATH = os.path.join(tmp, "runtime.json")
            M2 = "02:00:00:00:00:88"
            seed = [{"id": "f%02d" % i, "type": "single",
                     "text": "原始题%d" % i, "options": ["A", "B"],
                     "answer": 0, "explain": "", "stage": "小学",
                     "subject": "数学", "star": 1} for i in range(20)]
            seed_j = [{"id": "j%02d" % i, "type": "single",
                       "text": "初中题%d" % i, "options": ["A", "B"],
                       "answer": 0, "explain": "", "stage": "初中",
                       "subject": "物理", "star": 2} for i in range(15)]
            with open(store.RUNTIME_PATH, "w", encoding="utf-8") as f:
                json.dump({
                    "version": 3,
                    "banks": [
                        {"id": "bank_test", "name": "自动自检题库",
                         "enabled": True, "devices": [],
                         "tiers": [{"questions": 1, "minutes": 30}],
                         "questions": seed},
                        {"id": "bank_junior", "name": "自检初中库",
                         "enabled": True, "devices": [],
                         "tiers": [{"questions": 1, "minutes": 30}],
                         "questions": seed_j},
                    ],
                    "settings": {}, "schedules": {},
                }, f, ensure_ascii=False)
            fake_st = store.Store()

            # 3.12.0：放行规则存在题库上，两套题库各配各的
            fake_st.save_bank({"id": "bank_test", "name": "自动自检题库",
                               "tiers": [{"questions": 1, "minutes": 30}],
                               "devices": [], "questions": seed,
                               "pass_mode": "strict", "pass_rate_percent": 90,
                               "wrong_add_questions": 0})
            check("题库 A 保存自己的放行规则（严格 / 90% / 不加题）",
                  fake_st.bank("bank_test")["pass_mode"] == "strict" and
                  fake_st.bank("bank_test")["pass_rate_percent"] == 90 and
                  fake_st.bank("bank_test")["wrong_add_questions"] == 0)
            check("题库 B 不受题库 A 的规则影响（仍为默认 80% / 加 2 题）",
                  fake_st.bank("bank_junior")["pass_mode"] == "rate" and
                  fake_st.bank("bank_junior")["pass_rate_percent"] == 80 and
                  fake_st.bank("bank_junior")["wrong_add_questions"] == 2,
                  str(fake_st.bank("bank_junior").get("pass_rate_percent")))

            # 旧版（3.9.0 及以前）单份配置文件 → 首次读取自动迁移成一条规则
            with open(auto_bank.PATH, "w", encoding="utf-8") as f:
                json.dump({"enabled": True, "threshold": 25,
                           "cooldown_minutes": 20, "subjects": ["语文"]}, f)
            migrated = auto_bank.load_all(fake_st)
            check("旧版单份配置自动迁移为规则列表并解析到第一个题库",
                  len(migrated) == 1 and migrated[0]["threshold"] == 25 and
                  migrated[0]["subjects"] == ["语文"] and
                  migrated[0]["bank_id"] == "bank_test")

            auto_bank.save_rule({
                "enabled": True, "threshold": 30, "cooldown_minutes": 30,
                "count": 30, "mode": "offline", "max_auto": 100,
                "bank_id": "bank_test", "stage": "小学", "grade": "四年级",
                "subjects": ["数学"],
            }, fake_st, ab_now)
            auto_bank.save_rule({
                "enabled": True, "threshold": 8, "cooldown_minutes": 60,
                "count": 5, "mode": "offline", "max_auto": 50,
                "bank_id": "bank_junior", "stage": "初中", "grade": "八年级",
                "subjects": ["物理", "英语"],
            }, fake_st, ab_now)
            rules = {r["bank_id"]: r for r in auto_bank.load_all(fake_st)}
            check("两个题库各存一条独立规则",
                  len(rules) == 2 and rules["bank_test"]["threshold"] == 30 and
                  rules["bank_junior"]["threshold"] == 8 and
                  rules["bank_junior"]["subjects"] == ["物理", "英语"],
                  str({k: r["threshold"] for k, r in rules.items()}))

            rule1 = auto_bank.load_rule(fake_st, "bank_test")
            check("没人答过题时整库都是新题",
                  auto_bank.fresh_count(fake_st, rule1) == 20)
            check("保存设置后先进入冷却，缺题也不会立刻触发",
                  auto_bank.fresh_count(fake_st, rule1) < rule1["threshold"]
                  and not auto_bank.due(fake_st, rule1, ab_now))
            for q in seed[:18]:            # 孩子答掉 18 道，只剩 2 道新题
                learning.record_answer("bank_test", q, True)
            check("答过的题不再算新题",
                  auto_bank.fresh_count(fake_st, rule1) == 2)
            for q in seed[:3]:             # 别的题库（人）做过的题不算数
                learning.record_answer("bank_other", q, True)
            check("别的题库做过的题不算这个题库的「新题」",
                  auto_bank.fresh_count(fake_st, rule1) == 2)
            learning.clear("bank_other")
            rule2 = auto_bank.load_rule(fake_st, "bank_junior")
            check("初中库新题充足（阈值 8）不触发，与小学库互不影响",
                  not auto_bank.due(fake_st, rule2, ab_now))

            rule1["next_run"] = ab_now - 1        # 冷却已结束
            auto_bank._save_doc({"version": 2,
                                 "rules": [rule1, rules["bank_junior"]]})
            rule1 = auto_bank.load_rule(fake_st, "bank_test")
            check("新题低于阈值且冷却结束，对守护线程可见",
                  auto_bank.due(fake_st, rule1, ab_now))
            rec = auto_bank.run_once(fake_st, rule1, "auto", ab_now)
            check("守护线程自动补题入库，全程无需人工操作",
                  rec["ok"] and rec["reason"] == "auto" and rec["added"] >= 1,
                  "生成 %s，入库 %s" % (rec["generated"], rec["added"]))
            check("每次按设定数量生成（缺 28 道也出满 30 道）",
                  rec["generated"] == 30, "生成 %s 道" % rec["generated"])
            after = auto_bank.load_rule(fake_st, "bank_test")
            check("执行后进入冷却并留下自动触发记录",
                  after["next_run"] - ab_now == 30 * 60 and
                  bool(after["runs"]) and
                  after["runs"][0]["reason"] == "auto")
            check("补完后新题回到不低于阈值",
                  auto_bank.fresh_count(fake_st, after) >= 30,
                  "新题 %s 道" % auto_bank.fresh_count(fake_st, after))
            check("冷却期内即使缺题也不触发",
                  not auto_bank.due(fake_st, after, ab_now + 60))
            check("冷却结束但新题充足也不触发",
                  not auto_bank.due(fake_st, after, ab_now + 3600))
            check("题库里出现自动来源的新题",
                  any(str(q.get("source") or "").startswith("auto-")
                      for q in fake_st.bank("bank_test")["questions"]))
            check("只写目标题库，另一个题库纹丝不动",
                  len(fake_st.bank("bank_junior")["questions"]) == 15)
            ab_status = auto_bank.status(fake_st, ab_now)
            check("状态卡按题库分行，两库阈值各是各的",
                  {b["bank_id"]: b["threshold"]
                   for b in ab_status["banks"]} ==
                  {"bank_test": 30, "bank_junior": 8})
            check("运行记录合并展示且带题库名",
                  len(ab_status["runs"]) >= 1 and
                  bool(ab_status["runs"][0]["bank_name"]))
            for q in seed[18:]:           # 又答掉剩下的 2 道原始题
                learning.record_answer("bank_test", q, True)
            # 3.14.4 起一次自动触发就出满 30 道，新题会超过阈值；再多答几道
            # 自动题把「未做过」压到阈值以下，才验证得到「冷却拦住」。
            auto_new = [q for q in fake_st.bank("bank_test")["questions"]
                        if str(q.get("source") or "").startswith("auto-")][:5]
            for q in auto_new:
                learning.record_answer("bank_test", q, True)
            check("缺题但冷却未结束，仍不触发",
                  auto_bank.fresh_count(fake_st, after) < after["threshold"]
                  and not auto_bank.due(fake_st, after, ab_now + 60))
            later2 = ab_now + 31 * 60
            check("冷却结束后缺题状态会再次触发",
                  auto_bank.due(
                      fake_st, auto_bank.load_rule(fake_st, "bank_test"), later2))

            # 初中库也走一遍：答空 → 冷却结束 → 按它自己的科目出题
            for q in seed_j:
                learning.record_answer("bank_junior", q, True)
            jr = auto_bank.load_rule(fake_st, "bank_junior")
            check("初中库答空后低于它自己的阈值，但仍在冷却期内",
                  auto_bank.fresh_count(fake_st, jr) == 0 and
                  not auto_bank.due(fake_st, jr, ab_now))
            jr["next_run"] = ab_now - 1
            auto_bank._save_doc({"version": 2, "rules":
                                 [auto_bank.load_rule(fake_st, "bank_test"), jr]})
            jr = auto_bank.load_rule(fake_st, "bank_junior")
            check("初中库冷却结束后也会触发",
                  auto_bank.due(fake_st, jr, ab_now))
            rec2 = auto_bank.run_once(fake_st, jr, "auto", ab_now)
            junior_added = [q for q in fake_st.bank("bank_junior")["questions"]
                            if str(q.get("source") or "").startswith("auto-")]
            check("初中库按它自己的规则补题（科目对、量受它自己的上限约束）",
                  rec2["ok"] and rec2["generated"] == 5 and
                  len(junior_added) == 5 and
                  all(q.get("subject") in ("物理", "英语") for q in junior_added),
                  "生成 %s 道" % rec2["generated"])
            check("初中库执行后进入它自己的冷却（60 分钟）",
                  auto_bank.load_rule(fake_st, "bank_junior")["next_run"] -
                  ab_now == 60 * 60)

            # 3.12.0：老数据（3.11.0 及以前）题库里没有放行规则 →
            # 继承当时的全局设置，升级后判卷行为与升级前完全一致。
            with open(store.RUNTIME_PATH, "w", encoding="utf-8") as f:
                json.dump({"version": 3, "banks": [
                    {"id": "bank_old", "name": "老题库", "enabled": True,
                     "devices": [], "tiers": [{"questions": 1, "minutes": 30}],
                     "questions": seed}],
                    "settings": {"pass_mode": "strict", "pass_rate_percent": 70,
                                 "wrong_add_questions": 5},
                    "schedules": {}}, f, ensure_ascii=False)
            legacy_st = store.Store()
            lb = legacy_st.bank("bank_old")
            check("老题库自动继承全局放行规则（升级不改行为）",
                  lb["pass_mode"] == "strict" and
                  lb["pass_rate_percent"] == 70 and
                  lb["wrong_add_questions"] == 5,
                  "%s / %s%% / %s" % (lb["pass_mode"],
                                      lb["pass_rate_percent"],
                                      lb["wrong_add_questions"]))
        finally:
            store.RUNTIME_PATH = old_rt
    finally:
        learning.STATE, learning.PATH = old_l
        ai_bank.STATE, ai_bank.CONFIG_PATH = old_a
        auto_bank.STATE, auto_bank.PATH = old_ab
        shutil.rmtree(tmp, ignore_errors=True)

    # ---- 3.6.0 前端静态检查 ----
    check("后台提供 API Key 密码框并说明只存 state/ai.json",
          'id="ai-key" type="password"' in admin_html and
          "state/ai.json" in admin_html and "sk-****" in admin_html)
    # 3.23.0：AI 连接配置合并到「系统设置」
    def _card_end(html, marker):
        i = html.index(marker)
        k, depth = i, 0
        while k < len(html):
            m = re.search(r"<div\b|</div>", html[k:])
            if not m:
                return -1
            st, en = k + m.start(), k + m.end()
            if html[st:st + 4] == "<div":
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    return en
            k = en
        return -1

    _st_end = _card_end(admin_html, '<div id="tab-settings"')
    _ai_start = admin_html.index('<div id="tab-ai"')
    _ai_end = _card_end(admin_html, '<div id="tab-ai"')
    _key_at = admin_html.index('id="ai-key"')
    check("AI 连接配置（API Key）在「系统设置」里，不在 AI 出题页（3.23.0）",
          "AI 出题连接" in admin_html and
          _key_at < _st_end and not (_ai_start < _key_at < _ai_end) and
          "el('ai-goset').onclick" in admin_html and
          "if (name === 'settings') {" in admin_html and
          "loadAiConfig();" in admin_html and
          "loadTizhuangStatus();" in admin_html,
          "ai-key@%s settings@end%s ai@%s~%s" % (_key_at, _st_end, _ai_start, _ai_end))
    check("AI 出题页提示去系统设置配置 Key",
          "AI 出题连接" in admin_html and "系统设置" in admin_html and
          'id="ai-goset"' in admin_html and "el('ai-goset').onclick" in admin_html)
    check("后台有 AI 出题与学情两个页签",
          all(w in admin_html for w in
              ("tabbtn-ai", "tab-learning", "ai-scope-line", "ai-preview",
               "learn-cards", "learn-detail")))
    check("后台调用全部 AI/学情接口",
          all(("/api/admin/ai/" + w) in admin_html for w in
              ("config", "test", "generate", "apply")) and
          "/api/admin/learning" in admin_html)
    check("出题范围只在管理对象上填地区/学段/年级，教材与进度自动推断（3.25.0）",
          all(w in admin_html for w in
              ("bank-region", "bank-stage", "bank-grade", "bank-progress")) and
          "/api/admin/progress?bank=" in admin_html and
          "bank-textbook" not in admin_html and
          "bank-prog-auto" not in admin_html and "bank-scope" not in admin_html and
          "ai-stage" not in admin_html and "ai-grade" not in admin_html and
          "ai-textbook" not in admin_html)
    check("答题页显示知识点与本轮重点", "q.topic" in index_html and
          "本轮重点练习" in index_html)

    # ---- 3.6.1：AI 预览题目必须可见 ----
    # 题库列表用 .qbody{display:none} 做折叠；预览卡片若沿用同名类且未覆盖，
    # 题目正文会整块被隐藏（只剩勾选框）。两条规则缺一不可。
    check("题库折叠样式限定在 .qcard 内",
          bool(re.search(r"\.qcard\s*>\s*\.qbody\s*\{[^}]*display\s*:\s*none", admin_html)) and
          ".qcard.open > .qbody" in admin_html)
    check("AI 预览题目正文强制可见",
          bool(re.search(r"\.qprev\s+\.qbody\s*\{[^}]*display\s*:\s*block", admin_html)))

    # ---- 3.10.0 自动补题（每库一套规则的阈值触发）----
    with open(os.path.join(BASE, "server.py"), encoding="utf-8") as f:
        server_html = f.read()
    with open(os.path.join(BASE, "Dockerfile"), encoding="utf-8") as f:
        dockerfile = f.read()
    with open(os.path.join(BASE, "learning.py"), encoding="utf-8") as f:
        learning_src = f.read()
    check("组卷按四层优先级取题（错题/新题/毕业错题/已会题）",
          "PICK_RATIOS = (0.20, 0.70, 0.05, 0.05)" in learning_src and
          "def _quotas" in learning_src and
          "shortfall" in learning_src and
          "_weak_order" in learning_src and
          "四层优先级" in server_html)
    check("组卷仍保留弱项加权与单知识点上限",
          "_weighted_pick" in learning_src and
          "topic_cap" in learning_src and
          "_enforce_topic_cap" in learning_src)
    check("服务端守护线程逐库检查、逐库补题",
          "def auto_bank_worker" in server_html and
          "target=auto_bank_worker" in server_html and
          "for rule in auto_bank.load_all(STORE)" in server_html and
          "auto_bank.due(STORE, rule)" in server_html and
          'run_once(STORE, rule, "auto")' in server_html)
    check("新模块已纳入镜像", "auto_bank.py" in dockerfile)
    check("AI 出题与自动出题合并为一页（手动/自动切换）",
          all(w in admin_html for w in
              ("ai-mode-manual", "ai-mode-auto", "ai-manual-sec", "ai-auto-sec",
               "function setAiMode(", "auto-enabled", "auto-threshold",
               "auto-cooldown", "auto-count", "auto-bank",
               "auto-max", "auto-run", "auto-runs",
               "auto-remove")) and
          "tabbtn-auto" not in admin_html and 'id="tab-auto"' not in admin_html and
          "auto-stage" not in admin_html and "auto-grade" not in admin_html and
          "auto-frequency" not in admin_html and "auto-time" not in admin_html)
    check("后台调用自动出题配置/试跑/删除/清空接口",
          all(w in admin_html for w in
              ("/api/admin/auto-bank/run", "/api/admin/auto-bank/clear",
               "/api/admin/auto-bank/remove",
               "saveAutoBank", "runAutoBank", "removeAutoRule",
               "refreshAutoStatus")))
    ab_refresh = re.search(r"function refreshAutoStatus\(\)[\s\S]*?\n  }",
                           admin_html)
    check("自动出题定时刷状态不覆盖正在编辑的表单",
          bool(ab_refresh) and "renderAutoBank" not in ab_refresh.group(0) and
          "renderAutoStatus" in ab_refresh.group(0))
    check("题库下拉切换时重新装填该库的表单",
          "renderAutoRuleForm" in admin_html and
          "el('auto-bank').onchange" in admin_html and
          "bank_id: currentAutoBank()" in admin_html)
    check("状态卡只显示当前管理对象（3.26.0）",
          "<th>管理对象</th><th>自动出题</th>" in admin_html and
          "currentAutoBank()" in admin_html and
          "b.bank_id === _curBank" in admin_html and
          "b.configured" in admin_html)
    check("自动补题以顶栏管理对象为准，不被隐藏下拉旧值带偏（3.28.0）",
          "return currentBankId || el('auto-bank').value" in admin_html and
          "var cur = currentAutoBank();" in admin_html)
    check("运行记录只显示当前管理对象",
          "③ 最近运行记录（当前管理对象）" in admin_html and
          "r.bank_id === _curBank" in admin_html)

    # ---- 3.9.0 出题科目多选 ----
    check("科目改成多选控件（不再是单选下拉）",
          bool(re.search(r'<div id="ai-subject"[^>]*class="chips"', admin_html)) and
          bool(re.search(r'<div id="auto-subject"[^>]*class="chips"', admin_html)) and
          '<select id="ai-subject"' not in admin_html and
          '<select id="auto-subject"' not in admin_html)
    check("前端按勾选框读写科目数组",
          "function subjectChips(" in admin_html and
          "function subjectPick(" in admin_html and
          "subjects: subs" in admin_html and
          "box.querySelectorAll('input')" in admin_html)
    check("至少勾一个科目才允许出题/保存",
          admin_html.count("请至少勾选一个科目") >= 2,
          str(admin_html.count("请至少勾选一个科目")))

    # ---- 3.12.0 放行规则：按题库配置（答错加题 + 正确率达标）----
    check("放行规则放在「题库」页签，且每档可单独设置，不再是全局设置",
          "每档可以单独设放行正确率" in admin_html and
          'id="tier-list"' in admin_html and
          "tier-rule" in admin_html and
          all(w in admin_html for w in
              ('id="bank-pass-mode"', 'id="bank-pass-rate"',
               'id="bank-wrong-add"',
               "pass_mode: el('bank-pass-mode').value",
               "pass_rate_percent: Number(el('bank-pass-rate').value)",
               "wrong_add_questions: Number(el('bank-wrong-add').value)")) and
          'id="pass-mode"' not in admin_html and
          'id="wrong-add"' not in admin_html)
    check("切换题库时回填该题库自己的放行规则",
          "el('bank-pass-mode').value = b.pass_mode" in admin_html and
          "el('bank-pass-rate').value = b.pass_rate_percent" in admin_html and
          "el('bank-wrong-add').value = b.wrong_add_questions" in admin_html)
    check("判卷支持两种模式且默认正确率放行",
          'value="rate">正确率达到阈值就放行' in admin_html and
          'value="strict">一轮全部答对才放行' in admin_html)
    check("服务端按题库规则判卷（开答时把规则快照进本轮）",
          '"pass_rule": pass_rule(bank)' in server_html and
          'sess.get("pass_rule")' in server_html and
          "added_questions" in server_html and
          "accuracy_percent" in server_html and
          "correct_n * 100 >= rate * total" in server_html)
    check("答错加题只挑本轮没出过的题",
          "sess[\"bank_id\"]" in server_html and
          "x[\"id\"] not in used" in server_html)
    check("答题页展示加题提示与正确率结算",
          "本轮加做" in index_html and "正确率" in index_html and
          "本轮正确率" in index_html and
          "passRuleText" in index_html and
          "if (d.total) S.total = d.total" in index_html)
    check("答题页按所选设备的题库显示放行规则",
          "function ruleOf(t)" in index_html and
          "(t && t.pass_rule)" in index_html and
          "passRuleText(t)" in index_html and
          "即可放行" in index_html)

    # ---- 3.14.0 限制方式：限速（不切断外网，答对解除）----
    lr = store.validate_limit_rule({})
    check("限制方式默认断网 + 限速默认 20KB/s",
          lr == {"limit_mode": "block", "throttle_kbps": 20}, str(lr))

    def _raises(fn, *a, **kw):
        try:
            fn(*a, **kw)
        except store.StoreError:
            return True
        except Exception:
            return True
        return False

    check("限制方式非法值会被拒绝",
          _raises(store.validate_limit_rule, {"limit_mode": "bogus"}) and
          _raises(store.validate_limit_rule, {"throttle_kbps": 0}) and
          _raises(store.validate_limit_rule, {"throttle_kbps": "abc"}))
    check("题库校验带出限制方式字段",
          store.validate_bank(dict(TEST_BANK, limit_mode="throttle",
                                   throttle_kbps=250)).get("limit_mode")
          == "throttle")

    mock_ad = router_adapter.MockAdapter({}, lambda m: None)
    mock_ad.set_limit("AA:BB:CC:DD:EE:FF", 250, 250)
    check("mock 适配器记录限速",
          mock_ad.limit_of("aa:bb:cc:dd:ee:ff") == {"down": 250, "up": 250})
    mock_ad.set_limit("AA:BB:CC:DD:EE:FF", 0, 0)
    check("mock 适配器解除限速",
          mock_ad.limit_of("aa:bb:cc:dd:ee:ff") == {"down": 0, "up": 0})

    # 3.14.3：路由器限速单位就是 KB/s（复测推翻 3.14.1 的 Mbps 结论），
    # 这一层不做换算——下发 20 就必须是 20，回读的 downmax 也是 KB/s。
    cap = {}
    mw = router_adapter.MiWifiAdapter(
        {"base_url": "http://127.0.0.1", "admin_password": "x", "stok": "s",
         "dry_run": False}, lambda m: None)
    mw.ensure_qos = lambda: {"status": {"on": 1, "mode": 3}}

    def _fake_qos_call(path, params=None, method="GET"):
        cap["path"], cap["params"], cap["method"] = path, params, method
        return {"code": 0}

    mw._qos_call = _fake_qos_call
    mw.set_limit("aa:bb:cc:dd:ee:02", 20, 20)
    sent = json.loads((cap.get("params") or {}).get("data") or "[]")
    check("限速下发按 KB/s 原样（20 不能再被换算成 1）",
          sent and sent[0].get("maxdown") == "20" and
          sent[0].get("maxup") == "20", str(sent))
    mw.qos_info = lambda: {"list": [
        {"mac": "AA:BB:CC:DD:EE:03", "qos": {"downmax": 20, "upmax": 20}}]}
    check("限速回读按 KB/s 原样（20 不能回成 125）",
          mw.limit_of("aa:bb:cc:dd:ee:03") == {"down": 20, "up": 20})
    check("适配层不再有 Mbps 换算函数",
          not hasattr(router_adapter, "kbps_to_router_mbps") and
          not hasattr(router_adapter, "router_mbps_to_kbps"))

    _lim_mac = "aa:bb:cc:dd:ee:01"
    _thr_bank = {"limit_mode": "throttle", "throttle_kbps": 250}
    # 接线用例用 Mock 跑：真适配器按假 MAC 下发后 qos_info 里查不到这台
    # 「设备」（不在路由器设备列表），limit_of 恒为 0，用例会误报。
    _saved_adapter = srv.ADAPTER
    srv.ADAPTER = router_adapter.MockAdapter({}, lambda m: None)
    mode = srv.restrict_mac(_lim_mac, _thr_bank, "自检")
    check("到点按限制方式改成限速（不断网）",
          mode == "throttle" and
          srv.ADAPTER.limit_of(_lim_mac)["down"] == 250)
    srv.release_mac(_lim_mac, _thr_bank)
    check("答对后解除限速",
          srv.ADAPTER.limit_of(_lim_mac)["down"] == 0)
    mode = srv.restrict_mac(_lim_mac, {"limit_mode": "block"}, "自检")
    check("断网模式仍然走 set_wan 断开",
          mode == "block" and srv.ADAPTER.limit_of(_lim_mac)["down"] == 0)
    srv.release_mac(_lim_mac, {"limit_mode": "block"})
    check("断网模式放行也顺手清残留限速",
          srv.ADAPTER.limit_of(_lim_mac)["down"] == 0)
    srv.ADAPTER = _saved_adapter

    # 前面的「退出登录」用例已经注销过，这里重新登录再做后台接口检查
    admin("/api/admin/login", {"password": CFG["server"].get("admin_password", "")})
    code, saved = admin("/api/admin/bank", {
        "name": "限制方式自检库",
        "tiers": [{"questions": 1, "minutes": 10}],
        "devices": [],
        "questions": [TEST_BANK["questions"][0]],
        "pass_mode": "strict",
        "pass_rate_percent": 80,
        "wrong_add_questions": 0,
        "limit_mode": "throttle",
        "throttle_kbps": 250,
    })
    ok_bank = (code == 200 and saved.get("bank", {}).get("limit_mode") == "throttle"
               and saved.get("bank", {}).get("throttle_kbps") == 250)
    check("后台保存「限制方式=限速」并回读", ok_bank,
          str(saved.get("detail", ""))[:40])
    code, bad = admin("/api/admin/bank", dict(
        TEST_BANK, limit_mode="throttle", throttle_kbps=0))
    check("非法限速值被后台拒绝", code == 400, (bad.get("detail") or "")[:30])
    if ok_bank:
        admin("/api/admin/bank/delete", {"id": saved["bank"]["id"]})

    check("后台题库页有「限制方式」配置",
          'id="bank-limit-mode"' in admin_html and
          'id="bank-throttle"' in admin_html and
          "limit_mode: el('bank-limit-mode').value" in admin_html and
          "throttle_kbps: Number(el('bank-throttle').value)" in admin_html and
          "el('bank-limit-mode').value = b.limit_mode" in admin_html)
    check("后台设备页按限制方式显示限速/解除限速",
          "function deviceLimit(" in admin_html and
          "/api/admin/device/limit" in admin_html and
          "bOff.textContent = lm ? '限速' : '断网'" in admin_html and
          "limit_mode === 'throttle'" in admin_html)
    check("手动限速先弹窗让家长选速度（3.14.2）",
          "function deviceLimitPrompt(" in admin_html and
          "deviceLimitPrompt(d)" in admin_html and
          "单位 KB/s" in admin_html,
          "不能再直接套题库默认值就限速")
    check("弹窗/输入框默认 20 KB/s（3.14.3）",
          "Number(device.throttle_kbps) || 20" in admin_html and
          'id="bank-throttle" type="number" min="1" max="1000000" value="20"'
          in admin_html and
          "throttle_kbps : 20" in admin_html)
    check("不再声称路由器最小 1 Mbps（3.14.3 纠正）",
          "路由器最小限速 1 Mbps" not in admin_html and
          "路由器最小值" not in admin_html and
          "按路由器最小 1 Mbps 生效" not in admin_html)
    check("答题页提示限速模式",
          "function limitText(t)" in index_html and
          "限速模式" in index_html and "解除限速" in index_html)
    check("服务端把限制方式接进放行/回收链路",
          "def restrict_mac(" in server_html and
          "def release_mac(" in server_html and
          "release_mac(mac, STORE.bank(bank_id)" in server_html and
          "restrict_mac(mac, STORE.bank_for_mac(mac)" in server_html and
          'ADAPTER.set_limit(mac, rule["kbps"], rule["kbps"])' in server_html)
    check("服务端问卷下发限制方式",
          '"limit_rule": limit_rule()' in server_html and
          '"limit_rule": rule,' in server_html and
          '"limit_rule": limit_rule({"limit_mode": t.get("limit_mode")' in server_html and
          "ADAPTER.limit_of(mac)" in server_html)
    with open(os.path.join(BASE, "router_adapter.py"), encoding="utf-8") as f:
        adapter_src = f.read()
    check("限速先确保 QoS 开启且总带宽已设（3.14.1 修复，保留）",
          "self.ensure_qos()" in adapter_src and
          '"maxup": str(up)' in adapter_src and
          '"maxdown": str(down)' in adapter_src and
          "QOS_BAND_PATH" in adapter_src and
          "已补设总带宽" in adapter_src,
          "ensure_qos/band/原样下发三处缺一不可")
    check("手动解除限速不看题库模式直接清零（3.14.1 修复）",
          "清残留限速" in server_html and
          "按模式走会漏清" in server_html)

    # ---- 3.20.0 导航按「管理对象」组织 ----
    check("错题分析列表改成卡片式排版（3.37.2）",
          ".mk-item {" in admin_html and ".mk-badge {" in admin_html and
          ".mk-opt {" in admin_html and ".mk-meta {" in admin_html and
          'class="mk-item"' in admin_html and 'class="mk-badge"' in admin_html and
          'class="mk-opt' in admin_html)
    check("错题分析页 + 学生错题本入口 + 换题回到顶部（3.36.0）",
          "function loadMistakes(" in admin_html and
          "function renderMistakes(" in admin_html and
          'id="tabbtn-mistakes"' in admin_html and
          'id="tab-mistakes"' in admin_html and
          "错题原因与建议" in admin_html and
          "window.scrollTo(0, 0);" in index_html and
          'href="/mistakes"' in index_html)
    check("答题页进度条/题目信息/操作提示移到底部（3.46.0）",
          index_html.index('id="main"') < index_html.index('id="progress"') <
          index_html.index('id="chips"') < index_html.index('id="answer-hint"') and
          "el('chips').style.display = show ? 'flex' : 'none';" in index_html and
          "el('answer-hint').style.display = show ? 'block' : 'none';" in index_html and
          "el('progress').style.display = 'none';" in index_html)
    _corr_at = index_html.find("if (d.correct) {")
    _corr_seg = index_html[_corr_at:_corr_at + 300] if _corr_at >= 0 else ""
    check("答题页单选/判断选中即提交、答对立刻进入下一题（3.51.0）",
          "选中答案就提交" in index_html and
          "S.picked = [idx];" in index_html and
          "        submit();" in index_html and
          "if (d.correct) {" in index_html and
          "nextQuestion();" in _corr_seg and
          "setTimeout" not in _corr_seg and
          "elapsed_ms" in index_html and
          "S.shownAt = Date.now();" in index_html and
          "单选 / 判断：点一下选项就直接提交" in index_html)
    check("后台反馈列表展示 AI 审核结果与重新分析按钮（3.50.9）",
          "aiAuditCell" in admin_html and "重新分析" in admin_html and
          "AI 审核" in admin_html and "feedback/reanalyze" in admin_html and
          "查看 AI 分析" in admin_html)
    check("学情页有学科分析 / 错题编辑 / 题目反馈（3.34.0）",
          "学科分析" in admin_html and "最需要加强" in admin_html and
          callable(getattr(learning, "subject_stats", None)) and
          callable(getattr(learning, "patch_wrong", None)) and
          "data-qedit" in admin_html and "function openQuestionEditor(" in admin_html and
          "题目反馈" in admin_html and "function loadFeedback(" in admin_html and
          "id=\"qedit-mask\"" in admin_html and
          "/api/feedback" in index_html and "这题是不是出错了" in index_html and
          "function addDispute(" in index_html and
          "note: ''" in index_html and "已反馈，后台会自动审核这道题" in index_html and
          "这里只显示<b>当前管理对象</b>的反馈" in admin_html and
          "loadFeedback()" in admin_html and
          "/api/admin/feedback' + (bid ?" in admin_html)
    check("题目卡片显示做过/对/错次数 + 学习统计图表（3.47.0）",
          "function loadQuestionStats(" in admin_html and
          "做过 ' + qs.total + ' 次 · 对 '" in admin_html and
          "function loadLearningStats(" in admin_html and
          "function trendSvg(" in admin_html and
          "function subjectsSvg(" in admin_html and
          'id="lstat-range"' in admin_html and
          'id="lstat-trend"' in admin_html and
          'id="lstat-subjects"' in admin_html and
          'data-range="day"' in admin_html and 'data-range="week"' in admin_html and
          'data-range="month"' in admin_html and "学习统计" in admin_html)
    check("动态生成的说明也会收进小 i 图标（3.45.0）",
          "function addInfoPanel(" in admin_html and
          "function collectNotes(" in admin_html and
          "collectNotes(box);" in admin_html and
          "只显示当前还有错题的学科" in admin_html and
          "最需要加强" in admin_html and
          "heading.nextElementSibling" in admin_html and
          "while (ref && !/^H[23]$/.test(ref.tagName))" in admin_html)
    check("说明小 i 图标点一次就展开（3.44.1）",
          ".notes-panel.open { display:block; }" in admin_html and
          "panel.classList.toggle('open');" in admin_html and
          "panel.style.display" not in admin_html)
    check("设置页可选择免密进入后台的手机（3.48.0）",
          "免密进入后台的手机" in admin_html and
          'id="trusted-list"' in admin_html and
          'id="trusted-save"' in admin_html and
          "function loadTrustedDevices(" in admin_html and
          "function saveTrustedDevices(" in admin_html and
          "admin_trusted" in admin_html)
    check("说明收进标题旁的小 i 图标，点击才展开（3.44.0）",
          ".info-btn {" in admin_html and ".notes-panel {" in admin_html and
          "function buildInfoPanels(" in admin_html and
          "buildInfoPanels();" in admin_html and
          "node.classList.contains('hint') && !node.id" in admin_html and
          'id="bank-progress-box"' in admin_html and
          'id="tz-status-box"' in admin_html and
          'id="ai-scope-box"' in admin_html and
          "details.note" not in admin_html)
    check("学情页可按学科删除错题记录（3.39.0）",
          callable(getattr(learning, "delete_wrong_by_subject", None)) and
          "data-delsub" in admin_html and
          "/api/admin/learning/wrong/delete" in admin_html)
    check("题目搜索匹配整道题（题干/选项/答案/解析/知识点/章节/题号，3.38.0）",
          "function questionHaystack(" in admin_html and
          "if (Array.isArray(q.options)) parts = parts.concat(q.options);" in admin_html and
          "parts.push(answerTextOf(q));" in admin_html and
          "terms.every(function (t) { return hay.indexOf(t) >= 0; })" in admin_html and
          "搜索整道题" in admin_html)
    check("题目卡片显示知识点/章节并标已学未学（3.33.0）",
          "function qScopeTag(" in admin_html and
          "function qScopeBits(" in admin_html and
          "function learnedChapterMap(" in admin_html and
          "function topicLabel(" in admin_html and
          "已学" in admin_html and "未学" in admin_html and
          "知识点（主要考点）" in admin_html and
          "loadBankProgress(currentBankId);" in admin_html)
    check("题目页有「从题庄题库导入」，设置页有题庄 License（3.32.0）",
          all(w in admin_html for w in
              ("从题庄题库导入", "id=\"tz-preview\"", "id=\"tz-status\"",
               "id=\"tz-subject\"", "id=\"tz-count\"", "id=\"tz-out\"",
               "id=\"tz-license\"", "id=\"tz-license-save\"", "id=\"tz-license-clear\"",
               "function tzPreview(", "function tzImport(", "function loadTizhuangStatus(")) and
          "loadTizhuangStatus();" in admin_html and
          "已学章节" in admin_html)
    check("页签按管理对象组织（学生信息/题目/AI出题/学习情况/管理设备）",
          "管理对象" in admin_html and
          all(w in admin_html for w in
              ("tabbtn-quiz", "tabbtn-questions", "tabbtn-ai",
               "tabbtn-learning", "tabbtn-devices")) and
          "tabbtn-auto" not in admin_html and
          "学习情况" in admin_html and "管理设备" in admin_html and
          ">学生信息<" in admin_html and
          'id="add-student"' in admin_html and
          "新建学生" in admin_html and
          'id="bank-del"' in admin_html and "删除学生" in admin_html and
          admin_html.index('id="bank-del"') < admin_html.index('<div id="tab-quiz"') and
          "bank-new" not in admin_html and
          "tabbtn-import" not in admin_html and 'id="tab-import"' not in admin_html)
    def _card_end(html, start_marker):
        """返回 start_marker 那个 <div> 的闭合位置（做 div 深度扫描）。"""
        i = html.index(start_marker)
        k, depth = i, 0
        while k < len(html):
            m = re.search(r"<div\b|</div>", html[k:])
            if not m:
                return -1
            st, en = k + m.start(), k + m.end()
            if html[st:st + 4] == "<div":
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    return en
            k = en
        return -1

    _quiz_end = _card_end(admin_html, '<div id="tab-quiz"')
    _obj_at = admin_html.index('id="obj-sel"')
    _obj_win = admin_html[_obj_at:_obj_at + 300]
    check("顶栏「管理对象」下拉是人（题库），不是功能页签（3.22.0）",
          "管理对象" in admin_html and
          "el('obj-sel').onchange = function () { setCurrentBank(" in admin_html and
          "function renderObjSel(" in admin_html and
          "function setCurrentBank(" in admin_html and
          "function syncPersonSelects(" in admin_html and
          "function initialBankId(" in admin_html and
          'value="quiz"' not in _obj_win and
          'value="ai"' not in _obj_win,
          _obj_win[:60].replace("\n", " "))
    check("切换管理对象后页面内容跟着换，页内重复选题库都收起来（3.22.0）",
          "setCurrentBank(el('obj-sel').value)" in admin_html and
          "pickBank(idx, true)" in admin_html and
          "loadLearning(b.id)" in admin_html and
          "renderAutoRuleForm(b.id)" in admin_html and
          ".hidebank { display:none; }" in admin_html and
          admin_html.count("hidebank") >= 5 and
          "管理对象</div>" not in admin_html,
          "hidebank 出现 %s 次" % admin_html.count("hidebank"))

    _qs_end = _card_end(admin_html, '<div id="tab-questions"')
    check("题目单独一页：题目/导入/内置题库都在「题目」卡片内（3.25.0）",
          'id="tabbtn-questions"' in admin_html and
          'id="tab-questions"' in admin_html and
          "function switchTab(" in admin_html and
          "name === 'questions'" in admin_html and
          _qs_end > admin_html.index('id="imp-text"') and
          _qs_end > admin_html.index('id="builtin-append"') and
          _quiz_end < admin_html.index('id="imp-text"') and
          'id="open-settings"' in admin_html and
          "switchTab('settings')" in admin_html,
          "题目卡片结束@%s，导入@%s" % (_qs_end, admin_html.index('id="imp-text"')))
    _learn_end = _card_end(admin_html, '<div id="tab-learning"')
    check("错题分析卡片是独立页签、不嵌在学习情况卡片里（3.37.1）",
          'id="tabbtn-mistakes"' in admin_html and
          'id="tab-mistakes"' in admin_html and
          admin_html.index('id="tab-mistakes"') > _learn_end and
          "if (name === 'mistakes') loadMistakes();" in admin_html,
          "学习情况卡片结束@%s，错题分析卡片@%s"
          % (_learn_end, admin_html.index('id="tab-mistakes"')))

    # ---- 3.19.0 错题本下载 ----
    check("学情页有错题本下载入口",
          'id="learn-dl"' in admin_html and 'id="learn-dl-json"' in admin_html and
          "/api/admin/learning/wrong" in admin_html and
          "下载错题本" in admin_html and
          "function setLearnDownload(" in admin_html)

    # ---- 3.18.0 学情按题库（人）：界面与服务端 ----
    check("学情页不再重复统计：卡片是总览，明细只放弱项与错题（3.29.0）",
          "r.rounds || 0" in admin_html and "r.perfect || 0" in admin_html and
          "<h3>薄弱知识点</h3>" in admin_html and
          "<h3>错题本与弱项</h3>" in admin_html and
          "这里不再重复一遍统计数字" in admin_html)
    check("学情页只显示当前管理对象（3.27.0）",
          "r.bank_id === currentBankId" in admin_html and
          "当前管理对象还没有答题记录" in admin_html and
          "这里只显示顶栏选中的管理对象" in admin_html)
    check("学情页按题库（人）展示",
          "选择题库（人）" in admin_html and
          "学情是按「人」算的" in admin_html and
          "'?bank='" in admin_html and
          "bank_id: bid" in admin_html and
          "learn-sel" in admin_html)
    check("AI/自动出题按题库弱项出题（不再选设备）",
          'id="ai-focus"' in admin_html and 'id="auto-focus"' in admin_html and
          "ai-device" not in admin_html and "auto-device" not in admin_html)
    check("服务端学情按题库（人）记账",
          'learning.record_answer(sess["bank_id"]' in server_html and
          'learning.pick_questions(pool, bank["id"], n)' in server_html and
          "learning.migrate_bank_keys(" in server_html)

    for _p, _raw in extra_paths.items():
        try:
            if _raw is None:
                if os.path.exists(_p):
                    os.remove(_p)
            else:
                with open(_p, "wb") as _f:
                    _f.write(_raw)
        except OSError:
            pass

    print("\n结果：%s 项通过，%s 项失败" % (passed, failed))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
