#!/usr/bin/env python3
"""hostPath 删除安全门：若仍有运行中 Pod 以 hostPath 挂待删目录，拒绝继续。

用法：kubectl get pods -A -o json > /tmp/pods.json
      python3 scripts/cleanup_hostpath_gate.py /tmp/pods.json
"""
import json
import sys

PREFIXES = ("/var/lib/opencode", "/data/opencode")


def main(path: str) -> int:
    data = json.load(open(path, encoding="utf-8"))
    bad = []
    for pod in data.get("items", []):
        ns = pod["metadata"]["namespace"]
        if not ns.startswith("opencode-"):
            continue
        for vol in pod["spec"].get("volumes") or []:
            hp = vol.get("hostPath")
            if hp and any(hp.get("path", "").startswith(p) for p in PREFIXES):
                bad.append((ns, pod["metadata"]["name"], hp["path"]))
    if bad:
        print("FAIL: 仍有 Pod 以 hostPath 挂载待删目录，拒绝继续：")
        for item in bad:
            print("  ", item)
        return 1
    print("hostPath gate OK: 无 Pod 挂载待删目录")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
