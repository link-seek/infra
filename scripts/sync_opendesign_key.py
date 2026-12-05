#!/usr/bin/env python3
"""Sync OpenDesign Go key: GitHub org secret -> Infisical COROUTER_API_KEY.

链路（配套 .github/workflows/sync-opendesign-key.yml）：
  org secret OPENDESIGN_KEY（GitHub 只写不读，仅 Actions 内部可见）
    └─ workflow 把值经 stdin 喂给本脚本（不落日志/命令行/磁盘，只打印 sha256 前 12 位）
         ├─ Infisical 项目 opencode-xieyucheng / opencode-yingxin
         │    （env=prod, path=/, 键 COROUTER_API_KEY）
         │    → InfisicalSecret 30s 同步 k8s Secret <ns>-env
         │    → deploy/opencode 带 reloader/auto=true 自动滚动重启

默认 dry-run（零变更，只打印计划与指纹比对）；--apply 才变更。
运行环境：控制节点（k3s kubectl + python3），与 rotate_opencode_key.py 同款。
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
KEY = "COROUTER_API_KEY"
ENV_SLUG = "prod"
SECRET_PATH = "/"

# (namespace, k8s Secret)
TARGETS = [
    ("opencode-xieyucheng", "opencode-xieyucheng-env"),
    ("opencode-yingxin", "opencode-yingxin-env"),
]

SYNC_TIMEOUT_S = 180
POLL_S = 5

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


def wait_secret(ns, sec, want_fp, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        cur = secret_key(ns, sec, KEY)
        if cur is not None and fp(cur) == want_fp:
            return True
        time.sleep(POLL_S)
    return False


def main():
    print("== sync-opendesign-key  mode=%s  api=%s ==" % ("APPLY" if APPLY else "DRY-RUN", API))
    new = sys.stdin.read().strip()
    if not new:
        sys.exit("FAIL: stdin 未收到 key（workflow 应传 secrets.OPENDESIGN_KEY）")
    if any(c.isspace() for c in new):
        sys.exit("FAIL: key 含空白字符，疑似传错")
    new_fp = fp(new)
    print("key sha256[:12]=%s" % new_fp)

    plan = []
    for ns, sec in TARGETS:
        cur = secret_key(ns, sec, KEY)
        cur_fp = fp(cur) if cur is not None else None
        action = "SKIP" if cur_fp == new_fp else ("UPDATE" if cur is not None else "CREATE")
        plan.append((ns, sec, cur_fp, action))
        print("[infisical] %-22s cur=%s -> %s" % (ns, cur_fp or "MISSING", action))

    if not APPLY:
        print("DRY-RUN: 未变更（加 --apply 落盘）")
        return

    failed = False
    for ns, sec, cur_fp, action in plan:
        if action == "SKIP":
            continue
        ok, msg = infisical_upsert(ns, new)
        print("[infisical] %-22s %s" % (ns, msg))
        if not ok:
            failed = True
            continue
        if not wait_secret(ns, sec, new_fp, SYNC_TIMEOUT_S):
            print("[k8s]       %-22s FAIL: Secret 未在 %ss 内同步到新指纹" % (ns, SYNC_TIMEOUT_S))
            failed = True
        else:
            print("[k8s]       %-22s OK: Secret fingerprint=%s" % (ns, new_fp))

    if failed:
        sys.exit("FAIL: 有目标未完成，见上")
    print("APPLY OK: %d target(s)" % len(plan))


if __name__ == "__main__":
    main()
