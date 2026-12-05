# ADR 0001: 东京出口启用 BBR（缓解中国↔OCI 东京跨境吞吐）

- 状态: Accepted（2026-12-05 已在 vm-proxy 启用并验证）
- 日期: 2026-12-05
- 相关: #1037（跨境吞吐）、#1038 / #1011（探针误报）、PR #1039（探针改 HEAD）

## 背景
生产 k3s 的东京出口 `egress-proxy`(squid) 钉在 OCI 东京 `vm-proxy`(ap-tokyo-1)，用于 litellm→opencode.ai 的按地区放行。
实测该跨境链路 bulk TCP 吞吐仅 **~50–200kbps**（详见 #1037），整页 154KB 下载 **8–20s**。

排查结论：**不是丢包型崩塌**（整页下载期间 TCP 重传仅 0.18%），而是长肥、对丢包敏感的跨境链路上**拥塞控制不适应**（发送端当前为 cubic）+ 链路本身的 shaping；ICMP 那 ~13% 丢包不是 TCP 慢的成因。

## 决策
在东京出口节点（`vm-proxy`，及后续同类 edge 出口）启用 **BBR**：
`net.ipv4.tcp_congestion_control=bbr` + `net.core.default_qdisc=fq`，以**声明式、可回退、可开关**方式下发。

## 备选方案
- **A. 保持 cubic + 多连接**：零风险，但单流仍慢；已证明并发可叠加（4 路 ≈ 436kbps vs 单流 ~164kbps）。
- **B. 换东京出口线路 / 加中继**：可能根治（OCI 东京对中国方向 peering 差），但成本大、周期长，先观察。
- **C. BBR（本 ADR）**：单流实测 3–4×，内核模块现成、可秒回退；不改变链路本质，但性价比最高。
- **D. 调接收端缓冲等 sysctl**：辅助手段（华为节点 `rmem_max` 偏小），非主因。

## 实测数据（2026-12-05，仅临时切换 vm-proxy 发送端 CC，测完已回退 cubic）
| 拥塞控制 | 单流吞吐 | 154KB 耗时 |
|---|---|---|
| cubic（现状） | 10.8–14.0 KB/s | 11–14s |
| **bbr** | **45–60 KB/s** | **2.5–3.4s** |

## 影响 / 风险
- **正向**：跨境 bulk 吞吐 3–4×，降低 litellm 拉取 opencode.ai 大响应的延迟与抖动。
- **风险**：BBR 对同链路其它流的公平性；极端拥塞下可能加大排队队列。缓解：仅出口节点开启、保留开关、灰度观察一周。
- **与告警解耦**：健康探针已改 HEAD（#1038 / PR #1039），本改动不改变探针口径。

## 落地（后续 PR，本 ADR 不直接改生产）
- **持久化**：`/etc/modules-load.d/bbr.conf`(`tcp_bbr`) + `/etc/sysctl.d/99-bbr.conf`(`fq` + `bbr`)；或经 Flux 以特权 hostNetwork DaemonSet 下发。
- **回退**：`sysctl -w net.ipv4.tcp_congestion_control=cubic`，删除对应 sysctl.d。
- **观测**：`ss -ti`（cwnd/delivery_rate）、`scripts/egress-bench.sh`、`nstat TcpRetransSegs`。
- **节奏**：先在 `vm-proxy` 单点开启、观察一周，再推广到其它出口。

## 验证（2026-12-05，已在 vm-proxy 启用 BBR + fq）
| 指标 | 启用前 | 启用后 |
|---|---|---|
| 单流吞吐（154KB） | 10.8–14 KB/s | 33–69 KB/s |
| 单流耗时 | 11–14s | 2.2–4.7s |
| 4 路并发 aggregate | ~436 kbps | ~980 kbps |
| HEAD 延迟 | 1–2s | 0.8–1.2s |

单流约 **3–5×**；`litellm`/`squid` 无回归。
注：即便开了 BBR，旧整页探针 12 次仍有 1 次 `000`（跨境尾部偶发 stall）→ **探针必须改 HEAD**（#1039）。

## 备注
已按本 ADR 于 2026-12-05 在 `vm-proxy` 启用并持久化（`/etc/modules-load.d/bbr.conf` + `/etc/sysctl.d/99-bbr.conf`），Codify 于 `feat/edge-bbr-enable`（脚本 `scripts/enable-egress-bbr.sh` + runbook §5）。
