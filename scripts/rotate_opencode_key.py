#!/usr/bin/env python3
"""OpenCode Zen key 轮换：GitHub org secret -> 生产 LITELLM_API_KEY。

链路（配套 .github/workflows/rotate-opencode-key.yml）：
  org secret OPENCODE_API_KEY（GitHub 只写不读，仅 Actions 内部可见）
    └─ workflow 把值经 stdin 喂给本脚本（不落日志/命令行/磁盘，只打印 sha256 前 12 位）
         ├─ Infisical 项目 opencode-xieyucheng / opencode-team / opencode-yingxin
         │    （env=prod, path=/, 键 LITELLM_API_KEY）
         │    → InfisicalSecret 30s 同步 k8s Secret <ns>-env
         │    → deploy/opencode 带 reloader/auto=true 自动滚动重启
         └─ cognee-trial/cognee-trial-env（非 Infisical 管：merge patch 只动一个键，
            保留其他键）→ rollout restart deploy/cognee（该 deploy 无 reloader 注解）
            （cognee-token-broker 用 cognee-broker-env，与本 key 无关，不动）

默认 dry-run（零变更，只打印计划与指纹比对）；--apply 才变更。
运行环境：控制节点（k3s kubectl + python3），与 iac/infisical/provision.py 同款。
环境变量：INFISICAL_API 覆盖 API 地址；KUBECTL 覆盖 kubectl 命令（默认 "k3s kubectl"）。
"""
import base64
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

APPLY = "--apply" in sys.argv
KEY = "LITELLM_API_KEY"
ENV_SLUG = "prod"
SECRET_PATH = "/"

# (namespace, k8s Secret, deploy, Pod 内验证用的 env 名)
INFISICAL_TARGETS = [
    ("opencode-xieyucheng", "opencode-xieyucheng-env", "opencode", "LITELLM_API_KEY"),
    ("opencode-team", "opencode-team-env", "opencode", "LITELLM_API_KEY"),
    ("opencode-yingxin", "opencode-yingxin-env", "opencode", "LITELLM_API_KEY"),
]
# 非 Infisical 管的直改 Secret（merge patch 保留其他键；deploy 无 reloader，需手动重启）
K8S_TARGETS = [
    ("cognee-trial", "cognee-trial-env", ["cognee"], "LLM_API_KEY"),
]

SYNC_TIMEOUT_S = 180    # operator resync 30s，留足余量
PODENV_TIMEOUT_S = 300  # reloader 滚动 + Pod 就绪余量
ROLLOUT_TIMEOUT_S = 240
POLL_S = 10

KUBECTL = os.environ.get("KUBECTL", "k3s kubectl").split()


def kubectl(args, stdin=None):
    return subprocess.run(KUBECTL + args, input=stdin, capture_output=True, text=True)


def _resolve_api():
    if os.environ.get("INFISICAL_API"):
        return os.environ["INFISICAL_API"]
    r = kubectl(["-n", "infisical", "get", "svc", "infisical", "-o", "jsonpath={.spec.clusterIP}"])
    ip = (r.stdout or "").strip()
    return "http://%s:8080" % ip if ip else "http://10.43.153.59:8080"


API = _resolve_api()


def admin_token():
    r = kubectl(["-n", "infisical", "get", "secret", "infisical-admin", "-o", "jsonpath={.data.token}"])
    if r.returncode != 0 or not (r.stdout or "").strip():
        sys.exit("FAIL: 读不到 infisical-admin token: " + (r.stderr or "")[:200])
    return base64.b64decode(r.stdout).decode().strip()


TOK = admin_token()


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Authorization": "Bearer " + TOK,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"message": str(e)[:200]}


def fp(v):
    return hashlib.sha256((v or "").encode()).hexdigest()[:12]


def errmsg(r):
    return str((r or {}).get("message", ""))[:160]


def project_id(slug):
    st, r = api("GET", "/api/v1/workspace")
    for w in (r.get("workspaces") or []):
        if w.get("slug") == slug:
            return w.get("id")
    return None


def secret_key(ns, name, key):
    r = kubectl(["-n", ns, "get", "secret", name, "-o", "jsonpath={.data.%s}" % key])
    if r.returncode != 0 or not (r.stdout or "").strip():
        return None
    return base64.b64decode(r.stdout).decode()


def infisical_upsert(slug, value):
    """更新 Infisical secret（v3 raw：PATCH 不在则 POST；参数不兼容回退 workspaceId）。"""
    body = {"environment": ENV_SLUG, "projectSlug": slug, "secretPath": SECRET_PATH,
            "secretValue": value, "type": "shared"}
    st, r = api("PATCH", "/api/v3/secrets/raw/%s" % KEY, body)
    if st in (200, 201):
        return True, "PATCH http=%s" % st
    if st == 404:
        st, r = api("POST", "/api/v3/secrets/raw/%s" % KEY, body)
        if st in (200, 201):
            return True, "POST(create) http=%s" % st
        return False, "POST(create) http=%s %s" % (st, errmsg(r))
    if st in (400, 422):
        pid = project_id(slug)
        if not pid:
            return False, "PATCH http=%s %s（且找不到项目 id）" % (st, errmsg(r))
        body2 = dict(body)
        body2.pop("projectSlug")
        body2["workspaceId"] = pid
        st2, r2 = api("PATCH", "/api/v3/secrets/raw/%s" % KEY, body2)
        if st2 in (200, 201):
            return True, "PATCH(workspaceId) http=%s" % st2
        if st2 == 404:
            st2, r2 = api("POST", "/api/v3/secrets/raw/%s" % KEY, body2)
            if st2 in (200, 201):
                return True, "POST(create,workspaceId) http=%s" % st2
        return False, "fallback http=%s %s" % (st2, errmsg(r2))
    return False, "PATCH http=%s %s" % (st, errmsg(r))


def k8s_patch_secret_key(ns, name, key, value):
    """merge patch 只动一个键、保留其他键；值经 600 临时文件，不进命令行。"""
    patch = json.dumps({"stringData": {key: value}})
    path = "/tmp/.rotate-patch-%d.json" % os.getpid()
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(patch)
    try:
        return kubectl(["-n", ns, "patch", "secret", name, "--type", "merge",
                        "--patch-file", path])
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def find_env_container(ns, deploy, secret_name, key):
    """找到引用 <secret>/<key> 的容器名。

    多容器 Deployment 必须 -c 指定容器：kubectl exec deploy/X 默认进第一个容器，
    而 key 可能挂在别的容器上（实测坑：cognee 的 LLM_API_KEY 在 cognee-api，
    第一个容器 cognee-mcp 没有 → exec 验证永远 MISMATCH）。
    """
    r = kubectl(["-n", ns, "get", "deploy", deploy, "-o", "json"])
    if r.returncode != 0:
        return None
    try:
        d = json.loads(r.stdout)
        for c in d["spec"]["template"]["spec"]["containers"]:
            for e in (c.get("env") or []):
                ref = (e.get("valueFrom") or {}).get("secretKeyRef") or {}
                if ref.get("name") == secret_name and ref.get("key") == key:
                    return c["name"]
    except Exception:
        return None
    return None


def pod_env_fp(ns, deploy, envname, container=None):
    args = ["-n", ns, "exec", "deploy/" + deploy]
    if container:
        args += ["-c", container]
    r = kubectl(args + ["--", "sh", "-c",
                        'printf %%s "$%s" | sha256sum' % envname])
    if r.returncode != 0:
        return None
    parts = (r.stdout or "").split()
    return parts[0][:12] if parts else None


def wait_secret(ns, sec, key, want_fp, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        cur = secret_key(ns, sec, key)
        if cur is not None and fp(cur) == want_fp:
            return True
        time.sleep(POLL_S)
    return False


def wait_pod_env(ns, deploy, envname, container, want_fp, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if pod_env_fp(ns, deploy, envname, container) == want_fp:
            return True
        time.sleep(POLL_S)
    return False


def main():
    print("== rotate-opencode-key  mode=%s  api=%s ==" % ("APPLY" if APPLY else "DRY-RUN", API))
    new = sys.stdin.read().strip()
    if not new:
        sys.exit("FAIL: stdin 未收到新 key（workflow 应传 secrets.OPENCODE_API_KEY）")
    if any(c.isspace() for c in new):
        sys.exit("FAIL: 新 key 含空白字符，疑似传错")
    new_fp = fp(new)
    print("new key sha256[:12]=%s" % new_fp)

    plan = []  # (kind, ns, secret, deploy_list, envname, cur_fp, action)
    for ns, sec, dep, envname in INFISICAL_TARGETS:
        cur = secret_key(ns, sec, KEY)
        cur_fp = fp(cur) if cur is not None else None
        action = "SKIP" if cur_fp == new_fp else ("UPDATE" if cur is not None else "CREATE")
        plan.append(("infisical", ns, sec, [dep], envname, cur_fp, action))
        print("[infisical] %-22s cur=%s -> %s" % (ns, cur_fp or "MISSING", action))
    for ns, sec, deps, envname in K8S_TARGETS:
        cur = secret_key(ns, sec, KEY)
        cur_fp = fp(cur) if cur is not None else None
        action = "SKIP" if cur_fp == new_fp else ("UPDATE" if cur is not None else "CREATE")
        plan.append(("k8s", ns, sec, deps, envname, cur_fp, action))
        print("[k8s]       %-22s cur=%s -> %s" % (ns, cur_fp or "MISSING", action))

    if not APPLY:
        print("\n== DRY-RUN done（零变更；dispatch apply=true 才执行）==")
        return 0

    failed = []

    # 1) 写 Infisical（3 个 opencode 项目）
    for kind, ns, sec, deps, envname, cur_fp, action in plan:
        if kind != "infisical" or action == "SKIP":
            continue
        ok, msg = infisical_upsert(ns, new)
        print("[infisical] %-22s %s" % (ns, msg if ok else "FAIL " + msg))
        if not ok:
            failed.append("%s infisical: %s" % (ns, msg))

    if failed:
        print("\n== FAIL：Infisical 写入失败，cognee 不再动（缩小半成品面）==")
        for f in failed:
            print(" - " + f)
        return 1

    # 2) 直改 cognee-trial-env（merge patch，保留其他键）
    for kind, ns, sec, deps, envname, cur_fp, action in plan:
        if kind != "k8s" or action == "SKIP":
            continue
        r = k8s_patch_secret_key(ns, sec, KEY, new)
        ok = r.returncode == 0
        print("[k8s]       %-22s patch %s" % (ns, "OK" if ok else "FAIL " + (r.stderr or "")[:160]))
        if not ok:
            failed.append("%s/%s k8s patch 失败" % (ns, sec))

    if failed:
        print("\n== FAIL：写入阶段有失败，停止后续验证 ==")
        for f in failed:
            print(" - " + f)
        return 1

    # 3) 等 Infisical operator 同步到 k8s Secret
    for kind, ns, sec, deps, envname, cur_fp, action in plan:
        if kind != "infisical" or action == "SKIP":
            continue
        ok = wait_secret(ns, sec, KEY, new_fp, SYNC_TIMEOUT_S)
        print("[sync]      %-22s %s" % (ns, "OK" if ok else "TIMEOUT"))
        if not ok:
            failed.append("%s/%s operator 未同步" % (ns, sec))
    if failed:
        print("\n== FAIL：operator 同步超时 ==")
        for f in failed:
            print(" - " + f)
        return 1

    # 4) 生效验证：cognee 手动 rollout restart；opencode 靠 reloader；最后验 Pod env 指纹
    #    （多容器 Deployment：先定位引用该 secret key 的容器，exec 必须 -c 指定）
    for kind, ns, sec, deps, envname, cur_fp, action in plan:
        cont = find_env_container(ns, deps[0], sec, KEY)
        if cont is None:
            print("[verify]    %-22s deploy/%s 无容器引用 %s/%s，跳过 env 验证" % (ns, deps[0], sec, KEY))
            continue
        if action == "SKIP":
            got = pod_env_fp(ns, deps[0], envname, cont)
            print("[verify]    %-22s 值未变，pod env %s" % (ns, "一致" if got == new_fp else "未验/不一致"))
            continue
        if kind == "k8s":
            for d in deps:
                r = kubectl(["-n", ns, "rollout", "restart", "deploy/" + d])
                print("[restart]   %s/%s %s" % (ns, d, "OK" if r.returncode == 0 else "FAIL"))
        ok = wait_pod_env(ns, deps[0], envname, cont, new_fp, PODENV_TIMEOUT_S)
        if not ok:
            # 兜底：reloader 失灵时手动滚动一次再验（自愈）
            print("[fallback]  %s 手动 rollout restart 后重验" % ns)
            kubectl(["-n", ns, "rollout", "restart", "deploy/" + deps[0]])
            kubectl(["-n", ns, "rollout", "status", "deploy/" + deps[0],
                     "--timeout=%ds" % ROLLOUT_TIMEOUT_S])
            ok = wait_pod_env(ns, deps[0], envname, cont, new_fp, 60)
        print("[verify]    %-22s pod env %s (container=%s)" % (ns, "OK(新 key 已生效)" if ok else "MISMATCH", cont))
        if not ok:
            failed.append("%s pod env 未更新到新 key" % ns)

    print("\n== done, mode=APPLY, failures=%d ==" % len(failed))
    for f in failed:
        print(" - " + f)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
