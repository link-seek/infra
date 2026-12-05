#!/usr/bin/env bash
# egress-bench.sh — 东京出口(egress-proxy/squid)基准测试
#
# 用途：实测「集群节点 → egress-proxy(OCI 东京 squid) → opencode.ai」的
#       HEAD 延迟 与 单流/并发吞吐，用于验证健康探针、网络调优（如 BBR）的效果。
#       背景与数据见 issue #1037 / #1038。
#
# 在任一 k3s server 节点上运行（需要 /etc/rancher/k3s/k3s.yaml）。
#
# 用法:
#   ./scripts/egress-bench.sh
#   TARGET=https://opencode.ai PARALLEL=4 TIMEOUT=60 ./scripts/egress-bench.sh
#   KUBECTL="kubectl --kubeconfig ~/.kube/config" NS=egress SVC=egress-proxy ./scripts/egress-bench.sh
#
# 判读:
#   - HEAD 应 <几秒、code=200（这才是「出口可用性」该测的东西）。
#   - 单流整页吞吐：跨境正常应远高于 ~50–200kbps；若很低且「并发可叠加」，
#     说明是 per-flow 限速（可多连接）；若已开 BBR，单流应显著提升。
set -euo pipefail

KUBECTL="${KUBECTL:-k3s kubectl}"
NS="${NS:-egress}"
SVC="${SVC:-egress-proxy}"
TARGET="${TARGET:-https://opencode.ai}"
PORT="${PORT:-3128}"
PARALLEL="${PARALLEL:-4}"
TIMEOUT="${TIMEOUT:-60}"

CLUSTERIP="$($KUBECTL -n "$NS" get svc "$SVC" -o jsonpath='{.spec.clusterIP}')"
[ -n "$CLUSTERIP" ] || { echo "ERR: 拿不到 $NS/$SVC ClusterIP" >&2; exit 1; }
PROXY="http://$CLUSTERIP:$PORT"
echo "egress-bench: proxy=$PROXY target=$TARGET parallel=$PARALLEL timeout=${TIMEOUT}s"
echo

echo "== HEAD 延迟（只验 TLS/CONNECT，不下 body）=="
for i in 1 2 3; do
  curl -sS -m "$TIMEOUT" -I -x "$PROXY" -o /dev/null \
    -w "  HEAD code=%{http_code} connect=%{time_connect}s tls=%{time_appconnect}s ttfb=%{time_starttransfer}s total=%{time_total}s\n" \
    "$TARGET" || echo "  HEAD FAILED"
done
echo

echo "== 单流整页下载（吞吐）=="
curl -sS -m "$TIMEOUT" -x "$PROXY" -o /dev/null \
  -w "  single code=%{http_code} size=%{size_download}B time=%{time_total}s speed=%{speed_download}B/s\n" \
  "$TARGET" || echo "  single FAILED"
echo

echo "== ${PARALLEL} 路并发整页下载（判断是否 per-flow 限速）=="
start=$(date +%s.%N)
for i in $(seq 1 "$PARALLEL"); do
  ( curl -sS -m "$TIMEOUT" -x "$PROXY" -o /dev/null \
      -w "  p$i speed=%{speed_download}B/s time=%{time_total}s\n" "$TARGET" 2>/dev/null ) &
done
wait
end=$(date +%s.%N)
python3 - "$start" "$end" "$PARALLEL" <<'PY' 2>/dev/null || awk "BEGIN{printf \"  wall=%.2fs for %d streams\\n\", $end-$start, $PARALLEL}"
import sys
s=float(sys.argv[1]); e=float(sys.argv[2]); n=int(sys.argv[3])
print(f"  wall={e-s:.2f}s for {n} streams")
PY
echo
echo "提示：HEAD 正常但整页吞吐低是两回事——健康探针只看 HEAD；吞吐用本脚本单独跟踪。"
