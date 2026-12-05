#!/usr/bin/env bash
# enable-egress-bbr.sh — 在出口节点启用 BBR（幂等 / 持久化 / 可回退）
#
# 背景与实测数据: issue #1037, ADR docs/adr/0001-egress-bbr.md
# 在目标出口节点（如 OCI 东京 vm-proxy）上以 root 运行:
#   ./scripts/enable-egress-bbr.sh
#
# 回退:
#   sysctl -w net.ipv4.tcp_congestion_control=cubic
#   rm -f /etc/sysctl.d/99-bbr.conf /etc/modules-load.d/bbr.conf
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "需要 root 运行" >&2; exit 1; }

echo "before: cc=$(sysctl -n net.ipv4.tcp_congestion_control) default_qdisc=$(sysctl -n net.core.default_qdisc)"

modprobe tcp_bbr
echo tcp_bbr > /etc/modules-load.d/bbr.conf
printf 'net.core.default_qdisc=fq\nnet.ipv4.tcp_congestion_control=bbr\n' > /etc/sysctl.d/99-bbr.conf
sysctl --system >/dev/null 2>&1

# default_qdisc 只影响新建设备；对现有默认出口网卡即时切 fq（可用 IFACE 覆盖）。
IFACE="${IFACE:-$(ip route get 1.1.1.1 2>/dev/null | grep -oE 'dev [^ ]+' | awk '{print $2}' | head -1)}"
if [ -n "${IFACE:-}" ] && ! tc qdisc show dev "$IFACE" 2>/dev/null | grep -q ' qdisc fq '; then
  tc qdisc replace dev "$IFACE" root fq || echo "WARN: 切 $IFACE qdisc=fq 失败（可忽略，BBR 自带 pacing）"
fi

echo "after : cc=$(sysctl -n net.ipv4.tcp_congestion_control) default_qdisc=$(sysctl -n net.core.default_qdisc) iface=${IFACE:-?}"
lsmod | grep -q tcp_bbr && echo "tcp_bbr: loaded"
echo "OK —— 用 scripts/egress-bench.sh 复测吞吐（HEAD 延迟 / 单流 / 并发）。"
