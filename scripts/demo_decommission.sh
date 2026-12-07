#!/usr/bin/env bash
# 停钟预检 API 命令行演示（对着 Compose 栈或 scripts/run_local.sh 本地栈）。
# 用法：bash scripts/demo_decommission.sh [API_BASE]
#
# 拓扑（ClockIdentity）：
#   主钟 GM   = 00:11:22:33:44:55:66:01
#   待停钟 BC3= 00:11:22:33:44:55:66:03
#   A 发送钟  = ...:66:11，初始路径 GM->BC2->A（绕开 BC3）
#   B 发送钟  = ...:66:12，初始路径 GM->BC4->B（绕开 BC3）
#
# 剧情一：同主钟改道再恢复（A 改走 BC3 -> 旧编号作废 -> 恢复后重新预检）
# 剧情二：两路可用后一路失效（暂停 B 断档 -> 凭 A 仍放行 -> 两路都断 -> 重新预检）
set -euo pipefail
BASE="${1:-http://localhost:8000}"
C="curl -sS -H Content-Type:application/json"

GM="00:11:22:33:44:55:66:01"
BC3="00:11:22:33:44:55:66:03"
SRC_A="00:11:22:33:44:55:66:11"
SRC_B="00:11:22:33:44:55:66:12"
PATH_A="$GM,00:11:22:33:44:55:66:02,$SRC_A"
PATH_A_VIA_BC3="$GM,00:11:22:33:44:55:66:02,$BC3,$SRC_A"
PATH_B="$GM,00:11:22:33:44:55:66:04,$SRC_B"

show() { echo; echo "============================================================ $*"; }

show "0. 恢复初始拓扑：A=GM->BC2->A，B=GM->BC4->B（两路均绕开 BC3）"
$C -X POST "$BASE/api/demo/A/path-trace" -d "{\"path_trace\":[\"${PATH_A//,/\",\"}\"]}" >/dev/null
$C -X POST "$BASE/api/demo/B/path-trace" -d "{\"path_trace\":[\"${PATH_B//,/\",\"}\"]}" >/dev/null
$C "$BASE/api/links" | python3 -m json.tool

# ================================================== 剧情一：同主钟改道再恢复
show "1. 停钟预检（待停钟 BC3）：两路绕开 -> 发放复核编号；剧情一仅绑定 A 路"
PRE1=$($C -X POST "$BASE/api/decommission/precheck" \
  -d "{\"target_clock_identity\":\"$BC3\",\"bind_paths\":[\"A\"]}")
echo "$PRE1" | python3 -m json.tool
RV1=$(echo "$PRE1" | python3 -c "import sys,json;print(json.load(sys.stdin)['review_id'])")

show "2. 检修前凭编号复核：绑定的 A 路连续有效且未变更 -> ALLOW_DECOMMISSION"
$C -X POST "$BASE/api/decommission/verify" -d "{\"review_id\":\"$RV1\"}" | python3 -m json.tool

show "3. 同主钟改道：A 的 Path Trace 改为经过 BC3（主钟 GM 保持不变）"
$C -X POST "$BASE/api/demo/A/path-trace" \
  -d "{\"path_trace\":[\"${PATH_A_VIA_BC3//,/\",\"}\"],\"steps_removed\":3}" | python3 -m json.tool
sleep 1.5

show "4. 旧编号复核：唯一绑定的 A 已改道 -> RECHECK_REQUIRED（path_rerouted，永久不可用于旧编号）"
$C -X POST "$BASE/api/decommission/verify" -d "{\"review_id\":\"$RV1\"}" | python3 -m json.tool

show "5. A 恢复原绕开路径；旧编号仍作废，重新预检取得新编号后放行"
$C -X POST "$BASE/api/demo/A/path-trace" -d "{\"path_trace\":[\"${PATH_A//,/\",\"}\"]}" >/dev/null
sleep 1.5
$C -X POST "$BASE/api/decommission/verify" -d "{\"review_id\":\"$RV1\"}" \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print('旧编号复核 =>',d['verdict'],'| A =',d['links']['A']['status'])"
PRE2=$($C -X POST "$BASE/api/decommission/precheck" \
  -d "{\"target_clock_identity\":\"$BC3\",\"bind_paths\":[\"A\"]}")
RV2=$(echo "$PRE2" | python3 -c "import sys,json;print(json.load(sys.stdin)['review_id'])")
$C -X POST "$BASE/api/decommission/verify" -d "{\"review_id\":\"$RV2\"}" \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print('新编号复核 =>',d['verdict'],d['healthy_bound_paths'])"

# ================================================== 剧情二：两路可用后一路失效
show "6. 重新预检绑定 A+B，然后暂停 B 发报制造通告断档"
PRE3=$($C -X POST "$BASE/api/decommission/precheck" -d "{\"target_clock_identity\":\"$BC3\"}")
RV3=$(echo "$PRE3" | python3 -c "import sys,json;print(json.load(sys.stdin)['review_id'])")
echo "复核编号：$RV3（有效期沿用预检时配置）"
$C -X POST "$BASE/api/demo/B/pause" -d '{"paused":true}' >/dev/null
echo "B 已暂停，等待超过一个通告有效期 ..."
sleep 4

show "7. 复核：B 断档永久失效，A 自预检起连续有效且未变更 -> 仍 ALLOW_DECOMMISSION"
$C -X POST "$BASE/api/decommission/verify" -d "{\"review_id\":\"$RV3\"}" | python3 -m json.tool

show "8. B 恢复发报：旧编号中 B 仍 DISQUALIFIED（恢复不能用于旧编号）"
$C -X POST "$BASE/api/demo/B/pause" -d '{"paused":false}' >/dev/null
sleep 1.5
$C -X POST "$BASE/api/decommission/verify" -d "{\"review_id\":\"$RV3\"}" \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print('复核 =>',d['verdict'],'| B =',d['links']['B']['status'])"

show "9. 再暂停 A：绑定两路全部失效 -> RECHECK_REQUIRED，提示重新预检"
$C -X POST "$BASE/api/demo/A/pause" -d '{"paused":true}' >/dev/null
sleep 4
$C -X POST "$BASE/api/decommission/verify" -d "{\"review_id\":\"$RV3\"}" | python3 -m json.tool
$C -X POST "$BASE/api/demo/A/pause" -d '{"paused":false}' >/dev/null

show "完成。交互式演示请打开 $BASE/docs（停钟预检标签页）"
