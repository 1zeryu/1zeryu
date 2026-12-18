#!/usr/bin/env python3
"""Zero-dependency K8s controller for multi-zone Volcengine VCI Indexed Jobs.

Uses only Python stdlib (reads ``~/.kube/config`` and talks HTTPS directly with
the cluster API server), so it works on Docker build hosts that lack ``kubectl``
or ``PyYAML``.
"""
import argparse
import base64
import json
import os
import shlex
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter

DEFAULT_ZONES = ("cn-beijing-a", "cn-beijing-b", "cn-beijing-c", "cn-beijing-d")


def _load_kube(path):
    with open(os.path.expanduser(path)) as f:
        txt = f.read()

    def grab(key):
        for line in txt.splitlines():
            s = line.strip()
            if s.startswith(key + ":"):
                return s.split(":", 1)[1].strip()
        return ""

    ca = base64.b64decode(grab("certificate-authority-data"))
    cc = base64.b64decode(grab("client-certificate-data"))
    ck = base64.b64decode(grab("client-key-data"))
    srv = grab("server")
    if not (ca and cc and ck and srv):
        raise RuntimeError(f"incomplete kubeconfig at {path}")
    return srv, ca, cc, ck


class KubeClient:
    def __init__(self, kubeconfig="~/.kube/config", namespace="uranus"):
        self.srv, ca, cc, ck = _load_kube(kubeconfig)
        self.ns = namespace
        self._tmpdir = tempfile.TemporaryDirectory()
        for name, raw in (("ca", ca), ("cc", cc), ("ck", ck)):
            with open(os.path.join(self._tmpdir.name, name), "wb") as f:
                f.write(raw)
        self._ctx = ssl.create_default_context(cafile=os.path.join(self._tmpdir.name, "ca"))
        self._ctx.load_cert_chain(
            os.path.join(self._tmpdir.name, "cc"),
            os.path.join(self._tmpdir.name, "ck"),
        )

    def req(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        r = urllib.request.Request(self.srv + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(r, context=self._ctx, timeout=20) as resp:
            raw = resp.read()
            if "log" not in path and raw.startswith(b"{"):
                return json.loads(raw)
            return raw.decode("utf-8", "replace")


def _zone_specs(prefix, zones, num_shards):
    n = len(zones)
    base, rem = divmod(num_shards, n)
    offset = 0
    specs = []
    for i, z in enumerate(zones):
        count = base + (1 if i < rem else 0)
        suffix = z.rsplit("-", 1)[-1]
        specs.append((f"{prefix}-z{suffix}", z, offset, count))
        offset += count
    return specs


def build_job(name, namespace, zone, offset, completions, num_shards, parallelism, args):
    container_args = [
        f"--num-shards={num_shards}",
        f"--shard-offset={offset}",
        *shlex.split(args.extra_args),
    ]
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": namespace, "labels": {"app": args.prefix}},
        "spec": {
            "completionMode": "Indexed",
            "completions": completions,
            "parallelism": min(parallelism, completions),
            "backoffLimit": args.backoff_limit,
            "activeDeadlineSeconds": args.timeout_seconds,
            "ttlSecondsAfterFinished": 86400,
            "template": {
                "metadata": {
                    "labels": {"app": args.prefix, "zone": zone},
                    "annotations": {
                        "vke.volcengine.com/burst-to-vci": "enforce",
                        "vci.vke.volcengine.com/fail-strategy": "fail-back",
                    },
                },
                "spec": {
                    "restartPolicy": "Never",
                    "nodeSelector": {"topology.kubernetes.io/zone": zone},
                    "imagePullSecrets": [{"name": args.image_pull_secret}],
                    "containers": [
                        {
                            "name": "worker",
                            "image": args.image,
                            "args": container_args,
                            "envFrom": [{"secretRef": {"name": args.secret}}],
                            "env": [
                                {"name": "TOS_ENDPOINT", "value": args.tos_endpoint},
                            ],
                            "resources": {
                                "requests": {"cpu": str(args.cpu), "memory": args.memory},
                                "limits": {"cpu": str(args.cpu), "memory": args.memory},
                            },
                        }
                    ],
                },
            },
        },
    }


def main():
    ap = argparse.ArgumentParser(description="Multi-zone VCI Indexed Job controller")
    ap.add_argument("action", choices=["launch", "status", "logs", "delete"])
    ap.add_argument("--kubeconfig", default="~/.kube/config")
    ap.add_argument("--namespace", default="uranus")
    ap.add_argument("--prefix", required=True, help="Job name prefix (e.g. uranus-depth-land)")
    ap.add_argument("--zones", default=",".join(DEFAULT_ZONES))
    ap.add_argument("--num-shards", type=int, default=100)
    ap.add_argument("--parallelism-per-zone", type=int, default=24)
    ap.add_argument("--image", default="")
    ap.add_argument("--secret", default="uranus-vci")
    ap.add_argument("--image-pull-secret", default="uranus-cr")
    ap.add_argument("--tos-endpoint", default="tos-cn-beijing.ivolces.com")
    ap.add_argument("--cpu", default="4")
    ap.add_argument("--memory", default="16Gi")
    ap.add_argument("--backoff-limit", type=int, default=10)
    ap.add_argument("--timeout-seconds", type=int, default=14400)
    ap.add_argument("--extra-args", default="")
    ap.add_argument("--tail", type=int, default=20)
    args = ap.parse_args()

    zones = [z.strip() for z in args.zones.split(",") if z.strip()]
    specs = _zone_specs(args.prefix, zones, args.num_shards)
    k8s = KubeClient(args.kubeconfig, args.namespace)

    if args.action == "delete":
        for jname, _, _, _ in specs:
            try:
                k8s.req("DELETE", f"/apis/batch/v1/namespaces/{args.namespace}/jobs/{jname}?propagationPolicy=Background")
                print("Deleted", jname)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
    elif args.action == "launch":
        if not args.image:
            raise SystemExit("--image is required for launch")
        for jname, zone, offset, count in specs:
            if count == 0:
                continue
            try:
                k8s.req("DELETE", f"/apis/batch/v1/namespaces/{args.namespace}/jobs/{jname}?propagationPolicy=Background")
                time.sleep(1)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
            job = build_job(jname, args.namespace, zone, offset, count, args.num_shards, args.parallelism_per_zone, args)
            k8s.req("POST", f"/apis/batch/v1/namespaces/{args.namespace}/jobs", job)
            print(f"Created {jname} ({zone}, shards {offset}..{offset + count - 1})")
    elif args.action == "status":
        total_succ = 0
        for jname, zone, _, count in specs:
            st = k8s.req("GET", f"/apis/batch/v1/namespaces/{args.namespace}/jobs/{jname}").get("status", {})
            pods = k8s.req("GET", f"/api/v1/namespaces/{args.namespace}/pods?labelSelector=job-name={jname}")["items"]
            ph = Counter(p["status"].get("phase") for p in pods)
            succ = st.get("succeeded", 0)
            total_succ += succ
            print(
                f"{jname} ({zone}): succeeded={succ}/{count} active={st.get('active', 0)} "
                f"failed={st.get('failed', 0)} pods={dict(ph)}"
            )
        print(f"TOTAL_SUCCEEDED={total_succ}/{args.num_shards}")
    elif args.action == "logs":
        for jname, zone, _, _ in specs:
            pods = k8s.req("GET", f"/api/v1/namespaces/{args.namespace}/pods?labelSelector=job-name={jname}")["items"]
            if pods:
                pname = pods[0]["metadata"]["name"]
                log = k8s.req("GET", f"/api/v1/namespaces/{args.namespace}/pods/{pname}/log?tailLines={args.tail}")
                print(f"=== {pname} ({zone}) ===")
                print(log.strip())


if __name__ == "__main__":
    sys.exit(main())
