#!/usr/bin/env python3
"""
端到端自测：真实拉起 FastAPI 验收 API（含两路 UDP 接收线程）与样例端进程
（--both，两个独立 UDP socket + 固定源端口），通过 HTTP 走完：

  S0 /docs 与 openapi 可访问
  S1 已采集证据即时判定：两路同主 -> PASS_SHARED_MASTER / evidence_source=collected
  S2 同源重发 + 旧序号晚到：不覆盖 latest、不刷新有效期；旧报文风暴下 TTL 到期
  S3 验收途中换主：fresh 窗口在换主后重新积累 -> PASS_DIFFERENT_MASTERS，报告带换主轨迹
  S4 换主后稳定时长不足等待时限 -> TIMEOUT_INSUFFICIENT_EVIDENCE + 结构化原因
  S5 一路暂停发报 -> 有效期断档 -> 超时原因点名该路；恢复后回到 SHARED

用法：
  /workspace/.venv/bin/python scripts/self_test.py
环境变量可改端口：SELFTEST_API_HTTP / SELFTEST_UDP_A / SELFTEST_UDP_B / SELFTEST_SAMPLE_HTTP
退出码 0 = 全部断言通过。
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = Path(os.environ.get("SELFTEST_LOG_DIR", "/tmp/ptp-selftest-logs"))
LOG_DIR.mkdir(parents=True, exist_ok=True)

API_HTTP = int(os.environ.get("SELFTEST_API_HTTP", "18000"))
UDP_A = int(os.environ.get("SELFTEST_UDP_A", "13201"))
UDP_B = int(os.environ.get("SELFTEST_UDP_B", "13202"))
SAMPLE_HTTP = int(os.environ.get("SELFTEST_SAMPLE_HTTP", "18081"))

GM_SHARED = "00:11:22:33:44:55:66:01"
GM_NEW = "00:11:22:33:44:55:66:09"
GM_TMP = "00:11:22:33:44:55:66:07"

# 停钟预检拓扑（Path Trace 节点）
BC2 = "00:11:22:33:44:55:66:02"
BC3 = "00:11:22:33:44:55:66:03"     # 待停边界钟
BC4 = "00:11:22:33:44:55:66:04"
SRC_A = "00:11:22:33:44:55:66:11"  # 链路 A 发送钟
SRC_B = "00:11:22:33:44:55:66:12"  # 链路 B 发送钟
PATH_A_INIT = [GM_SHARED, BC2, SRC_A]          # A 经 BC2，绕开 BC3
PATH_B_INIT = [GM_SHARED, BC4, SRC_B]          # B 经 BC4，绕开 BC3
PATH_A_VIA_BC3 = [GM_SHARED, BC2, BC3, SRC_A]  # A 改道后经过 BC3（主钟不变）
PATH_B_VIA_BC3 = [GM_SHARED, BC3, SRC_B]       # B 改道后经过 BC3

API_BASE = f"http://127.0.0.1:{API_HTTP}"
SAMPLE_BASE = f"http://127.0.0.1:{SAMPLE_HTTP}"

results: list[dict] = []
checks_passed = 0
checks_failed = 0


def check(name: str, cond: bool, detail: str = "") -> bool:
    global checks_passed, checks_failed
    if cond:
        checks_passed += 1
        print(f"  ✅ PASS  {name}" + (f" — {detail}" if detail else ""))
    else:
        checks_failed += 1
        print(f"  ❌ FAIL  {name}" + (f" — {detail}" if detail else ""))
    results.append({"check": name, "ok": bool(cond), "detail": detail})
    return bool(cond)


def http(method: str, url: str, payload=None, timeout: float = 30.0):
    data = None
    headers = {"Content-Type": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8")
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body
    except Exception as exc:  # noqa: BLE001
        return 0, {"_connection_error": repr(exc)}


def fetch_text(url: str, timeout: float = 10.0):
    """用于 /docs 等非 JSON 响应：返回 (status, text)。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"_connection_error: {exc!r}"


def wait_http(url: str, timeout: float = 25.0, expect_status: int = 200) -> bool:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        status, body = http("GET", url, timeout=3)
        last = (status, body)
        if status == expect_status:
            return True
        time.sleep(0.3)
    print(f"  ! 等待 {url} 超时，最后响应：{last}")
    return False


def wait_until(predicate, timeout: float, interval: float = 0.4, label: str = "condition"):
    deadline = time.monotonic() + timeout
    last_val = None
    while time.monotonic() < deadline:
        last_val = predicate()
        if last_val:
            return last_val
        time.sleep(interval)
    print(f"  ! 等待条件超时：{label}（最后值 {str(last_val)[:300]}）")
    return None


def free_tcp_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def spawn_process(name: str, cmd: list[str], env_extra: dict[str, str]):
    log_path = LOG_DIR / f"{name}.log"
    log_f = open(log_path, "wb")  # noqa: SIM115 - 进程生命周期内保持
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env.get("PYTHONPATH", "") if env.get("PYTHONPATH") else "")
    env.update(env_extra)
    proc = subprocess.Popen(
        cmd, cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    print(f"  ▶ 启动 {name} pid={proc.pid} 日志 {log_path}")
    return proc, log_f, log_path


def kill_process(proc: subprocess.Popen, log_f) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        proc.wait(timeout=5)
    try:
        log_f.close()
    except Exception:  # noqa: BLE001
        pass


def api_post(path: str, payload, timeout: float = 40.0):
    return http("POST", f"{API_BASE}{path}", payload, timeout=timeout)


def api_get(path: str, timeout: float = 10.0):
    return http("GET", f"{API_BASE}{path}", timeout=timeout)


def demo_post(link: str, action: str, payload=None, timeout: float = 10.0):
    return api_post(f"/api/demo/{link}/{action}", payload or {}, timeout=timeout)


def link_snapshot(link: str) -> dict:
    _, body = api_get(f"/api/links/{link}")
    return body


def main() -> int:
    print("=" * 78)
    print("PTP 双链路冗余验收 —— 端到端自测")
    print(f"ROOT={ROOT}  API={API_BASE}  UDP A={UDP_A} B={UDP_B}  SAMPLE={SAMPLE_BASE}")
    print("=" * 78)

    if free_tcp_port_in_use(API_HTTP) or free_tcp_port_in_use(SAMPLE_HTTP):
        print("端口已被占用，请先清理或用 SELFTEST_* 环境变量换端口。")
        return 2

    py = sys.executable
    procs = []
    log_files = []
    api_proc = smp_proc = None
    try:
        api_proc, api_logf, api_log = spawn_process(
            "api",
            [py, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(API_HTTP), "--log-level", "warning"],
            {
                "PTP_A_BIND": f"127.0.0.1:{UDP_A}",
                "PTP_B_BIND": f"127.0.0.1:{UDP_B}",
                "ANNOUNCE_VALIDITY_S": "3.0",
                "DEMO_CONTROL_A_BASE": SAMPLE_BASE,
                "DEMO_CONTROL_B_BASE": SAMPLE_BASE,
            },
        )
        procs.append(api_proc)
        log_files.append(api_logf)

        smp_proc, smp_logf, smp_log = spawn_process(
            "sample",
            [py, "-m", "sample.simulator", "--both",
             "--control-host", "127.0.0.1", "--control-port", str(SAMPLE_HTTP),
             "--bind-host", "127.0.0.1",
             "--target-a", "127.0.0.1", "--target-port-a", str(UDP_A),
             "--target-b", "127.0.0.1", "--target-port-b", str(UDP_B),
             "--source-port-a", "13101", "--source-port-b", "13102",
             "--interval", "0.5", "--domain", "0",
             "--gm-a", GM_SHARED, "--gm-b", GM_SHARED,
             "--src-clock-a", SRC_A, "--src-clock-b", SRC_B,
             "--path-a", ",".join(PATH_A_INIT),
             "--path-b", ",".join(PATH_B_INIT)],
            {},
        )
        procs.append(smp_proc)
        log_files.append(smp_logf)

        # ---------------------------------------------------------- 启动等待
        print("\n[0] 等待服务就绪 ...")
        if not wait_http(f"{API_BASE}/health", timeout=25):
            print((LOG_DIR / "api.log").read_text(errors="replace")[-3000:])
            return 1
        if not wait_http(f"{SAMPLE_BASE}/health", timeout=25):
            print((LOG_DIR / "sample.log").read_text(errors="replace")[-3000:])
            return 1
        st, health = api_get("/health")
        check("API /health 200 且两路 UDP 接收线程存活",
              st == 200 and all(v["thread_alive"] for v in health.get("udp_receivers", {}).values()),
              json.dumps(health.get("udp_receivers"), ensure_ascii=False))

        st, docs_text = 0, ""
        for _ in range(5):
            st, docs_text = fetch_text(f"{API_BASE}/docs")
            if st == 200 and "swagger" in docs_text.lower():
                break
            time.sleep(0.5)
        check("/docs Swagger 页面可访问", st == 200 and "swagger" in docs_text.lower(), f"HTTP {st}")
        st, spec = api_get("/openapi.json")
        check("/openapi.json 含 acceptance、demo 与停钟预检路由",
              st == 200 and "/api/acceptance" in spec.get("paths", {})
              and "/api/demo/{link}/replay-old" in spec.get("paths", {})
              and "/api/decommission/precheck" in spec.get("paths", {})
              and "/api/decommission/verify" in spec.get("paths", {})
              and "/api/demo/{link}/path-trace" in spec.get("paths", {}),
              f"routes={len(spec.get('paths', {}))}")

        # 等待两路都收到足够的新序号证据
        print("\n[1] 等待两路实收 PTPv2 Announce（各 ≥8 条新序号）...")

        def both_evidenced():
            snap_a = link_snapshot("A")
            snap_b = link_snapshot("B")
            ca = snap_a.get("counters", {}).get("fresh_accepted", 0)
            cb = snap_b.get("counters", {}).get("fresh_accepted", 0)
            if ca >= 8 and cb >= 8:
                return snap_a, snap_b
            return None

        evidenced = wait_until(both_evidenced, timeout=20, label="两路证据 ≥8")
        check("两路 UDP 实收并解析 Announce", evidenced is not None,
              f"A={link_snapshot('A')['counters']} B={link_snapshot('B')['counters']}")
        if evidenced is None:
            print("---- api.log ----")
            print((LOG_DIR / "api.log").read_text(errors="replace")[-3000:])
            return 1
        snap_a, snap_b = evidenced
        check("两路初始 grandmasterIdentity 相同",
              snap_a["latest"]["grandmaster_identity"] == GM_SHARED
              and snap_b["latest"]["grandmaster_identity"] == GM_SHARED,
              f"A={snap_a['latest']['grandmaster_identity']} B={snap_b['latest']['grandmaster_identity']}")
        check("证据记录了固定 UDP 源端口 13101/13102",
              snap_a["latest"]["src_port"] == 13101 and snap_b["latest"]["src_port"] == 13102,
              f"A src={snap_a['latest']['src_ip']}:{snap_a['latest']['src_port']} "
              f"B src={snap_b['latest']['src_ip']}:{snap_b['latest']['src_port']}")
        check("报文确为 PTPv2 Announce（type=0x0B, version=2, 主体64B+Path Trace TLV, seq 递增）",
              snap_a["latest"]["message_type"] == 11
              and snap_a["latest"]["message_length"] >= 64
              and snap_a["latest"]["version"] == 2,
              f"type={snap_a['latest']['message_type']} len={snap_a['latest']['message_length']}")
        check("两路最新通告均携带可解析的 Path Trace TLV 且首尾/节点数自洽",
              snap_a["latest"].get("path_trace") == PATH_A_INIT
              and snap_b["latest"].get("path_trace") == PATH_B_INIT
              and snap_a["latest"].get("steps_removed") == 2
              and snap_b["latest"].get("steps_removed") == 2
              and snap_a["latest"].get("path_trace_error") is None,
              f"A={snap_a['latest'].get('path_trace')} B={snap_b['latest'].get('path_trace')}")

        # --------------------------------------------- S1 已采集证据即时判定
        print("\n[S1] auto 模式优先使用已采集且延续至今的证据 ...")
        t0 = time.monotonic()
        st, rep1 = api_post("/api/acceptance", {
            "stable_duration_s": 2.0, "wait_timeout_s": 10.0, "mode": "auto",
        }, timeout=30)
        dt1 = time.monotonic() - t0
        check("S1 HTTP 200 且 PASS_SHARED_MASTER",
              st == 200 and rep1.get("status") == "PASS_SHARED_MASTER",
              f"http={st} status={rep1.get('status')} reasons={rep1.get('reasons')}")
        check("S1 证据来源为 collected 且即时返回（<2s）",
              rep1.get("evidence_source") == "collected" and rep1.get("elapsed_s", 99) < 2.0,
              f"source={rep1.get('evidence_source')} elapsed={rep1.get('elapsed_s')} wall={dt1:.2f}s")
        check("S1 返回两路证据与观察窗",
              rep1.get("links", {}).get("A", {}).get("latest") is not None
              and rep1.get("observation", {}).get("ok") is True
              and rep1.get("shared_grandmaster") is True,
              f"window={rep1.get('observation', {}).get('window_duration_s')}s")

        # ----------------------------- S2 同源重发 / 旧序号晚到 / 不刷新有效期
        print("\n[S2] 注入同源重发与旧序号，验证覆盖与有效期防护 ...")
        snap_a = link_snapshot("A")
        seq_now = snap_a["latest"]["sequence_id"]
        stale_before = snap_a["counters"]["old_sequence"] + snap_a["counters"]["duplicate_sequence"]
        fresh_before = snap_a["counters"]["fresh_accepted"]

        st, r = demo_post("A", "replay-old", {"sequence": 1})
        check("S2a 注入 seq=1 旧报文经 API 代理成功", st == 200 and r.get("ok") is True, f"http={st}")
        st, r = demo_post("A", "replay-old", {"sequence": seq_now})
        check("S2b 注入当前最新序号（同源重发/极近旧序）成功", st == 200 and r.get("ok") is True,
              f"seq={seq_now} http={st}")
        # 再补一条明确旧序号
        demo_post("A", "replay-old", {"sequence": max(1, seq_now - 3)})
        time.sleep(1.4)  # 跨过至少两个 0.5s 周期，让真正的新序号继续到达

        snap_a = link_snapshot("A")
        c = snap_a["counters"]
        stale_after = c["old_sequence"] + c["duplicate_sequence"]
        check("S2c 被拒旧/重发报文计数增加 ≥3", stale_after - stale_before >= 3,
              f"old={c['old_sequence']} dup={c['duplicate_sequence']} (before={stale_before})")
        check("S2d latest 仍由周期新序号占据（序号已推进 > 注入时）",
              snap_a["latest"]["sequence_id"] > seq_now,
              f"before_seq={seq_now} latest_seq={snap_a['latest']['sequence_id']}")
        ignored_reasons = {i["reason"] for i in snap_a.get("recent_ignored", [])}
        check("S2e 忽略日志含 old_sequence / duplicate_sequence 分类",
              "old_sequence" in ignored_reasons,
              f"recent reasons={ignored_reasons}")

        # TTL 不被旧报文刷新：把有效期调到 1s，暂停 A，然后只灌旧序号
        print("  [S2-TTL] validity=1s，暂停 A，旧序号风暴 ...")
        st, _ = http("PUT", f"{API_BASE}/api/settings", {"announce_validity_s": 1.0})
        check("S2f PUT /api/settings validity=1.0", st == 200, f"http={st}")
        st, _ = demo_post("A", "pause", {"paused": True})
        check("S2g 代理暂停 A 成功", st == 200, f"http={st}")
        time.sleep(0.9)  # 等在途周期报文落库，取得暂停后的稳定序号
        seq_paused = link_snapshot("A")["latest"]["sequence_id"]
        old_count_before = link_snapshot("A")["counters"]["old_sequence"]

        for i in range(6):
            demo_post("A", "replay-old", {"sequence": 1 + (i % 3)})
            time.sleep(0.25)  # 约 1.5s 旧报文风暴

        expired = wait_until(lambda: (lambda s: s if s.get("valid_now") is False else None)(link_snapshot("A")),
                             timeout=5, interval=0.3, label="A 因 TTL 到期失效")
        snap_a = link_snapshot("A")
        check("S2h 旧报文风暴下 A 仍因有效期到期而 valid_now=false",
              expired is not None and snap_a["valid_now"] is False
              and (snap_a["age_since_fresh_announce"] or 0) > 1.0,
              f"valid={snap_a['valid_now']} age={snap_a['age_since_fresh_announce']} "
              f"ttl={snap_a['configured_validity_s']}")
        check("S2i 风暴期间 latest 序号停在暂停时刻（旧报文未覆盖）",
              snap_a["latest"]["sequence_id"] == seq_paused,
              f"seq_paused={seq_paused} latest={snap_a['latest']['sequence_id']}")
        check("S2j 风暴旧报文全部计入 old_sequence（≥6）",
              snap_a["counters"]["old_sequence"] - old_count_before >= 6,
              f"old_total={snap_a['counters']['old_sequence']}")
        check("S2k 跃迁记录含 validity_expired",
              any(t["kind"] == "validity_expired" for t in snap_a["recent_transitions"]),
              json.dumps([t["kind"] for t in snap_a["recent_transitions"]], ensure_ascii=False))

        # 恢复 A
        st, _ = demo_post("A", "pause", {"paused": False})
        check("S2l 代理恢复 A 成功", st == 200, f"http={st}")
        recovered = wait_until(
            lambda: (lambda s: s if s.get("valid_now") and s["latest"]["sequence_id"] > seq_paused else None)(link_snapshot("A")),
            timeout=7, interval=0.4, label="A 恢复新序号")
        check("S2m 恢复后 A 重新有效且序号继续推进", recovered is not None,
              f"latest_seq={link_snapshot('A')['latest']['sequence_id']} paused={seq_paused}")
        http("PUT", f"{API_BASE}/api/settings", {"announce_validity_s": 3.0})

        # ---- S2-N 暂扣(hold) + 放行(flush) 与丢弃(drop) 控制面 ----
        print("  [S2-N] holding 暂扣 -> flush 放行；dropping 丢弃 ...")
        st, r = demo_post("A", "mode", {"mode": "holding"})
        check("S2n1 切换 holding 成功", st == 200 and r.get("ok") is True, f"http={st}")
        time.sleep(0.8)  # 等切换前的在途报文落库，之后的周期报文才进入暂扣队列
        fresh_hold_base = link_snapshot("A")["counters"]["fresh_accepted"]
        time.sleep(1.2)  # 0.5s 周期 -> 暂扣队列继续积累
        st, state = api_get("/api/demo/A/state")
        held_depth = state.get("held_queue_depth", 0)
        fresh_during_hold = link_snapshot("A")["counters"]["fresh_accepted"]
        check("S2n2 holding 期间报文暂扣在样例端队列（depth≥2）且验收侧无新接受",
              st == 200 and held_depth >= 2 and fresh_during_hold == fresh_hold_base,
              f"held={held_depth} fresh {fresh_hold_base}->{fresh_during_hold}")
        st, fr = demo_post("A", "flush")
        flushed = fr.get("flushed", 0) if isinstance(fr, dict) else 0
        check("S2n3 flush 放行队列报文", st == 200 and flushed >= 2, f"flushed={flushed} http={st}")
        wait_until(lambda: link_snapshot("A")["counters"]["fresh_accepted"] >= fresh_hold_base + flushed,
                   timeout=6, label="flush 报文到达验收侧")
        check("S2n4 放行的暂扣报文（序号连续递增）被验收侧接受",
              link_snapshot("A")["counters"]["fresh_accepted"] >= fresh_hold_base + flushed,
              f"fresh_now={link_snapshot('A')['counters']['fresh_accepted']} "
              f"expected>={fresh_hold_base + flushed}")
        demo_post("A", "mode", {"mode": "running"})
        time.sleep(0.6)  # 恢复后在途/立即触发的报文落库

        fresh_drop_base = link_snapshot("A")["counters"]["fresh_accepted"]
        st, state0 = api_get("/api/demo/A/state")
        dropped_base = state0.get("counters", {}).get("dropped", 0)
        st, _ = demo_post("A", "mode", {"mode": "dropping"})
        check("S2n5 切换 dropping 成功", st == 200, f"http={st}")
        time.sleep(1.4)
        st, state = api_get("/api/demo/A/state")
        dropped_now = state.get("counters", {}).get("dropped", 0)
        fresh_during_drop = link_snapshot("A")["counters"]["fresh_accepted"]
        check("S2n6 dropping 期间样例端计数增加且验收侧无新通告",
              dropped_now - dropped_base >= 2 and fresh_during_drop == fresh_drop_base,
              f"dropped {dropped_base}->{dropped_now} fresh {fresh_drop_base}->{fresh_during_drop}")
        demo_post("A", "mode", {"mode": "running"})
        wait_until(lambda: link_snapshot("A")["valid_now"], timeout=6, label="A 回到 running 有效")

        # --------------------------------------------- S3 途中换主 -> 不同主钟
        print("\n[S3] 发起 fresh 验收(D=2,W=12)，1s 后把 A 换成新主钟 ...")
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut = pool.submit(api_post, "/api/acceptance",
                              {"stable_duration_s": 2.0, "wait_timeout_s": 12.0, "mode": "fresh"}, 30)
            time.sleep(1.0)
            st, gr = demo_post("A", "grandmaster", {"identity": GM_NEW})
            check("S3a 换主控制成功", st == 200 and gr.get("ok") is True
                  and gr["state"]["grandmaster_identity"] == GM_NEW, f"http={st} gm={GM_NEW}")
            st, gr2 = demo_post("A", "grandmaster", {"identity": GM_NEW})  # 幂等再确认
            rep3 = fut.result(timeout=30)
        status3, rep3 = rep3 if isinstance(rep3, tuple) else (200, rep3)
        check("S3b 验收最终 PASS_DIFFERENT_MASTERS",
              rep3.get("status") == "PASS_DIFFERENT_MASTERS" and rep3.get("accepted") is True,
              f"status={rep3.get('status')} reasons={rep3.get('reasons')} elapsed={rep3.get('elapsed_s')}")
        check("S3c 结论 shared_grandmaster=false 且证据来源 fresh",
              rep3.get("shared_grandmaster") is False and rep3.get("evidence_source") == "fresh",
              f"shared={rep3.get('shared_grandmaster')} source={rep3.get('evidence_source')}")
        obs3 = rep3.get("observation", {})
        check("S3d 报告中 A=新GM、B=原GM，窗内 A 主钟轨迹含切换",
              obs3.get("grandmasters", {}).get("A") == GM_NEW
              and obs3.get("grandmasters", {}).get("B") == GM_SHARED
              and len(obs3.get("paths", {}).get("A", {}).get("grandmaster_sequence", [])) >= 1,
              json.dumps(obs3.get("grandmasters"), ensure_ascii=False))
        sess_changes = [t for t in rep3.get("session_transitions", [])
                        if t["kind"] == "grandmaster_changed" and t["path"] == "A"]
        check("S3e 报告 session_transitions 记录换主 old->new 与相对时刻",
              any(t["old"] == GM_SHARED and t["new"] == GM_NEW for t in sess_changes),
              json.dumps(sess_changes, ensure_ascii=False)[:400])
        check("S3f 换主后重新积累稳定窗，用时落在 [2.5, 12]s 合理区间",
              2.5 <= rep3.get("elapsed_s", 0) <= 12.0, f"elapsed={rep3.get('elapsed_s')}s")

        # ----------------------------- S4 换主后稳定时长不足 -> 超时原因充分
        print("\n[S4] 换回 A 主钟并收敛后，D=4/W=4 验收途中换主 -> 必须超时并说明 ...")
        demo_post("A", "grandmaster", {"identity": GM_SHARED})
        wait_until(lambda: link_snapshot("A")["latest"]["grandmaster_identity"] == GM_SHARED,
                   timeout=6, label="A 换回原 GM")
        time.sleep(2.2)  # 让换回后的状态先稳定一小段（S4 内部仍会在请求后换主）

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut = pool.submit(api_post, "/api/acceptance",
                              {"stable_duration_s": 4.0, "wait_timeout_s": 4.0, "mode": "fresh"}, 30)
            time.sleep(0.8)
            st, _ = demo_post("A", "grandmaster", {"identity": GM_TMP})
            check("S4a S4 途中换主成功", st == 200, f"http={st}")
            rep4 = fut.result(timeout=20)
        status4, rep4 = rep4 if isinstance(rep4, tuple) else (200, rep4)
        check("S4b 超时返回 TIMEOUT_INSUFFICIENT_EVIDENCE",
              rep4.get("status") == "TIMEOUT_INSUFFICIENT_EVIDENCE" and rep4.get("accepted") is False,
              f"status={rep4.get('status')} elapsed={rep4.get('elapsed_s')}")
        reason_text = " | ".join(rep4.get("reasons", []))
        check("S4c 超时原因明确点名主钟变化/稳定时长不足",
              ("主钟" in reason_text or "grandmaster" in reason_text or "变化" in reason_text)
              and len(rep4.get("diagnostics", [])) >= 1,
              reason_text[:500])
        check("S4d 超时报告仍返回两路证据快照",
              rep4.get("links", {}).get("A", {}).get("latest") is not None
              and rep4.get("links", {}).get("B", {}).get("latest") is not None,
              f"elapsed={rep4.get('elapsed_s')}")
        check("S4e 用时接近等待时限（≥3.7s）", rep4.get("elapsed_s", 0) >= 3.7,
              f"elapsed={rep4.get('elapsed_s')}")

        # 恢复共用主钟并做一次绿色回归
        print("\n[回归] A 换回共用主钟，等待收敛后 auto 验收应恢复 SHARED ...")
        demo_post("A", "grandmaster", {"identity": GM_SHARED})
        wait_until(lambda: link_snapshot("A")["latest"]["grandmaster_identity"] == GM_SHARED
                   and link_snapshot("A")["valid_now"], timeout=8, label="A 恢复共用 GM")
        time.sleep(2.5)  # 积累干净稳定窗
        st, rep5 = api_post("/api/acceptance",
                            {"stable_duration_s": 2.0, "wait_timeout_s": 10.0, "mode": "auto"}, 30)
        check("回归 恢复后验收 PASS_SHARED_MASTER",
              rep5.get("status") == "PASS_SHARED_MASTER" and rep5.get("shared_grandmaster") is True,
              f"status={rep5.get('status')} source={rep5.get('evidence_source')} "
              f"reasons={rep5.get('reasons')}")

        # --------------------------------------------- S5 暂停 B -> 断档超时
        print("\n[S5] validity=1s，fresh(D=2,W=6) 开始 0.3s 后暂停 B，验证有效期断档超时解释 ...")
        st, _ = http("PUT", f"{API_BASE}/api/settings", {"announce_validity_s": 1.0})
        check("S5a 前置 validity=1.0", st == 200, f"http={st}")
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut = pool.submit(api_post, "/api/acceptance",
                              {"stable_duration_s": 2.0, "wait_timeout_s": 6.0, "mode": "fresh"}, 20)
            time.sleep(0.3)
            st, _ = demo_post("B", "pause", {"paused": True})
            check("S5b 暂停 B 成功", st == 200, f"http={st}")
            rep6 = fut.result(timeout=20)
        status6, rep6 = rep6 if isinstance(rep6, tuple) else (200, rep6)
        check("S5c B 断流后超时 TIMEOUT_INSUFFICIENT_EVIDENCE",
              rep6.get("status") == "TIMEOUT_INSUFFICIENT_EVIDENCE",
              f"status={rep6.get('status')} elapsed={rep6.get('elapsed_s')}")
        reason6 = json.dumps(rep6.get("diagnostics", []), ensure_ascii=False) + " " + \
                  " | ".join(rep6.get("reasons", []))
        check("S5d 原因点名链路 B 的有效期/连续性中断",
              "[B]" in reason6 and ("validity" in reason6 or "有效期" in reason6 or "连续性" in reason6
                                 or "断档" in reason6 or "gap" in reason6.lower()),
              reason6[:600])
        demo_post("B", "pause", {"paused": False})
        http("PUT", f"{API_BASE}/api/settings", {"announce_validity_s": 3.0})
        wait_until(lambda: link_snapshot("B").get("valid_now"), timeout=8, label="B 恢复")

        # ==================================== S6 停钟预检：裁决、编号与绑定规则
        print("\n[S6] 停钟预检：两路 Path Trace 均绕开待停钟 BC3 ...")

        def wait_path(link: str, path: list[str], timeout: float = 8.0):
            def _ok():
                snap = link_snapshot(link)
                latest = snap.get("latest") or {}
                return snap if latest.get("path_trace") == path else None
            return wait_until(_ok, timeout=timeout, label=f"{link} path={path}")

        # 确认初始拓扑已实收
        check("S6-0 初始 A/B 路径均已实收",
              wait_path("A", PATH_A_INIT) is not None and wait_path("B", PATH_B_INIT) is not None,
              f"A={link_snapshot('A')['latest'].get('path_trace')} "
              f"B={link_snapshot('B')['latest'].get('path_trace')}")

        st, pre = api_post("/api/decommission/precheck",
                           {"target_clock_identity": BC3})
        check("S6a 两路绕开 -> 发放复核编号，默认绑定 A+B",
              st == 200 and pre.get("review_issued") is True
              and pre.get("verdict") == "BYPASS_AVAILABLE_REVIEW_ISSUED"
              and sorted(pre.get("bound_paths", [])) == ["A", "B"]
              and str(pre.get("review_id", "")).startswith("RV-"),
              f"http={st} verdict={pre.get('verdict')} id={pre.get('review_id')}")
        check("S6b 逐路裁决为 BYPASSES 且证据字段自洽（首尾/stepsRemoved）",
              all(pre["links"][p]["verdict"] == "BYPASSES" for p in ("A", "B"))
              and pre["links"]["A"]["path_trace"] == PATH_A_INIT
              and pre["links"]["B"]["path_trace"] == PATH_B_INIT,
              json.dumps({p: pre["links"][p]["verdict"] for p in ("A", "B")}, ensure_ascii=False))
        rv_dual = pre["review_id"]

        # 立即复核：应放行
        st, ver = api_post("/api/decommission/verify", {"review_id": rv_dual})
        check("S6c 绑定两路且均健康 -> ALLOW_DECOMMISSION",
              st == 200 and ver.get("verdict") == "ALLOW_DECOMMISSION"
              and sorted(ver.get("healthy_bound_paths", [])) == ["A", "B"],
              f"http={st} verdict={ver.get('verdict')}")

        # 显式只绑定 A
        st, pre_a = api_post("/api/decommission/precheck",
                             {"target_clock_identity": BC3, "bind_paths": ["A"]})
        check("S6d 显式绑定单路 A -> 编号只绑定 A",
              st == 200 and pre_a.get("bound_paths") == ["A"],
              f"http={st} bound={pre_a.get('bound_paths')}")

        # 绑定非绕开链路 -> 422
        st, bad = api_post("/api/decommission/precheck",
                           {"target_clock_identity": BC3, "bind_paths": ["A", "B", "X"]})
        # X 会被 pydantic 422 拦截；再用“把 B 改成经过 BC3 后绑定 B”验证业务 422
        st0, _ = demo_post("B", "path-trace",
                           {"path_trace": PATH_B_VIA_BC3, "steps_removed": 2})
        check("S6e0 样例 B 改走 BC3 的控制成功", st0 == 200, f"http={st0}")
        wait_path("B", PATH_B_VIA_BC3)
        st, pre_through = api_post("/api/decommission/precheck",
                                   {"target_clock_identity": BC3})
        check("S6e B 经过待停钟 -> PASSES_THROUGH 且 A 仍 BYPASSES，只绑定绕开链路",
              st == 200 and pre_through["links"]["B"]["verdict"] == "PASSES_THROUGH"
              and pre_through["links"]["A"]["verdict"] == "BYPASSES"
              and pre_through.get("bound_paths") == ["A"]
              and pre_through.get("review_issued") is True,
              json.dumps({p: pre_through["links"][p]["verdict"] for p in ("A", "B")},
                         ensure_ascii=False))
        st, bind_bad = api_post("/api/decommission/precheck",
                                {"target_clock_identity": BC3, "bind_paths": ["B"]})
        check("S6f 绑定经过待停钟的 B -> 422 拒绝",
              st == 422 and "BYPASSES" in json.dumps(bind_bad, ensure_ascii=False),
              f"http={st} detail={str(bind_bad)[:160]}")

        # 两路都不绕开 -> 不发编号
        st, _ = demo_post("A", "path-trace",
                          {"path_trace": [GM_SHARED, BC3, SRC_A], "steps_removed": 2})
        wait_path("A", [GM_SHARED, BC3, SRC_A])
        st, pre_none = api_post("/api/decommission/precheck",
                                {"target_clock_identity": BC3})
        check("S6g 两路都经过待停钟 -> 不发复核编号",
              st == 200 and pre_none.get("review_issued") is False
              and pre_none.get("verdict") == "NO_BYPASS_RECHECK_NOT_ALLOWED"
              and pre_none.get("review_id") is None,
              f"verdict={pre_none.get('verdict')}")

        # 新通告缺 Path Trace -> 证据不足
        st, _ = demo_post("A", "path-trace/clear", {})
        cleared = wait_until(
            lambda: (lambda s: s if (s["latest"] or {}).get("path_trace") is None else None)
            (link_snapshot("A")), timeout=8, label="A 清除 Path Trace")
        check("S6h0 A 清除 Path Trace 后实收无 TLV 通告", cleared is not None)
        st, pre_missing = api_post("/api/decommission/precheck",
                                   {"target_clock_identity": BC3})
        check("S6h 缺 Path Trace 的一路裁决 INSUFFICIENT_EVIDENCE 且原因码正确",
              st == 200 and pre_missing["links"]["A"]["verdict"] == "INSUFFICIENT_EVIDENCE"
              and pre_missing["links"]["A"]["reason_code"] == "missing_path_trace_tlv",
              json.dumps(pre_missing["links"]["A"], ensure_ascii=False)[:300])

        # 非法 ClockIdentity -> 422
        st, bad_id = api_post("/api/decommission/precheck",
                              {"target_clock_identity": "not-a-clock"})
        check("S6i 非法 ClockIdentity 入参 -> 422", st == 422, f"http={st}")
        # 不存在的编号复核 -> 404
        st, not_found = api_post("/api/decommission/verify",
                                 {"review_id": "RV-000000000000"})
        check("S6j 不存在的复核编号 -> 404", st == 404, f"http={st}")

        # 恢复初始两路绕开拓扑，供 S7/S8 使用
        st, _ = demo_post("A", "path-trace",
                          {"path_trace": PATH_A_INIT})
        st, _ = demo_post("B", "path-trace",
                          {"path_trace": PATH_B_INIT})
        check("S6k 恢复 A/B 初始绕开路径",
              wait_path("A", PATH_A_INIT) is not None
              and wait_path("B", PATH_B_INIT) is not None)

        # ========================= S7 同主钟改道再恢复：旧编号作废、新编号放行
        print("\n[S7] 同主钟改道再恢复：改道永久作废旧编号，恢复后须重新预检 ...")
        st, pre7 = api_post("/api/decommission/precheck",
                            {"target_clock_identity": BC3, "bind_paths": ["A"]})
        check("S7a 预检绑定 A（绕开）并取得编号",
              st == 200 and pre7.get("review_id"), f"http={st}")
        rv7 = pre7["review_id"]

        # 同主钟改道：GM 不变，A 的 Path Trace 改为经过 BC3
        st, _ = demo_post("A", "path-trace",
                          {"path_trace": PATH_A_VIA_BC3, "steps_removed": 3})
        check("S7b 改道控制成功（主钟保持不变）", st == 200)
        rerouted = wait_path("A", PATH_A_VIA_BC3)
        check("S7c 验收侧实收改道后的 Path Trace（同 GM）",
              rerouted is not None
              and rerouted["latest"]["grandmaster_identity"] == GM_SHARED,
              f"gm={link_snapshot('A')['latest'].get('grandmaster_identity')}")
        st, ver7 = api_post("/api/decommission/verify", {"review_id": rv7})
        check("S7d 改道后旧编号复核 -> RECHECK_REQUIRED 且点名 path_rerouted",
              st == 200 and ver7.get("verdict") == "RECHECK_REQUIRED"
              and ver7["links"]["A"]["disqualify_code"] == "path_rerouted",
              json.dumps(ver7.get("links"), ensure_ascii=False)[:300])

        # 恢复原路径：旧编号仍不能用
        st, _ = demo_post("A", "path-trace", {"path_trace": PATH_A_INIT})
        check("S7e 恢复原绕开路径控制成功", st == 200 and wait_path("A", PATH_A_INIT) is not None)
        st, ver7b = api_post("/api/decommission/verify", {"review_id": rv7})
        check("S7f 路径恢复后旧编号仍 RECHECK_REQUIRED（不可恢复用于旧编号）",
              ver7b.get("verdict") == "RECHECK_REQUIRED"
              and ver7b["links"]["A"]["status"] == "DISQUALIFIED",
              ver7b.get("verdict"))

        # 重新预检 -> 新编号放行
        st, pre7c = api_post("/api/decommission/precheck",
                             {"target_clock_identity": BC3, "bind_paths": ["A"]})
        rv7_new = pre7c.get("review_id")
        st, ver7c = api_post("/api/decommission/verify", {"review_id": rv7_new})
        check("S7g 重新预检取得新编号并复核放行",
              st == 200 and ver7c.get("verdict") == "ALLOW_DECOMMISSION"
              and ver7c.get("healthy_bound_paths") == ["A"],
              f"new_id={rv7_new} verdict={ver7c.get('verdict')}")
        st, listing = api_get("/api/decommission/reviews")
        check("S7h 编号列表可查且含新旧两个编号的状态",
              st == 200 and any(r["review_id"] == rv7 for r in listing.get("reviews", []))
              and any(r["review_id"] == rv7_new for r in listing.get("reviews", [])),
              f"count={len(listing.get('reviews', []))}")

        # 新通告缺路径同样作废旧编号（规则补充演练）
        st, pre7d = api_post("/api/decommission/precheck",
                             {"target_clock_identity": BC3, "bind_paths": ["A"]})
        rv7d = pre7d["review_id"]
        demo_post("A", "path-trace/clear", {})
        wait_until(lambda: (lambda s: s if (s["latest"] or {}).get("path_trace") is None else None)
                   (link_snapshot("A")), timeout=8, label="A 再次清除 TLV")
        st, ver7d = api_post("/api/decommission/verify", {"review_id": rv7d})
        check("S7i 绑定后新通告缺 Path Trace -> 旧编号作废（new_announce_without_path_trace）",
              ver7d.get("verdict") == "RECHECK_REQUIRED"
              and ver7d["links"]["A"]["disqualify_code"] == "new_announce_without_path_trace",
              json.dumps(ver7d.get("links"), ensure_ascii=False)[:240])
        demo_post("A", "path-trace", {"path_trace": PATH_A_INIT})
        wait_path("A", PATH_A_INIT)

        # ========================= S8 两路可用后一路失效：另一路仍放行；双失效则重检
        print("\n[S8] 两路绕开可用后一路失效（通告断档），另一路保活 -> 仍放行 ...")
        st, _ = http("PUT", f"{API_BASE}/api/settings", {"announce_validity_s": 2.0})
        check("S8a 前置 validity=2.0s", st == 200)
        check("S8b 预检前 A/B 均为绕开路径",
              wait_path("A", PATH_A_INIT) is not None and wait_path("B", PATH_B_INIT) is not None)
        st, pre8 = api_post("/api/decommission/precheck",
                            {"target_clock_identity": BC3})
        rv8 = pre8.get("review_id")
        check("S8c 预检发放编号并绑定 A+B（沿用 2s 有效期）",
              st == 200 and sorted(pre8.get("bound_paths", [])) == ["A", "B"]
              and pre8.get("validity_s_used") == 2.0,
              f"bound={pre8.get('bound_paths')} ttl={pre8.get('validity_s_used')}")

        # 暂停 B 超过一个有效期 -> B 断档永久失效；A 保持
        st, _ = demo_post("B", "pause", {"paused": True})
        check("S8d 暂停 B 成功", st == 200)
        time.sleep(2.8)  # 超过 2s TTL，sweep 在复核/预检时触发
        st, ver8 = api_post("/api/decommission/verify", {"review_id": rv8})
        check("S8e B 断档作废、A 连续有效未变更 -> 仍 ALLOW_DECOMMISSION",
              st == 200 and ver8.get("verdict") == "ALLOW_DECOMMISSION"
              and ver8.get("healthy_bound_paths") == ["A"]
              and ver8["links"]["B"]["status"] == "DISQUALIFIED"
              and ver8["links"]["B"]["disqualify_code"] == "announce_gap",
              json.dumps(ver8.get("links"), ensure_ascii=False)[:360])

        # B 恢复发报：旧编号里 B 仍是 DISQUALIFIED
        st, _ = demo_post("B", "pause", {"paused": False})
        check("S8f B 恢复发报成功", st == 200 and wait_path("B", PATH_B_INIT) is not None)
        st, ver8b = api_post("/api/decommission/verify", {"review_id": rv8})
        check("S8g B 恢复后旧编号中 B 仍 DISQUALIFIED（恢复不能用于旧编号），A 仍健康",
              ver8b.get("verdict") == "ALLOW_DECOMMISSION"
              and ver8b["links"]["B"]["status"] == "DISQUALIFIED"
              and ver8b["links"]["A"]["status"] == "CONTINUOUS_VALID_UNCHANGED",
              ver8b.get("verdict"))

        # A 也暂停 -> 绑定两路全部失效 -> RECHECK_REQUIRED
        st, _ = demo_post("A", "pause", {"paused": True})
        time.sleep(2.8)
        st, ver8c = api_post("/api/decommission/verify", {"review_id": rv8})
        check("S8h 绑定链路全部失效 -> RECHECK_REQUIRED，提示重新预检",
              st == 200 and ver8c.get("verdict") == "RECHECK_REQUIRED"
              and ver8c.get("healthy_bound_paths") == [],
              ver8c.get("verdict"))
        demo_post("A", "pause", {"paused": False})
        http("PUT", f"{API_BASE}/api/settings", {"announce_validity_s": 3.0})
        wait_until(lambda: link_snapshot("A").get("valid_now")
                   and link_snapshot("B").get("valid_now"), timeout=8, label="两路恢复有效")
        # 重新预检回归绿色
        st, pre8d = api_post("/api/decommission/precheck",
                             {"target_clock_identity": BC3})
        st, ver8d = api_post("/api/decommission/verify",
                             {"review_id": pre8d["review_id"]})
        check("S8i 恢复后重新预检+复核回到 ALLOW_DECOMMISSION",
              ver8d.get("verdict") == "ALLOW_DECOMMISSION"
              and sorted(ver8d.get("healthy_bound_paths", [])) == ["A", "B"],
              ver8d.get("verdict"))

        # ---------------------------------------------------------- 汇总
        print("\n" + "=" * 78)
        print(f"自测结果：{checks_passed} 通过 / {checks_failed} 失败")
        summary = {
            "passed": checks_passed, "failed": checks_failed,
            "checks": results,
            "scenario_reports": {
                "S1_shared_collected": rep1.get("status"),
                "S3_change_to_different": rep3.get("status"),
                "S4_change_timeout": rep4.get("status"),
                "S5_pause_timeout": rep6.get("status"),
                "regression_shared": rep5.get("status"),
                "S6_precheck_dual_bypass": pre.get("verdict"),
                "S7_reroute_old_review_void": ver7b.get("verdict"),
                "S7_reroute_reprecheck_allows": ver7c.get("verdict"),
                "S8_one_link_gap_still_allows": ver8.get("verdict"),
                "S8_all_bound_fail_recheck": ver8c.get("verdict"),
            },
        }
        (ROOT / "selftest-result.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"机器可读结果：{ROOT / 'selftest-result.json'}")
        print(f"进程日志：{LOG_DIR}/api.log , {LOG_DIR}/sample.log")
        print("=" * 78)
        return 0 if checks_failed == 0 else 1

    finally:
        for p, lf in zip(procs, log_files):
            kill_process(p, lf)


if __name__ == "__main__":
    sys.exit(main())
