# 交付说明：PTP 双链路冗余验收 + 停钟预检 API

日期：2026-12-07。分支 `main`。本次在既有“双链路冗余验收”工程上新增**停钟预检/复核**能力
（Path Trace TLV 解析、逐路裁决、复核编号生命周期、样例端路径控制与实发），
并保留原有验收功能全部回归通过。本文对应任务要求的三部分：**实现、实测、待补项**。

## 一、交付物核对（改动清单）

### 新增文件

```
app/pathtrace.py                  路径证据校验（首尾/stepsRemoved+1/重复节点/TLV 异常）
                                  + ReviewRegistry 复核编号注册表（在线跟踪、永久失效、复核裁决）
tests/test_path_trace.py          17 个用例：TLV 线格式/截断/重复/未知 TLV/五类路径校验/裁决
tests/test_review.py              8 个用例：绑定放行、改道、断档、缺 TLV、单路保活、编号查询
scripts/demo_decommission.sh      停钟预检命令行演示（两剧情，见下）
docs/demo-decommission-transcript.txt  演示完整请求/响应实录
```

### 修改文件

```
app/ptp.py        Announce 增加 tlv_count/path_trace/path_trace_error；
                  新增 parse_tlvs / build_path_trace_tlv；build_announce 支持 path_trace，
                  messageLength 覆盖 64B 主体 + TLV；packet_hex 改为整包 hex
app/store.py      PathTracker 增加 add_record_listener；新序号通告接受后在锁外回调监听器
app/schemas.py    新增 DecommissionPrecheckRequest / DecommissionVerifyRequest /
                  DemoPathTraceRequest / DemoClearPathTraceRequest（含 ClockIdentity 校验）
app/main.py       lifespan 装配 ReviewRegistry 并注册两路监听器；
                  新增 4 个停钟路由 + 2 个样例 Path Trace 代理路由（共 19 条路由）
sample/endpoint.py EndpointConfig 增加 path_trace；端点支持 set_path_trace/clear_path_trace，
                  steps_removed 默认自动=len(path)-1，可显式覆盖；快照暴露路径字段
sample/simulator.py 新增 /control/{link}/path-trace(/clear) 路由与
                  --path/--path-a/--path-b/--src-clock(-a/-b) CLI 参数
docker-compose.yml 两个样例端启动即实发带 Path Trace TLV 的 Announce（含发送钟与初始路径）
scripts/run_local.sh  同步传入两路初始 Path Trace 与发送钟
scripts/self_test.py  样例进程带初始路径；新增 S6/S7/S8 共 33 项停钟断言（45 -> 78）
tests/test_sample_endpoint.py  新增 3 个真实 UDP 用例：初始 TLV 实发、动态改道/清除、steps 覆盖
README.md         新增 5A/5B 停钟接口章节、拓扑表、演示与自测说明
docs/selftest-transcript.txt    最近一次 78/0 自测完整输出
selftest-result.json            机器可读结果（78 通过）
```

核对命令与结果：

- `.venv/bin/python -m compileall -q app sample scripts tests` → OK；
- `.venv/bin/python -m unittest discover -s tests` → `Ran 45 tests ... OK`；
- `/tmp/compose-plugin/docker-compose -f docker-compose.yml config --quiet` → OK
  （Compose v2.32.4，无需 daemon；渲染确认 `--path/--src-clock` 参数与端口映射齐备）；
- `.venv/bin/python scripts/self_test.py` → **78 通过 / 0 失败，harness rc=0**；
- `bash scripts/demo_decommission.sh http://127.0.0.1:8000` → rc=0，裁决序列与预期一致；
- `bash scripts/demo.sh http://127.0.0.1:8000` → rc=0，原验收剧情 SHARED/DIFFERENT 回归正常。
- 未执行 git commit（用户未要求）。

## 二、实现如何对应需求

| 需求 | 落地位置与方式 |
|---|---|
| 停钟预检 API，填待停钟 ClockIdentity | `POST /api/decommission/precheck`；入参经 pydantic + `parse_clock_identity` 校验，非法 422（`app/schemas.py`） |
| 按两路最新有效 Announce 的 Path Trace TLV 裁决 | `classify_latest`（`app/pathtrace.py`）：每路只取 `tracker.last_record`，先判 TTL 有效性，再校验 TLV，最后按待停钟是否在路径上给结论 |
| 经过 / 绕开 / 证据不足三态 | `PASSES_THROUGH`（路径有效且含待停钟）、`BYPASSES`（路径有效且不含）、`INSUFFICIENT_EVIDENCE`（无通告/过期/无 TLV/TLV 异常/四类自洽失败），逐路返回原因码与人读说明 |
| 路径首尾须与主钟、发送钟一致 | `validate_path_trace`：`path[0]==grandmasterIdentity`（`path_head_not_grandmaster`）、`path[-1]==source_clock_identity`（`path_tail_not_source_clock`） |
| 节点数须等于 stepsRemoved+1 | 同函数：`len(path) != steps_removed+1` → `path_length_steps_removed_mismatch` |
| 重复节点的路径不能作证 | `len(set(path)) != len(path)` → `duplicate_node_in_path` |
| 至少一路绕开才发复核编号 | 无绕开路径时 `review_issued=false`、`review_id=null`；有绕开时 `ReviewRegistry.create_review` 生成 `RV-` + 12 位 hex |
| 两路都绕开可绑定任一路或两路，回包列出绑定链路 | `bind_paths` 可选；不填默认绑定全部 BYPASSES；显式绑定非 BYPASSES 链路 → 422 并列出当前三类裁决；回包 `bound_paths` 与逐路 `bound_links` |
| 检修前凭编号复核，沿用预检时通告有效期 | `POST /api/decommission/verify`；`Review.validity_s` 在预检时冻结，运行时 `PUT /api/settings` 不影响已发编号 |
| 绑定路径任一路自预检起连续有效且未变更即放行 | 监听器（`make_tracker_listener`）对每条被接受的新序号 Announce 在线比对：有序路径不同 → `path_rerouted`；缺/坏 TLV → `new_announce_without_path_trace`；`sweep_gaps` 检测 TTL 断档 → `announce_gap`。复核仍有一路健康 → `ALLOW_DECOMMISSION` |
| 断档/缺路径/改道后恢复也不能用于旧编号 | 三种失效都把 `BoundLinkState.disqualified` 置位且不可逆；后续通告只更新审计计数，状态不再回退，单测 `test_reroute_disqualifies...`/`test_announce_gap...` 固化 |
| 否则提示重新预检 | 全部绑定链路失效 → `RECHECK_REQUIRED`，结论明确要求重新预检；编号不存在 → 404 |
| 样例端可设路径并实发 UDP Announce | `sample/endpoint.py` 真实 `SOCK_DGRAM` 周期发送 64B+PATH_TRACE TLV 报文；`set_path_trace` 下一条立即生效并 kick；`clear_path_trace` 回到定长报文；控制面 `/control/{link}/path-trace(/clear)` 经 API 代理 |
| 原主钟验收照常 | 验收窗口引擎与序号防护零改动；新增字段均为可选默认值；S1–S5 全部回归，`demo.sh` 实测 SHARED→DIFFERENT 不变 |
| 可启动的 Docker Compose | 三服务 compose；样例命令含 `--src-clock/--path`，构建镜像与原 Dockerfile 兼容（仅新增 Python 模块，无新依赖）；`config` 校验通过 |
| /docs 演示同主钟改道再恢复、两路可用后一路失效 | `scripts/demo_decommission.sh` 两剧情 + 自测 S7/S8；Swagger “停钟预检/样例端控制” 标签页可全程手工操作 |

### 关键时序与状态机要点

- **证据只认真实新序号通告**：Path Trace 跟随 Announce 进入 tracker 前先过原有源端点序号水位；
  重发/旧序号报文既不覆盖 latest 也不触发监听器，无法为复核“续命”。
- **监听器在 tracker 锁外回调**（`store.py` 先在锁内收集 `accepted_record`，释放锁后通知），
  避免注册表内部锁与 tracker 锁重入死锁；监听器异常被吞掉，不影响 UDP 接收主流程。
- **断档判定用预检锁定的 TTL**：`sweep_gaps` 在每次预检/复核/列表查询时执行；
  绑定后即使把全局有效期改长，旧编号仍按创建时的 TTL 判连续性。
- **改道判定按有序列表整体比较**：主钟不变但中间节点变化（题目点名的“同主钟改道”）
  与首尾变化都能捕获；只增删 TLV 而路径序列相同的连续通告视为未变更。

## 三、实测记录（本沙箱真实执行）

环境：Linux 7.0.0-44-generic x86_64，Python 3.11.2（venv 经 get-pip 引导，
锁定 fastapi 0.115.6 / uvicorn 0.34.0 / pydantic 2.10.4）；无 Docker 守护进程，
故采用“venv 实跑同一代码与容器同款启动命令 + Compose 配置校验”的验证路径。

### 1. 单元测试（45 个）

```
$ .venv/bin/python -m unittest discover -s tests
.............................................
Ran 45 tests in 4.020s
OK
```

新增覆盖：PATH_TRACE TLV 构造/解析往返、messageLength 随 TLV 增长、TLV 截断/坏长度/
重复 TLV 的 `path_trace_error`、未知 TLV 跳过；五类路径不能作证的原因码；
`classify_latest` 的过期/无记录/坏路径分支；注册表的改道永久失效、断档后恢复不可用、
缺 TLV 失效、双绑定单路保活仍放行、编号查询；样例端真实 UDP 上初始 TLV 实发、
动态改道/清除/恢复、stepsRemoved 显式覆盖。

### 2. 端到端自测（真实子进程 + 真实 UDP，78 项断言）

命令：`.venv/bin/python scripts/self_test.py`（API 127.0.0.1:18000、UDP 13201/13202、
样例控制 18081、固定源端口 13101/13102、0.5s 周期；样例启动即带初始 Path Trace）。
结果 **78 通过 / 0 失败，rc=0**，机器结果 `selftest-result.json`：

```json
"scenario_reports": {
  "S1_shared_collected": "PASS_SHARED_MASTER",
  "S3_change_to_different": "PASS_DIFFERENT_MASTERS",
  "S4_change_timeout": "TIMEOUT_INSUFFICIENT_EVIDENCE",
  "S5_pause_timeout": "TIMEOUT_INSUFFICIENT_EVIDENCE",
  "regression_shared": "PASS_SHARED_MASTER",
  "S6_precheck_dual_bypass": "BYPASS_AVAILABLE_REVIEW_ISSUED",
  "S7_reroute_old_review_void": "RECHECK_REQUIRED",
  "S7_reroute_reprecheck_allows": "ALLOW_DECOMMISSION",
  "S8_one_link_gap_still_allows": "ALLOW_DECOMMISSION",
  "S8_all_bound_fail_recheck": "RECHECK_REQUIRED"
}
```

题目点名两个场景的实测要点（完整输出 `docs/selftest-transcript.txt`）：

- **同主钟改道再恢复（S7）**：预检绑定 A（路径 `GM→BC2→A`，绕开 BC3）取得编号；
  经 `/api/demo/A/path-trace` 改为 `GM→BC2→BC3→A`（GM 全程不变），实收后复核立即
  `RECHECK_REQUIRED`，`disqualify_code=path_rerouted` 并给出新旧路径；恢复原路径后
  旧编号仍 `DISQUALIFIED/RECHECK_REQUIRED`；重新预检取得新编号后 `ALLOW_DECOMMISSION`。
  同场景另验证绑定后清除 TLV → `new_announce_without_path_trace` 作废。
- **两路可用后一路失效（S8）**：TTL 设 2s，预检绑定 A+B；暂停 B 2.8s 造成通告断档，
  复核结果 B `DISQUALIFIED(announce_gap)` 而 A `CONTINUOUS_VALID_UNCHANGED`，
  整体仍 `ALLOW_DECOMMISSION`（健康路径仅 A）；B 恢复后旧编号中 B 保持 DISQUALIFIED；
  再暂停 A，双路皆断 → `RECHECK_REQUIRED`、`healthy_bound_paths=[]`；恢复并重新预检后
  回到双路健康 `ALLOW_DECOMMISSION`。
- **预检裁决与编号规则（S6）**：两路绕开默认绑 A+B 发号、可显式单绑；
  B 改走 BC3 后判 `PASSES_THROUGH` 且绑定 B 被 422 拒绝；两路都经过时不发编号；
  清除 TLV 后该路 `INSUFFICIENT_EVIDENCE/missing_path_trace_tlv`；
  非法 ClockIdentity 422；不存在编号复核 404。
- 实收报文实测 `message_length=92`（64 + 4 TLV 头 + 24 value），
  `path_trace` 与配置一致、`steps_removed=2`、`path_trace_error=null`。

### 3. 交付脚本实跑（本地栈，端口与 Compose 等价）

- `bash scripts/demo_decommission.sh http://127.0.0.1:8000` → rc=0，
  实录 `docs/demo-decommission-transcript.txt`，关键裁决序列：
  `BYPASS_AVAILABLE_REVIEW_ISSUED → ALLOW → 改道 → RECHECK_REQUIRED(path_rerouted)
   → 恢复后旧号仍 RECHECK、新号 ALLOW → B 断档仍 ALLOW(A 保活) → 双断 RECHECK_REQUIRED`。
- `bash scripts/demo.sh http://127.0.0.1:8000` → rc=0，
  原验收 `PASS_SHARED_MASTER`（collected 秒回）与换主后 `PASS_DIFFERENT_MASTERS` 均不变。

### 4. Compose 配置校验

```
$ /tmp/compose-plugin/docker-compose -f docker-compose.yml config --quiet
（退出码 0）
```

渲染确认：api 发布 8000/tcp、32001/32002/udp 且依赖两个样例健康检查；
sample-a/b 命令行包含 `--src-clock` 与逗号分隔的 `--path`；宿主 8081/8082 映射不变。

## 四、待补项 / 已知限制

1. **未在真实 Docker 守护进程中 `docker compose up --build`**：本沙箱无 docker/podman、
   无 root、user namespace 被禁。已做的等价验证：Compose v2.32.4 `config` 校验通过；
   应用与样例在 Python 3.11.2 venv 中按容器 `CMD` 同款命令实跑全部自测与两个演示脚本。
   建议在有 Docker 的环境执行 `docker compose up --build` 后跑
   `demo_decommission.sh` 与 `self_test.py` 复核。
2. **证据与复核编号仅存内存**：API 重启后证据环与 `ReviewRegistry` 全部清空，
   已发编号无法跨重启复核。若检修流程要求编号持久化/审计归档，建议接 SQLite
   （编号、绑定路径快照、失效事件链）并增加编号撤销/角色鉴权。
3. **接口无认证鉴权**：定位为内网机房工具，预检/复核/样例控制代理均无 Token；
   上生产前应加 API Token/mTLS 与审计日志，控制端口仅绑定运维网段。
4. **真实设备对接未做**：现网边界钟（交换机/ptp4l）发出的 Path Trace TLV 字节序、
   多 TLV 排列与单播/多播承载（标准 `224.0.1.129:320`、SO_REUSEPORT）需要联调；
   解析器已按 1588-2008 14.3 实现并对异常 TLV 容错，但未接真机流量验证。
5. **预检只取“最新一条”有效通告**：符合题目“两路最新有效 Announce”的要求，
   不做历史路径窗口统计；若需要防瞬时单条伪造，可扩展为要求最近 N 条路径一致再发号
   （当前复核阶段已要求连续一致，预检时刻本身仍依赖单条证据）。
6. **测试时长与规模**：78 项断言覆盖功能与异常分支，但未做数小时长稳、高速突发、
   IPv6 与多实例横向扩展；TLV 超长链路（>16 节点）仅受样例端入参限制，解析器本身无此限制。
