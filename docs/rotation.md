# 凭证轮换台账（1B/2B/3B 落实）

> 决策来源：infra#975（2026-12-03）。本文件只记**名称/日期/方法**，任何真值不进仓。
> 机器可读版：`docs/rotation.json`；到期检查由 `.github/workflows/rotation-check.yml` 每周一自动开单。

## 纪律

1. **轮换周期**：GitHub token / 云 AK / API key = 90 天；SSH key / SMTP / 服务口令 = 180 天。
2. **到期前 14 天**自动开 issue（每周一跑）；开单后由 owner 执行并在 issue 里留证据。
3. 轮换后**只改两处**：`gh secret set`（组织或仓级）+ 本台账 `last_rotated`，然后跑一次相关 bake 验证。
4. 新建 workflow 一律用细粒度 token（2A 增量推进），不再新增 classic PAT。
5. `--admin` 合并（1B）必须在 PR 描述或评论里写明理由。

## 组织级（link-seek）

| Secret | 用途 | 周期 | 上次 | 方法 |
|---|---|---|---|---|
| `AGENT_GITHUB_TOKEN` | CI/agent 主 token（classic PAT，权限待 2A 收敛） | 90d | 2026-10-20 | GitHub Settings → PAT 重新签发 → `gh secret set --org` |
| `PROD_GH_TOKEN` | 生产节点侧 GitHub 操作 | 90d | 2026-10-28 | 同上 |
| `ALI_AK` / `ALI_SK` | 阿里云 ECS 只读/运维 | 90d | 2026-11-17 | 阿里云 RAM → AccessKey 轮换 → 双 secret 同批更新 |
| `PROD_HCLOUD_AK` / `PROD_HCLOUD_SK` | 华为云 ECS/SWR/OBS | 90d | 2026-11-17 | 华为云 IAM → 新增 AK → 更新 secret → 验证 → 删旧 AK |
| `OCI_API_PRIVATE_KEY` / `OCI_FINGERPRINT` / `OCI_USER_OCID` / `OCI_TENANCY_OCID` / `OCI_REGION` | 甲骨文云 | 90d | 2026-11-16 | OCI Console → API key 新增 → 更新 fingerprint/private key |
| `SWR_LOGIN_USER` / `SWR_LOGIN_PASS` | SWR 镜像仓 | 90d | 2026-11-14 | 华为云 SWR → 长期登录指令重置 |
| `TS_API_KEY` | Tailscale API（ACL/设备） | 90d | 2026-10-22 | Tailscale admin → Keys → 新建 → 删旧 |
| `TS_OAUTH_CLIENT_ID` / `TS_OAUTH_CREDENTIALS` | Tailscale OAuth（mint 临时 key） | 90d | 2026-10-30 | Tailscale admin → OAuth clients → 轮换 secret |
| `OPENCODE_API_KEY` / `OPENCODE_API_KEY_BULK` | 模型网关 | 90d | 2026-12-03 | `rotate-opencode-key` workflow（已自动化） |
| `MAAS_KEY` | 华为 MAAS | 90d | 2026-11-17 | 华为云控制台 → 重建 key |
| `LMNR_PROJECT_API_KEY` | Laminar 观测 | 90d | 2026-11-12 | Laminar 控制台 |
| `TVLY_DEV` | Tavily 搜索 | 90d | 2026-11-05 | Tavily 控制台 |
| `NPM_TOKEN` | npm 发布 | 90d | 2026-10-30 | npm → Access Tokens → 新建（Automation）→ 删旧 |
| `CF_PARENT_TOKEN` | Cloudflare 父 token（签发 90d 子 token） | 90d | 2026-10-27 | CF Dashboard → API Tokens |
| `CI_KUBE_TOKEN` / `CI_KUBE_CA` | CI 集群凭证 | 90d | 2026-11-26 | `ci-token-mint` workflow（自带 90d 过期，重跑即轮换） |
| `PROD_SMTP_PASS` | 163 SMTP 授权码 | 180d | 2026-10-27 | 163 邮箱 → 设置 → 授权码重置 |
| `PROD_OPENCODE_SERVER_PASSWORD` | 实例入口口令 | 180d | 2026-10-16 | `openssl rand` 生成 → 更新 secret → 滚动重启 |

## 仓级（link-seek/infra）

| Secret | 用途 | 周期 | 上次 | 方法 |
|---|---|---|---|---|
| `PROD_SSH_KEY` | 节点 SSH（tssh，key-only） | 180d | 2026-10-15 | `ssh-keygen` 新 key → 铺公钥到节点 → 更新 secret → 验 tssh → 删旧公钥 |
| `CADDY_SSH_KEY` | Caddy 边缘机 | 180d | 2026-10-14 | 同上（edge 节点） |
| `TAILSCALE_AUTH_KEY_PROD` | 节点入网（旧模式，待迁 mint） | 90d | 2026-10-15 | Tailscale admin → Auth keys；长期方向见 #150 P1 |
| `PROD_BROWSERLESS_TOKEN` | browserless 入口 | 90d | 2026-11-18 | `openssl rand` → 更新 secret + 消费方 env |
| `OD_PROD_ENV` | 设计链路 env 合集 | 90d | 2026-10-16 | 逐项核对后整体更新 |

## 待办（2A 增量）

- 新 workflow 用 fine-grained PAT / GitHub App token；存量 classic PAT 在下次轮换时评估能否降为 fine-grained（先看该 token 被哪些 workflow 用）。
- `AGENT_GITHUB_TOKEN` 当前含 `admin:enterprise`/`admin:org`/`delete_repo`，属最高危；下次轮换优先处理。
