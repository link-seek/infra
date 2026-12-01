# PR 分流（shadow → enforce）

> 目标：把「每张 PR 都要人点一次 Approve」拆成三层——机械可判的直接过、内容相关的交模型、剩下的留给人。
> 当前阶段：**shadow**（只判定、只评论，不 approve、不 merge）。

## 三层

| 层 | 判据 | 谁能批 | 典型改动 |
|---|---|---|---|
| **L0** | 纯文档/纯声明，或 diff 逐行都是 `tag/digest/version/revision` 引用 | 固定规则 | `docs/**`、`iac/terraform/cloudflare/**`、`edge/cloudflare/**`、`git-docker-images.yaml`、`helmrelease-*` 只改 tag |
| **L1** | 内容相关：需要读懂 diff 才能判「效果」 | 模型（白名单效果内，两次判定一致） | replicas/resources/探针调整、非逐行的引用改动、普通注释 |
| **L2** | 执行者/访问控制/生命周期/密钥/破坏性 | 人 | `.github/**`、`acl/**`、`k8s/kyverno*`、`rbac-*`、`node/**`、`renovate.json` |

## 判定流程

```
files = PR 改动列表
if 命中 L2 路径                     -> L2 / HUMAN（代码内短路，模型无权降级）
elif 文件>30 或 行>500              -> L1 / HUMAN（大杂烩不自动）
elif 全员 L0 且引用行逐行核对通过     -> L0 / CLEAN
else                               -> L1 / 模型判 effects
     effects ⊆ {reference,resources,docs} 且无违规 -> CLEAN（再复核一次，两次一致才放行）
     命中 {executor,access,secrets,structure,destructive} -> HUMAN
     模型超时/解析失败/patch 缺失 -> CANNOT_JUDGE（fail-closed）
```

规则在 `ops/pr-triage-rules.yaml`（路径白名单、引用行正则、上限、效果集合），改策略不用改代码。
L2 列表写死在规则文件里，脚本不做「AI 说可以就降级」这种事。

## 影子模式怎么看结果

- 每个 PR 会有一条 sticky 评论（标记 `<!-- pr-triage -->`），内容 = 层 / 效果 / 结论 / 依据；
- job summary 里同样有一份；
- 复盘历史 PR：`gh workflow run pr-triage.yml -f pr=<number>`（不写评论）；
- 周校准报告（`-f limit=N`，默认周一自动跑）字段：
  样本（merged / closed-unmerged）、已合并里自动通过率、L1 判定 avg/max 耗时、
  **关闭未合并但影子会放行**、**自动放行后被 revert**，以及每个 PR 的层/效果/revert 指向；
- 规则回归：`python3 scripts/pr_triage.py --selftest`（25 例，工作流每次都跑）。

## 校准记录

（每次跑完一批历史 PR 就把分布和误判记在这里）

| 日期 | 样本 | L0 | L1-CLEAN | L1-HUMAN | L2 | 备注 |
|---|---|---|---|---|---|---|
| 2026-12-01 | 本地初始样本（60 个已合并 PR） | 29 (48.3%) | 3 (5.0%) | 5 (8.3%) | 23 (38.3%) | 自动 53.3%；L1 avg 46s / max 88s（beam-free，LiteLLM 同模型） |
| 2026-12-01 | **Actions 基线** `limit=60`（59 个已合并） | 29 (49.2%) | 2 (3.4%) | 3 (5.1%) | 25 (42.4%) | **自动 31/59 = 52.5%**；run 46621640345，全流程 3m52s；0 个 CANNOT_JUDGE |
| 2026-12-01 | 对照实际结果（80 个已关闭 PR：77 合并 / 3 关闭） | — | — | — | — | 已合并里 33 个会被自动放行（43%）；关闭未合并只有 1 个被放行，且是自制 smoke PR #993（验证完主动关的），**真实误放行 0** |
| 2026-12-01 | **Actions 增强基线** `limit=60`（59 合并 + 1 关闭） | 29 | 1 | 4 | 25 | 自动 30/59=51%；**L1 avg 52.8s / max 117.7s**（Actions 实测）；「关闭未合并但会放行」= 1（仍是 #993） |
| 2026-12-01 | **Actions 基线 v2（#995 收紧后）** `limit=60`（57 合并 + 3 关闭） | 26 | 0 | 5 | 26 | 自动 26/57=**46%**（env/config 不再放行）；L1 avg 14.7s / max 24.6s；「关闭但会放行」2 = #993/#996（均为自制 smoke，**真实误放行 0**）；被 revert 0 |

说明：Actions 基线用 `limit=60`，比初始样本晚了几小时，新合并的 PR 里 workflow/kyverno 类偏多，
所以 L2 占比升到 42.4%、自动率落在 52.5%。分布会随提交类型波动，长期看趋势而不是单次数值。

### 稳定性实测（2026-12-01，3 个 L1 PR × 3 次）

| PR | 三次结论 | 现象 |
|---|---|---|
| #987（helmrelease 加 env） | CLEAN / CLEAN / CLEAN | 结论稳，但效果集合在 `spec` 与 `spec+docs` 间漂；另一次 Actions 跑出 HUMAN(access) |
| #947（cognee 镜像 + broker env） | HUMAN / HUMAN / HUMAN | 本地稳定 HUMAN(secrets)，但 Actions 某次跑出 CLEAN(reference,spec) |
| #952（同类型 env 改动） | CANNOT_JUDGE（模型超时） | 长 diff 下模型偶发不可用 |

结论：**env/args 这类「配置」改动是判定漂移的集中区**。因此做了两处收紧：

1. 效果分类拆出 `config`（env/args/command），归入**不允许自动批准**；`spec` 改名为 `resources`，
   只覆盖 replicas/resources/探针/超时。
2. CLEAN 结论**复核一次**：同一 PR 两次都 CLEAN 且效果集合一致才放行，否则按不一致转人工。

收紧后的回归：`#924`（去掉 `replicaCount: 0`）→ CLEAN(resources)；`#987`（加 env）→ HUMAN(config)。

另：revert 检测最初把「标题里讨论 revert」的 PR 也当成回滚（`#995` 被误标），已收紧为
**只认标题以 `revert/回滚/回退` 开头**，并对回滚者去重。

首轮校准的观察：

- **L2 里 9 个是 `clusters/k3s/kyverno-protect-base.yaml`**（PolicyException 名单），确认这类改动必须人审；
  其次是 `.github/workflows/opencode-ops-deploy.yml`（3）和 `CODEOWNERS`（2）。
- **L1 的 5 个 HUMAN 全部合理**：`#947`/`#952` 新增 `COGNEE_BROKER_TOKEN` 的 `secretKeyRef`（新 Secret 依赖，
  起不来就是 CrashLoop），`#923`/`#926` 新增 RBAC/PVC 资源（structure），`#951` 把 Flux Kustomization 的
  path 换目录（structure）。
- **L1 的 3 个 CLEAN**：`#924` 去掉 `replicaCount: 0`（scale up）、`#938` digest + env、`#987` 新增 env（无凭据）。
- 误判观察：`#947`/`#952` 的 `COGNEE_BROKER_URL` 是普通 URL，模型把整个 env 块判成 secrets 而升级——
  **偏保守，可接受**；如果后续觉得太吵，可以在 prompt 里区分「新增 secretKeyRef」与「普通 value」。

## 开 enforce 的前置条件

1. 连续 2 周 shadow 结果里，L0/L1-CLEAN 的 PR **没有**出现「本该人审却被自动放行」的情况；
2. 自动通过的比例稳定（低于 30% 说明规则太紧，高于 80% 要复核是否放太松）；
3. 抽检 10% 自动通过的 PR，人工确认无误；
4. 接 approve 时用独立身份（`bot-xyc`，有 write，批准会计入 required review），且 `enforce` 模式仍只做 approve，**不做** apply。
