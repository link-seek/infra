#!/usr/bin/env python3
"""PR 分流（shadow 模式）：判定一个 PR 该走 L0/L1/L2 哪条门，只记录不动作。

设计要点：
  * 固定规则判「事实」（路径、是否只改引用、文件数/行数）；
  * 模型只判「效果类别」（reference/spec/docs 可自动，executor/access/secrets/structure/destructive 转人工）；
  * L2 路径在代码里短路，模型无权降级；
  * 任何异常（模型超时、解析失败、patch 缺失）一律 fail-closed → 转人工。

用法：
  python3 scripts/pr_triage.py --repo O/R --pr 123 --rules ops/pr-triage-rules.yaml
  python3 scripts/pr_triage.py --selftest
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

MARKER = "<!-- pr-triage -->"
TIERS = {"L0": 0, "L1": 1, "L2": 2}


# --------------------------------------------------------------------------- 工具

def glob_to_re(pattern: str) -> re.Pattern:
    """`**` 跨目录，`*` 不跨目录，`?` 单字符。"""
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*" and pattern[i:i + 2] == "**":
            out.append(".*")
            i += 2
            if i < len(pattern) and pattern[i] == "/":
                i += 1
            continue
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def _split(s: str) -> list[str]:
    return [p for p in (s or "").split() if p]


def changed_lines(patch: str | None) -> list[str]:
    if not patch:
        return []
    return [ln for ln in patch.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]


def gh(*args: str) -> str:
    cp = subprocess.run(["gh", *args], capture_output=True, text=True)
    if cp.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)}: {cp.stderr.strip()[:400]}")
    return cp.stdout


def pr_files(repo: str, pr: int) -> list[dict]:
    files, page = [], 1
    while True:
        chunk = json.loads(gh("api", f"repos/{repo}/pulls/{pr}/files?per_page=100&page={page}"))
        files.extend(chunk)
        if len(chunk) < 100:
            return files
        page += 1


# --------------------------------------------------------------------------- 规则

class Rules:
    def __init__(self, doc: dict):
        l0 = doc.get("l0") or {}
        limits = doc.get("limits") or {}
        self.l0_globs = [glob_to_re(g) for g in l0.get("globs") or []]
        self.l0_ref_only = [glob_to_re(g) for g in l0.get("ref_only_globs") or []]
        self.l0_generated = [glob_to_re(g) for g in l0.get("generated_globs") or []]
        self.ref_patterns = [re.compile(p) for p in doc.get("reference_line_patterns") or []]
        self.l2_globs = [glob_to_re(g) for g in (doc.get("l2") or {}).get("globs") or []]
        self.max_files = int(limits.get("max_files", 30))
        self.max_lines = int(limits.get("max_changed_lines", 500))
        effects = doc.get("effects") or {}
        self.allowed_effects = set(effects.get("allowed") or [])
        self.denied_effects = set(effects.get("denied") or [])

    def match(self, patterns: list[re.Pattern], path: str) -> bool:
        return any(p.match(path) for p in patterns)

    def is_l2(self, path: str) -> bool:
        return self.match(self.l2_globs, path)

    def is_l0_plain(self, path: str) -> bool:
        return self.match(self.l0_globs, path)

    def is_l0_ref_only(self, path: str) -> bool:
        return self.match(self.l0_ref_only, path)

    def is_generated(self, path: str) -> bool:
        return self.match(self.l0_generated, path)

    def ref_only_diff_ok(self, patch: str | None) -> tuple[bool, str]:
        lines = changed_lines(patch)
        if not patch:
            return False, "patch 缺失（二进制或过大），无法确认只改引用"
        if not lines:
            return False, "没有可识别的改动行"
        bad = [ln for ln in lines if not any(p.match(ln) for p in self.ref_patterns)]
        if bad:
            return False, f"含非引用行：{bad[0].strip()[:80]}"
        return True, "全部为引用行"


# --------------------------------------------------------------------------- 分类

def classify(files: list[dict], rules: Rules) -> dict:
    names = [f["filename"] for f in files]
    changed = sum(int(f.get("additions", 0)) + int(f.get("deletions", 0)) for f in files)
    if not names:
        return {"tier": "L1", "verdict": "CANNOT_JUDGE", "effects": [], "action": "human",
                "reasons": ["PR 没有可读的改动文件"], }

    # 1) L2 短路：路径本身不可自动
    l2_hits = [n for n in names if rules.is_l2(n)]
    if l2_hits:
        return {
            "tier": "L2",
            "verdict": "HUMAN",
            "effects": ["executor-or-access"],
            "reasons": [f"命中 L2 路径：{p}" for p in l2_hits[:5]],
            "action": "human",
        }

    # 2) 超限：大杂烩 PR 转人工（L1 让模型看，但不自动批）
    if len(files) > rules.max_files or changed > rules.max_lines:
        return {
            "tier": "L1",
            "verdict": "HUMAN",
            "effects": ["oversize"],
            "reasons": [f"改动超限：{len(files)} 文件 / {changed} 行（上限 {rules.max_files}/{rules.max_lines}）"],
            "action": "human",
        }

    # 3) L0：全部命中白名单，且「只改引用」的文件逐行核对
    if all(rules.is_l0_plain(n) or rules.is_l0_ref_only(n) for n in names):
        reasons, ok = [], True
        for f in files:
            name = f["filename"]
            if rules.is_l0_ref_only(name):
                if f.get("status") != "modified":
                    ok, why = False, f"{name}: 状态为 {f.get('status')}，不是纯修改"
                else:
                    ok, why = rules.ref_only_diff_ok(f.get("patch"))
                reasons.append(f"{name}: {why}")
                if not ok:
                    break
            elif rules.is_generated(name) and f.get("status") != "modified":
                ok, why = False, f"{name}: 生成文件只能改内容，不能 {f.get('status')}"
                reasons.append(why)
                break
        if ok:
            return {
                "tier": "L0",
                "verdict": "CLEAN",
                "effects": ["reference-or-declaration"],
                "reasons": reasons or [f"{len(names)} 个文件均为白名单路径"],
                "action": "auto-approve",
            }
        # 看起来是「只改引用」但其实不是：交给模型判效果，别一刀切转人工
        if any("patch 缺失" in r for r in reasons):
            return {"tier": "L1", "verdict": "CANNOT_JUDGE", "effects": ["unknown"],
                    "reasons": reasons, "action": "human"}
        return {"tier": "L1", "verdict": "PENDING_AI", "effects": [], "reasons": reasons, "action": "judge"}

    # 4) 其余交给模型
    return {"tier": "L1", "verdict": "PENDING_AI", "effects": [], "reasons": [], "action": "judge"}


# --------------------------------------------------------------------------- 模型

ALLOWED_EFFECTS = ("reference", "spec", "docs")
DENIED_EFFECTS = ("executor", "access", "secrets", "structure", "destructive")

PROMPT = """你是 PR 分流器。只判断「这个 PR 的改动效果属于哪一类」，不要评论风格。

允许自动批准的效果（只能从这些里选）：
- reference：只改镜像 tag/digest、chart 版本、同步间隔、仓库 URL
- resources：只改 replicas / resources / 探针 / 超时（不含 env/args/command）
- docs：只改注释或说明文字

必须转人工的效果（命中任一 → verdict=BLOCK）：
- config：改动 env / args / command / 配置内容（运行时行为会变，哪怕只是加一个 value）
- executor：改 CI/workflow/脚本执行逻辑/action
- access：改 RBAC、ACL、NetworkPolicy、ingress 暴露面、ServiceAccount
- secrets：出现明文密钥、新 Secret 引用、token/证书
- structure：新增/删除资源、CRD、webhook、Kyverno 策略、StorageClass、namespace
- destructive：删除数据、缩短保留期、force/--admin 类操作

硬性约束（违反任一条 → BLOCK）：
1. 镜像必须 digest pin（@sha256:），不得 :latest
2. 工作负载必须有 resources.requests/limits
3. 不得出现 hostPath / privileged / hostNetwork
4. 不得把白名单外的 registry 写进清单
5. 不得出现明文凭据：密码、token、私钥（BEGIN PRIVATE KEY）、ghp_/gho_/sk-/AKIA 前缀、
   或 32 位以上随机串。普通配置字面量（team、1、http://...、日志级别）**不算**凭据。
6. 新增 env 允许；但如果 env 值看起来是凭据、或新增 secretKeyRef 指向明显不存在的 Secret，则 BLOCK。

输出严格 JSON，不要 markdown：
{"verdict":"CLEAN|BLOCK","effects":["..."],"reasons":["file:line 说明"],"confidence":0.0-1.0}
只有在所有 effects 都属于允许集合、且没有违反硬性约束时才 CLEAN；不确定就 BLOCK。"""


def llm_judge(files: list[dict], rules: Rules, model: str, base: str, key: str) -> dict:
    # fail-closed：只要有一个文件放不下（单文件 8k / 总预算 60k），就拒绝审阅、转人工。
    # 绝不截断后继续判——截掉的部分可能正好藏着密钥或危险改动。
    budget, chunks = 60000, []
    for f in files:
        patch = f.get("patch")
        if patch is None:
            raise ValueError(f"{f['filename']}: 没有 patch（二进制/过大），拒绝部分审阅")
        if len(patch) > 8000:
            raise ValueError(f"{f['filename']}: patch {len(patch)} 字符超过单文件上限 8000，拒绝截断审阅")
        chunk = f"### {f['filename']} ({f.get('status')}, +{f.get('additions')}/-{f.get('deletions')})\n{patch}"
        if len(chunk) > budget:
            raise ValueError(f"{f['filename']}: 超出总预算，拒绝部分审阅")
        budget -= len(chunk)
        chunks.append(chunk)
    user = "改动文件：\n" + "\n".join(chunks)
    payload = {"model": model, "temperature": 0,
               "messages": [{"role": "system", "content": PROMPT},
                            {"role": "user", "content": user}]}
    import uuid

    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}",
               "x-api-key": key, "Accept": "application/json",
               # OpenCode Go 订阅端点要求会话头（缺了会被拒绝，且不一定是 400）
               "x-opencode-session": os.environ.get("OPENCODE_SESSION_ID") or str(uuid.uuid4()),
               "User-Agent": "opencode-pr-triage/0.1"}
    req = urllib.request.Request(base.rstrip("/") + "/chat/completions",
                                 data=json.dumps(payload).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = (exc.read() or b"")[:400].decode("utf-8", "replace")
        raise ValueError(f"HTTP {exc.code}: {detail}") from exc
    text = data["choices"][0]["message"]["content"] or ""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"模型没有返回 JSON：{text[:200]}")
    return json.loads(m.group(0))


def apply_ai_verdict(ai: dict, rules: Rules, hint: list[str] | None = None) -> dict:
    effects = [e for e in (ai.get("effects") or []) if isinstance(e, str)]
    verdict = (ai.get("verdict") or "").upper()
    reasons = [str(r)[:200] for r in (ai.get("reasons") or [])][:6]
    if hint:
        reasons = [f"规则线索：{h}" for h in hint] + reasons
    denied = sorted(set(effects) & rules.denied_effects) or sorted(set(effects) - rules.allowed_effects)
    # 空 effects 不能当 CLEAN：模型没做分类就不批
    if not effects or denied or verdict != "CLEAN":
        extra = []
        if not effects:
            extra.append("模型未给出效果分类，按不确定处理")
        if denied:
            extra.append(f"效果不在允许集合：{', '.join(denied)}")
        if verdict != "CLEAN":
            extra.append(f"模型结论为 {verdict or '空'}")
        return {"tier": "L1", "verdict": "HUMAN", "effects": effects, "action": "human",
                "reasons": reasons + extra}
    return {"tier": "L1", "verdict": "CLEAN", "effects": effects, "reasons": reasons,
            "action": "auto-approve", "confidence": ai.get("confidence")}


# --------------------------------------------------------------------------- 输出

def render_md(result: dict, repo: str, pr: int) -> str:
    icon = {"CLEAN": "✅", "HUMAN": "🖐", "BLOCK": "⛔", "CANNOT_JUDGE": "❔"}.get(result["verdict"], "•")
    lines = [
        MARKER,
        f"## {icon} PR 分流（shadow）：`{result['tier']}` → {result['action']}",
        "",
        f"- PR：`{repo}#{pr}`",
        f"- 判定层：**{result['tier']}**（L0 固定规则 / L1 模型 / L2 人工）",
        f"- 效果：`{', '.join(result.get('effects') or []) or 'n/a'}`",
        f"- 结论：**{result['verdict']}**"
        + (f"（置信度 {result['confidence']:.2f}）" if isinstance(result.get("confidence"), (int, float)) else ""),
        "",
    ]
    if result.get("reasons"):
        lines.append("依据：")
        lines += [f"- {r}" for r in result["reasons"]]
        lines.append("")
    lines += [
        "> shadow 模式：本检查只判定、不 approve、不 merge。"
        "L2 路径写死在脚本里，模型无权降级。",
    ]
    return "\n".join(lines)


def upsert_comment(repo: str, pr: int, body: str) -> None:
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(body)
        path = fh.name
    try:
        comments = json.loads(gh("api", f"repos/{repo}/issues/{pr}/comments?per_page=100"))
        mine = next((c for c in comments if (c.get("body") or "").lstrip().startswith(MARKER)), None)
        if mine:
            gh("api", "-X", "PATCH", f"repos/{repo}/issues/comments/{mine['id']}", "-F", f"body=@{path}")
        else:
            gh("api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments", "-F", f"body=@{path}")
    finally:
        os.unlink(path)


# --------------------------------------------------------------------------- 主流程

def model_config(model_env: str | None) -> tuple[str, str]:
    """OPENCODE_MODEL 是 JSON（cli/apiBase/fallback），也接受纯字符串。"""
    raw = (model_env or "").strip()
    if raw.startswith("{"):
        try:
            cfg = json.loads(raw)
            return (cfg.get("cli") or cfg.get("model") or ""), (cfg.get("apiBase") or "")
        except Exception:  # noqa: BLE001
            return "", ""
    return raw, ""


def reconcile(first: dict, second: dict) -> dict:
    """两次判定必须同结论、同效果集合，否则按不确定处理。"""
    if first["verdict"] == "CLEAN" and second["verdict"] == "CLEAN" \
            and set(first.get("effects") or []) == set(second.get("effects") or []):
        return first
    return {"tier": "L1", "verdict": "HUMAN", "effects": first.get("effects") or [], "action": "human",
            "reasons": [f"两次判定不一致：{first['verdict']}({','.join(first.get('effects') or [])}) "
                        f"vs {second['verdict']}({','.join(second.get('effects') or [])})"]}


def decide(files: list[dict], rules: Rules, model: str | None = None) -> dict:
    result = classify(files, rules)
    if result["action"] == "judge":
        keys = [k for k in (os.environ.get("TRIAGE_LLM_KEY"),
                            os.environ.get("OPENCODE_API_KEY_BULK"),
                            os.environ.get("OPENCODE_API_KEY"),
                            os.environ.get("LITELLM_API_KEY")) if k]
        mdl, cfg_base = model_config(model or os.environ.get("TRIAGE_MODEL"))
        base = (os.environ.get("TRIAGE_LLM_BASE_URL") or cfg_base
                or os.environ.get("LITELLM_BASE_URL")
                or "https://opencode.ai/inference/go/openai/v1")
        mdl = mdl or "beam-free"
        if mdl.startswith("opencode-go/"):
            mdl = mdl.split("/", 1)[1]
        if not keys:
            result = {"tier": "L1", "verdict": "CANNOT_JUDGE", "effects": [], "action": "human",
                      "reasons": ["缺少模型凭据（OPENCODE_API_KEY/LITELLM_API_KEY），fail-closed"]}
        else:
            hint = result.get("reasons") if result.get("verdict") == "PENDING_AI" else None
            errors = []
            for key in keys:
                try:
                    first = apply_ai_verdict(llm_judge(files, rules, mdl, base, key), rules, hint)
                    # CLEAN 才复核一次：同一 PR 两次都 CLEAN 且效果集合一致才放行
                    if first["verdict"] == "CLEAN":
                        second = apply_ai_verdict(llm_judge(files, rules, mdl, base, key), rules, hint)
                        first = reconcile(first, second)
                    result = first
                    break
                except Exception as exc:  # noqa: BLE001 - fail-closed 是设计
                    errors.append(f"{type(exc).__name__}: {exc}"[:300])
            else:
                result = {"tier": "L1", "verdict": "CANNOT_JUDGE", "effects": [], "action": "human",
                          "reasons": ["模型判定失败，fail-closed：" + " / ".join(errors)]}
    result["file_count"] = len(files)
    result["changed_lines"] = sum(int(f.get("additions", 0)) + int(f.get("deletions", 0)) for f in files)
    return result


def load_rules(path: str) -> Rules:
    import yaml  # 只在真正跑的时候需要

    return Rules(yaml.safe_load(open(path, encoding="utf-8")))


def run(repo: str, pr: int, rules_path: str, mode: str, comment: bool, model: str | None) -> dict:
    rules = load_rules(rules_path)
    files = pr_files(repo, pr)
    result = decide(files, rules, model)
    result["mode"] = mode
    body = render_md(result, repo, pr)
    if comment:
        upsert_comment(repo, pr, body)
    return {"result": result, "markdown": body}


# 只认「标题以 revert/回滚/回退 开头」的 PR；正文里的提及不算（会把讨论 revert 的 PR 误判成回滚）。
REVERT_RE = re.compile(r"^\s*(?:revert\b|回滚|回退)", re.I)


def revert_refs(prs: list[dict]) -> dict[int, list[int]]:
    """启发式：revert 类 PR → 它回滚的 PR 号。标题优先，正文只在标题命中时解析。"""
    refs: dict[int, list[int]] = {}
    for p in prs:
        title = p.get("title") or ""
        if not REVERT_RE.search(title):
            continue
        for n in re.findall(r"#(\d{2,5})", title + " " + (p.get("body") or "")):
            lst = refs.setdefault(int(n), [])
            if p["number"] not in lst:
                lst.append(p["number"])
    return refs


def calibrate(repo: str, rules_path: str, limit: int, model: str | None) -> dict:
    """复盘最近 limit 个已关闭 PR：分层统计 + 与「实际是否合并」对照，不写评论。"""
    import time

    rules = load_rules(rules_path)
    prs = json.loads(gh("api", f"repos/{repo}/pulls?state=closed&per_page={limit}&sort=updated&direction=desc"))
    rows = []
    for p in prs:
        files = pr_files(repo, p["number"])
        t0 = time.monotonic()
        r = decide(files, rules, model)
        r["ms"] = int((time.monotonic() - t0) * 1000)
        r["pr"] = p["number"]
        r["merged"] = bool(p.get("merged_at"))
        r["title"] = (p.get("title") or "")[:60]
        rows.append(r)

    reverted = revert_refs(prs)
    for r in rows:
        r["reverted_by"] = reverted.get(r["pr"], [])

    merged = [r for r in rows if r["merged"]]
    unmerged = [r for r in rows if not r["merged"]]

    def dist(rs: list[dict]) -> dict:
        c = {}
        for r in rs:
            k = f"{r['tier']}/{r['verdict']}"
            c[k] = c.get(k, 0) + 1
        return c

    auto = [r for r in merged if r["action"] == "auto-approve"]
    l1 = [r for r in rows if r["tier"] == "L1"]
    false_pos = [r for r in unmerged if r["action"] == "auto-approve"]
    auto_reverted = [r for r in auto if r["reverted_by"]]
    md = [MARKER, "## 📊 pr-triage 周校准", "",
          f"- 样本：最近 {len(rows)} 个已关闭 PR（merged {len(merged)} / closed-unmerged {len(unmerged)}）",
          f"- 已合并里可自动通过：**{len(auto)}**（{round(len(auto) * 100 / max(len(merged), 1))}%）",
          f"- L1 判定耗时：avg {sum(r['ms'] for r in l1) // max(len(l1), 1)}ms，max {max([r['ms'] for r in l1] or [0])}ms",
          f"- ⚠️ 关闭未合并但影子会放行：**{len(false_pos)}**",
          f"- ⚠️ 自动放行后又被 revert：**{len(auto_reverted)}**", "",
          "| 判定（已合并） | 数量 |", "|---|---|"]
    md += [f"| {k} | {v} |" for k, v in sorted(dist(merged).items())]
    if unmerged:
        md += ["", "| 判定（关闭未合并） | 数量 |", "|---|---|"]
        md += [f"| {k} | {v} |" for k, v in sorted(dist(unmerged).items())]
    md += ["", "| PR | 状态 | 层 | 结论 | 效果 | 耗时 | revert | 标题 |", "|---|---|---|---|---|---|---|---|"]
    md += [f"| #{r['pr']} | {'merged' if r['merged'] else 'closed'} | {r['tier']} | {r['verdict']} | "
           f"{', '.join(r.get('effects') or [])} | {r['ms']}ms | "
           f"{', '.join('#%d' % x for x in r['reverted_by']) or '-'} | {r['title']} |" for r in rows]
    body = "\n".join(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(body + "\n")
    if os.environ.get("CALIBRATE_OUT"):
        with open(os.environ["CALIBRATE_OUT"], "w", encoding="utf-8") as fh:
            fh.write(body)
    return {"counts": dist(merged), "auto": len(auto), "total": len(rows),
            "merged": len(merged), "unmerged": len(unmerged), "false_pos": len(false_pos),
            "auto_reverted": len(auto_reverted),
            "markdown": body}


# --------------------------------------------------------------------------- selftest

def selftest() -> int:
    R = Rules({
        "limits": {"max_files": 3, "max_changed_lines": 50},
        "l0": {
            "globs": ["docs/**", "iac/terraform/cloudflare/**"],
            "ref_only_globs": ["clusters/k3s/git-docker-images.yaml", "clusters/k3s/helmrelease-*.yaml"],
            "generated_globs": ["clusters/k3s/git-docker-images.yaml"],
        },
        "reference_line_patterns": [r"^\s*[-+]?\s*(?:tag|digest|version|revision|newTag|image|interval):"],
        "l2": {"globs": [".github/**", "acl/**", "k8s/kyverno*/**", "clusters/k3s/rbac-*.yaml", "renovate.json"]},
        "effects": {"allowed": ["reference", "resources", "docs"],
                    "denied": ["config", "executor", "access", "secrets", "structure", "destructive"]},
    })

    def f(name, status="modified", patch="", adds=1, dels=1):
        return {"filename": name, "status": status, "patch": patch,
                "additions": adds, "deletions": dels}

    cases = [
        ("docs only", [f("docs/a.md", patch="+hello")], "L0", "CLEAN"),
        ("cf tf", [f("iac/terraform/cloudflare/dns.tf", patch='-  name = "a"')], "L0", "CLEAN"),
        ("digest only", [f("clusters/k3s/git-docker-images.yaml",
                           patch='-    digest: sha256:aa\n+    digest: sha256:bb')], "L0", "CLEAN"),
        ("helm tag only", [f("clusters/k3s/helmrelease-x.yaml",
                             patch='-      tag: 1.0\n+      tag: 1.1')], "L0", "CLEAN"),
        ("helm adds env", [f("clusters/k3s/helmrelease-x.yaml",
                             patch='+      env:\n+        - name: X')], "L1", "PENDING_AI"),
        ("workflow", [f(".github/workflows/x.yml", patch="+on: push")], "L2", "HUMAN"),
        ("kyverno", [f("k8s/kyverno-policies/p.yaml", patch="+x")], "L2", "HUMAN"),
        ("rbac", [f("clusters/k3s/rbac-agents.yaml", patch="+x")], "L2", "HUMAN"),
        ("acl", [f("acl/policy.hujson", patch="+x")], "L2", "HUMAN"),
        ("oversize", [f("docs/%d.md" % i, patch="+x") for i in range(4)], "L1", "HUMAN"),
        ("deleted helmrelease", [f("clusters/k3s/helmrelease-x.yaml", status="removed")], "L1", "PENDING_AI"),
        ("binary patch", [f("clusters/k3s/git-docker-images.yaml", patch=None)], "L1", "CANNOT_JUDGE"),
        ("mixed docs+script", [f("docs/a.md", patch="+x"), f("scripts/new.sh", patch="+#!/bin/sh")], "L1", "PENDING_AI"),
        ("empty pr", [], "L1", "CANNOT_JUDGE"),
        ("renovate config", [f("renovate.json", patch='+  "automerge": true')], "L2", "HUMAN"),
    ]
    bad = 0
    for name, files, tier, verdict in cases:
        got = classify(files, R)
        ok = got["tier"] == tier and got["verdict"] == verdict
        bad += 0 if ok else 1
        print(f"{'ok ' if ok else 'FAIL'} {name:22s} -> {got['tier']}/{got['verdict']} (expect {tier}/{verdict})")
    # 模型结论护栏：空 effects / 越界 effects / 非 CLEAN 都不能批
    guard_cases = [
        ({"verdict": "CLEAN", "effects": []}, "HUMAN"),
        ({"verdict": "CLEAN", "effects": ["resources"]}, "CLEAN"),
        ({"verdict": "CLEAN", "effects": ["config"]}, "HUMAN"),
        ({"verdict": "CLEAN", "effects": ["structure"]}, "HUMAN"),
        ({"verdict": "BLOCK", "effects": ["resources"]}, "HUMAN"),
    ]
    for ai, expect in guard_cases:
        got = apply_ai_verdict(ai, R)["verdict"]
        ok = got == expect
        bad += 0 if ok else 1
        print(f"{'ok ' if ok else 'FAIL'} {'ai guard ' + str(ai['effects']):22s} -> {got} (expect {expect})")

    # revert 解析
    rev = revert_refs([
        {"number": 900, "title": "revert(kyverno): drop policy (#899)", "body": ""},
        {"number": 901, "title": "fix: normal change", "body": "rolls back #898"},
        # 标题提到 revert（讨论该功能）但本身不是回滚 → 不应命中
        {"number": 902, "title": "feat: add revert detection (#900)", "body": "回滚 #899"},
    ])
    rev_ok = rev.get(899) == [900] and 898 not in rev and rev.get(900) != [902]
    bad += 0 if rev_ok else 1
    print(f"{'ok ' if rev_ok else 'FAIL'} {'revert refs':22s} -> {rev}")

    # 两次判定一致性
    rec_cases = [
        ({"verdict": "CLEAN", "effects": ["resources"]}, {"verdict": "CLEAN", "effects": ["resources"]}, "CLEAN"),
        ({"verdict": "CLEAN", "effects": ["resources"]}, {"verdict": "CLEAN", "effects": ["reference"]}, "HUMAN"),
        ({"verdict": "CLEAN", "effects": ["resources"]}, {"verdict": "HUMAN", "effects": []}, "HUMAN"),
    ]
    for a, b, expect in rec_cases:
        got = reconcile(a, b)["verdict"]
        ok = got == expect
        bad += 0 if ok else 1
        print(f"{'ok ' if ok else 'FAIL'} {'reconcile ' + a['effects'][0]:22s} -> {got} (expect {expect})")

    # 预算护栏：超单文件上限必须抛错（fail-closed），不能静默截断
    try:
        llm_judge([{"filename": "x.yaml", "status": "modified", "patch": "a" * 9000,
                    "additions": 1, "deletions": 0}], R, "m", "http://127.0.0.1:1", "k")
        budget_ok = False
        why = "静默截断（fail-open）"
    except ValueError:
        budget_ok = True
        why = "超限抛错"
    bad += 0 if budget_ok else 1
    print(f"{'ok ' if budget_ok else 'FAIL'} {'budget guard':22s} -> {why}")

    total = len(cases) + 2 + len(guard_cases) + len(rec_cases)
    print(f"selftest: {total - bad}/{total} passed")
    return 0 if bad == 0 else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo")
    ap.add_argument("--pr", type=int)
    ap.add_argument("--rules", default="ops/pr-triage-rules.yaml")
    ap.add_argument("--mode", default="shadow", choices=["shadow", "enforce"])
    ap.add_argument("--comment", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--model")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--calibrate", action="store_true", help="复盘最近 N 个已合并 PR")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv[1:])

    if args.selftest:
        return selftest()
    if args.calibrate:
        if not args.repo:
            ap.error("--calibrate 需要 --repo")
        try:
            out = calibrate(args.repo, args.rules, args.limit, args.model)
        except Exception as exc:  # noqa: BLE001
            print(f"calibrate failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        print(out["markdown"])
        print(json.dumps({k: out[k] for k in ("counts", "auto", "total", "merged", "unmerged",
                                              "false_pos", "auto_reverted")},
                         ensure_ascii=False, indent=2))
        return 0
    if not args.repo or not args.pr:
        ap.error("--repo 和 --pr 必填")

    try:
        out = run(args.repo, args.pr, args.rules, args.mode, args.comment, args.model)
    except Exception as exc:  # noqa: BLE001
        print(f"triage failed (fail-closed): {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(out["result"], ensure_ascii=False, indent=2))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(out["markdown"])
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(out["markdown"] + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
