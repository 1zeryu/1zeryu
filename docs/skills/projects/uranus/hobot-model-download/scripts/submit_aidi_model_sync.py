"""Submit or inspect an AIDI DAG v2 job that syncs models from TOS into a mounted bucket."""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import shlex
import shutil
import tempfile
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlsplit

REQUIRED_SDK = "0.20.23"
DEFAULT_ENDPOINT = "http://aidi.hobot.cc"
DEFAULT_PROJECT_ID = "GA2020005"
DEFAULT_QUEUE = "project-h20-hpc1-digua-vcloud"
DEFAULT_IMAGE = "docker.hobot.cc/imagesys/uranus:20260414"


def _load_hosts_defaults() -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:
        return {}
    cfg = Path(__file__).resolve().parent.parent / "hosts.toml"
    if not cfg.is_file():
        return {}
    with cfg.open("rb") as f:
        return tomllib.load(f)


def _no_proxy(hosts: list[str]) -> None:
    prev = (os.environ.get("no_proxy") or os.environ.get("NO_PROXY", "")).split(",")
    val = ",".join(dict.fromkeys(x for x in [*prev, *hosts] if x))
    os.environ.update(NO_PROXY=val, no_proxy=val)


def _client():
    try:
        sdk_ver = version("aidisdk")
    except PackageNotFoundError:
        sdk_ver = "missing"
    if sdk_ver != REQUIRED_SDK:
        raise SystemExit(f"Require aidisdk=={REQUIRED_SDK} for DAG v2; found {sdk_ver}")
    _no_proxy([".hobot.cc", "hobot.cc"])
    logging.disable(logging.CRITICAL)
    from aidisdk import AIDIClient

    return AIDIClient(endpoint=DEFAULT_ENDPOINT)


def query_status(receipt_path: Path, with_logs: bool) -> int:
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    dag_name = receipt["dag_name"]
    dag_mod = _client().dag
    dag = next((item for item in dag_mod.query_dag_list(name=dag_name) if item.dag_name == dag_name), None)
    if dag is None:
        print(json.dumps({"dag_name": dag_name, "visible": False}, indent=2))
        return 1
    api = dag_mod.compute_request
    jobs = api.list_jobv2_api(query_param={"dag_id": dag.id, "current": 1, "page_size": 20}).data.get("list", [])
    out_jobs = []
    for job in jobs:
        st = job.get("job_status") or {}
        entry = {
            "job_id": job.get("job_id"),
            "job_name": job.get("job_name"),
            "phase": st.get("phase"),
            "running_time": st.get("running_time"),
            "finish_time": st.get("finish_time"),
            "reason": st.get("reason"),
        }
        if with_logs and entry["job_id"] and entry["phase"] not in (None, "Queuing", "Pending"):
            entry["log_url"] = (api.get_job_log_api(query_param={"job_id": entry["job_id"]}).data or {}).get("log")
        out_jobs.append(entry)
    print(json.dumps({"dag_name": dag_name, "dag_id": dag.id, "dag_state": dag.state, "jobs": out_jobs}, indent=2))
    return 0


def _pick_idlest_queue(
    d,
    project_id: str,
    candidate_queues: list[str] | None,
    allowed_clusters: tuple[str, ...],
) -> tuple[str, str]:
    """Select the accessible queue with the fewest Queuing jobs in TOS-reachable clusters."""
    all_queues = {
        (q.get("name") if isinstance(q, dict) else q.name): (q if isinstance(q, dict) else vars(q))
        for q in d.compute_request.list_user_queues()
    }
    pool = candidate_queues or [
        name
        for name, info in all_queues.items()
        if info.get("cluster") in allowed_clusters
        and info.get("category") == "GPU"
        and info.get("project_id") in ("", project_id)
    ]
    ranked: list[tuple[int, int, str, str]] = []
    for qn in pool:
        try:
            q = d.get_queue(qn)
        except Exception:
            continue
        if q.cluster not in allowed_clusters:
            continue
        if q.project_id and q.project_id != project_id:
            continue
        try:
            res = d.compute_request.list_jobv2_api(
                query_param={"queue": qn, "phase": "Queuing", "current": 1, "page_size": 100}
            ).data
            queuing = int(res.get("total") or len(res.get("list", [])))
        except Exception:
            queuing = 999999
        total_cards = sum(int(getattr(r, "quantity", 0) or 0) for r in (q.resources or []))
        if total_cards <= 0:
            continue
        ranked.append((queuing, -total_cards, qn, q.project_id or project_id))
    if not ranked:
        raise RuntimeError(f"No available queue found in clusters={allowed_clusters} for project={project_id}")
    ranked.sort()
    best_q, best_proj = ranked[0][2], ranked[0][3]
    print(json.dumps({"auto_queue_candidates": [{"queue": x[2], "queuing": x[0], "cards": -x[1]} for x in ranked], "selected": best_q}), flush=True)
    return best_q, best_proj


def submit(args: argparse.Namespace) -> int:
    ak = os.environ.get("VOLC_ACCESSKEY", "")
    sk = os.environ.get("VOLC_SECRETKEY", "")
    if not ak or not sk:
        raise SystemExit("VOLC_ACCESSKEY and VOLC_SECRETKEY must be exported before submitting")

    from aidisdk.compute.job_abstract import JobMountType, MountItem, MountMode, RunningResourceConfig, StartUpConfig
    from aidisdk.compute.package_abstract import CodePackageConfig, LocalPackageItem
    from aidisdk.infra.environ import ClusterOSEnviron

    scripts_dir = Path(__file__).resolve().parent
    base = args.runs_dir.expanduser().resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = args.name or f"uranus_model_sync_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(2)}"
    run = base / name
    payload = run / "payload"
    run.mkdir(mode=0o700)
    payload.mkdir(mode=0o700)

    for fname in ("aidi_tos_sync_models.py", "aidi_tos_sync_models_worker.sh"):
        shutil.copy2(scripts_dir / fname, payload / fname)

    receipt = run / "submission.json"
    data = {
        "dag_name": name,
        "project_id": args.project_id,
        "queue": args.queue,
        "mount_bucket": args.mount_bucket,
        "dest": args.dest,
        "stage": "preflight",
    }

    def save(stage: str, **extra) -> None:
        data.update(stage=stage, **extra)
        tmp = run / "submission.next"
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(receipt)

    save("preflight")
    d = _client().dag
    if args.auto_queue:
        clusters = tuple(c.strip() for c in args.allow_clusters.split(",") if c.strip())
        args.queue, args.project_id = _pick_idlest_queue(d, args.project_id, args.candidate_queues, clusters)
        data.update(queue=args.queue, project_id=args.project_id)
    q = d.get_queue(args.queue)
    if not q or (q.project_id and q.project_id != args.project_id):
        raise RuntimeError(f"Queue {args.queue} unavailable or mismatched with project {args.project_id}")
    if any(r.dag_name == name for r in d.query_dag_list(name=name)):
        raise RuntimeError(f"DAG already exists: {name}")

    hosts = []
    for item in d.cluster_config(args.queue).upload_package_configs:
        if item.endpoint_url:
            h = urlsplit(item.endpoint_url if "://" in item.endpoint_url else "//" + item.endpoint_url).hostname
            if h:
                hosts.append(h)
    _no_proxy(hosts)

    extra_flags = []
    if args.all:
        extra_flags.append("--all")
    for rel in args.files or []:
        extra_flags.append(f"--file {shlex.quote(rel)}")
    extra_str = (" " + " ".join(extra_flags)) if extra_flags else ""

    worker_cmd = (
        f"bash aidi_tos_sync_models_worker.sh "
        f"--bucket {shlex.quote(args.bucket)} "
        f"--prefix {shlex.quote(args.prefix)} "
        f"--dest {shlex.quote(args.dest)}"
        f"{extra_str}"
    )

    with tempfile.TemporaryDirectory(prefix="aidi-sync-", dir="/tmp") as tmp:
        os.environ["TMPDIR"] = tmp
        tempfile.tempdir = tmp
        dag = d.new_dag(
            name=name,
            project_id=args.project_id,
            queue_name=args.queue,
            priority=args.priority,
            desc="Sync models from TOS to mounted AIDI bucket",
            code_package=CodePackageConfig(raw_package=LocalPackageItem(lpath=str(payload), follow_softlink=False)),
        )
        dag.env.pop(ClusterOSEnviron.token_symbol, None)
        dag.new_job(
            name=name,
            job_type="train",
            queue_name=args.queue,
            startup=StartUpConfig(command=worker_cmd, startup_dir="/running_package/code_package"),
            running_resource=RunningResourceConfig(
                docker_image=args.image,
                instance=1,
                cpu=args.cpu,
                gpu=args.gpu,
                cpu_mem_ratio=4,
                walltime=args.walltime,
            ),
            mount=[MountItem(JobMountType.BUCKET, args.mount_bucket, MountMode.READ_AND_WRITE)],
            env={"VOLC_ACCESSKEY": ak, "VOLC_SECRETKEY": sk},
            max_retries=0,
        )
        save("submitting")
        d.submit_dag(dag, timeout=60, allow_duplicate_dag_name=False)
        save("submitted")
    print(json.dumps({"dag_name": name, "receipt": str(receipt)}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    defaults = _load_hosts_defaults()
    tos_cfg = defaults.get("tos", {})
    hobot_cfg = defaults.get("hobot", {})

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", type=Path, help="Query existing submission.json instead of submitting")
    parser.add_argument("--logs", action="store_true", help="Include log_url with --status")
    parser.add_argument("--name")
    parser.add_argument("--bucket", default=tos_cfg.get("bucket", "uranus-data"))
    parser.add_argument("--prefix", default=tos_cfg.get("prefix", "model_weights"))
    parser.add_argument("--dest", default=hobot_cfg.get("models_dest", "/horizon-bucket/d-robotics-bucket/users/yukun.zhou/models"))
    parser.add_argument("--mount-bucket", default=hobot_cfg.get("mount_bucket", "d-robotics-bucket"))
    parser.add_argument("--project-id", default=hobot_cfg.get("project_id", DEFAULT_PROJECT_ID))
    parser.add_argument("--queue", default=hobot_cfg.get("queue", DEFAULT_QUEUE))
    parser.add_argument("--image", default=hobot_cfg.get("image", DEFAULT_IMAGE))
    parser.add_argument("--all", action="store_true", help="Sync all objects under --prefix instead of Wan 1.3B+5B default list")
    parser.add_argument("--file", dest="files", action="append", help="Relative object key under --prefix to sync (repeatable)")
    parser.add_argument("--priority", type=int, default=int(hobot_cfg.get("priority", 5)), help="AIDI DAG priority (>=4 maps to high; default 5)")
    parser.add_argument("--auto-queue", action="store_true", help="Pick the accessible queue with the fewest Queuing jobs in --allow-clusters")
    parser.add_argument("--candidate-queue", dest="candidate_queues", action="append", help="Optional candidate queue name for --auto-queue (repeatable)")
    parser.add_argument("--allow-clusters", default=hobot_cfg.get("allow_clusters", "vcloud"), help="Comma-separated TOS-reachable clusters for --auto-queue (default: vcloud)")
    parser.add_argument("--gpu", type=int, default=8)
    parser.add_argument("--cpu", type=int, default=64)
    parser.add_argument("--walltime", type=int, default=15)
    parser.add_argument("--runs-dir", type=Path, default=Path.home() / "my_tmp/uranus")
    args = parser.parse_args(argv)

    if args.all and args.files:
        parser.error("--all and --file cannot be combined")
    if args.status is not None:
        return query_status(args.status, args.logs)
    return submit(args)


if __name__ == "__main__":
    raise SystemExit(main())
