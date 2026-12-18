"""Upload required Uranus Wan 1.3B + 5B base models to Volcano TOS with progress and verification."""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

DEFAULT_FILES = [
    "DiffSynth-Studio/Wan-Series-Converted-Safetensors/Wan2.1_VAE.safetensors",
    "DiffSynth-Studio/Wan-Series-Converted-Safetensors/models_t5_umt5-xxl-enc-bf16.safetensors",
    "Wan-AI/Wan2.1-VACE-1.3B/diffusion_pytorch_model.safetensors",
    "Wan-AI/Wan2.1-T2V-1.3B/google/umt5-xxl/special_tokens_map.json",
    "Wan-AI/Wan2.1-T2V-1.3B/google/umt5-xxl/spiece.model",
    "Wan-AI/Wan2.1-T2V-1.3B/google/umt5-xxl/tokenizer.json",
    "Wan-AI/Wan2.1-T2V-1.3B/google/umt5-xxl/tokenizer_config.json",
    "Wan-AI/Wan2.2-TI2V-5B/Wan2.2_VAE.safetensors",
    "Wan-AI/Wan2.2-TI2V-5B/config.json",
    "Wan-AI/Wan2.2-TI2V-5B/configuration.json",
    "Wan-AI/Wan2.2-TI2V-5B/diffusion_pytorch_model.safetensors.index.json",
    "Wan-AI/Wan2.2-TI2V-5B/diffusion_pytorch_model-00001-of-00003.safetensors",
    "Wan-AI/Wan2.2-TI2V-5B/diffusion_pytorch_model-00002-of-00003.safetensors",
    "Wan-AI/Wan2.2-TI2V-5B/diffusion_pytorch_model-00003-of-00003.safetensors",
    "Wan-AI/Wan2.2-TI2V-5B/google/umt5-xxl/special_tokens_map.json",
    "Wan-AI/Wan2.2-TI2V-5B/google/umt5-xxl/spiece.model",
    "Wan-AI/Wan2.2-TI2V-5B/google/umt5-xxl/tokenizer.json",
    "Wan-AI/Wan2.2-TI2V-5B/google/umt5-xxl/tokenizer_config.json",
]


def upload_models(
    client,
    src_root: Path,
    bucket: str,
    prefix: str,
    rel_paths: list[str],
    task_num: int = 16,
    part_size_mib: int = 32,
) -> None:
    import tos

    items = []
    for rel in rel_paths:
        src = src_root / rel
        if not src.is_file():
            raise FileNotFoundError(f"Missing source model file: {src}")
        items.append((rel, src, src.stat().st_size))

    total_bytes = sum(sz for _, _, sz in items)
    print(f"Total files={len(items)} total_gib={total_bytes / GIB:.3f}", flush=True)

    done_bytes = 0
    t_all = time.perf_counter()
    clean_prefix = prefix.strip("/")

    for idx, (rel, src, sz) in enumerate(items, 1):
        key = f"{clean_prefix}/{rel}" if clean_prefix else rel
        try:
            head = client.head_object(bucket, key)
            if head.content_length == sz:
                done_bytes += sz
                print(f"[{idx}/{len(items)}] SKIP (already exists, {sz / MIB:.1f} MiB): {rel}", flush=True)
                continue
        except tos.exceptions.TosServerError as exc:
            if exc.status_code != 404:
                raise

        t_file = time.perf_counter()
        last_print = [t_file]

        def listener(consumed, total, _rw_once, _type, _rel=rel, _sz=sz):
            now = time.perf_counter()
            if _sz > 100 * MIB and now - last_print[0] >= 5.0:
                last_print[0] = now
                overall_done = done_bytes + consumed
                overall_elapsed = now - t_all
                speed = overall_done / overall_elapsed if overall_elapsed > 0 else 0.0
                eta = (total_bytes - overall_done) / speed if speed > 0 else 0.0
                pct = 100.0 * overall_done / total_bytes
                print(
                    f"  progress: {pct:5.1f}% ({overall_done / GIB:.2f}/{total_bytes / GIB:.2f} GiB) "
                    f"speed={speed / MIB:.1f} MiB/s ETA={eta:.0f}s | {_rel} {100.0 * consumed / total:.0f}%",
                    flush=True,
                )

        if sz < part_size_mib * MIB:
            client.put_object_from_file(bucket, key, str(src))
        else:
            client.upload_file(
                bucket,
                key,
                str(src),
                task_num=task_num,
                part_size=part_size_mib * MIB,
                data_transfer_listener=listener,
            )

        done_bytes += sz
        dt = time.perf_counter() - t_file
        overall_elapsed = time.perf_counter() - t_all
        speed = done_bytes / overall_elapsed if overall_elapsed > 0 else 0.0
        eta = (total_bytes - done_bytes) / speed if speed > 0 else 0.0
        print(
            f"[{idx}/{len(items)}] DONE {rel} ({sz / MIB:.1f} MiB in {dt:.1f}s) | "
            f"overall={100.0 * done_bytes / total_bytes:.1f}% avg_speed={speed / MIB:.1f} MiB/s ETA={eta:.0f}s",
            flush=True,
        )

    for rel, _, sz in items:
        key = f"{clean_prefix}/{rel}" if clean_prefix else rel
        head = client.head_object(bucket, key)
        if head.content_length != sz:
            raise OSError(f"Uploaded size mismatch on {key}: {head.content_length} != {sz}")

    print(f"VERIFIED_UPLOAD_OK: {len(items)} files ({total_bytes / GIB:.3f} GiB) in {time.perf_counter() - t_all:.1f}s", flush=True)


def discover_files(src_root: Path) -> list[str]:
    """Recursively list relative model files under src_root, skipping cache/git/temp files."""
    if not src_root.is_dir():
        raise FileNotFoundError(f"Source directory not found: {src_root}")
    rel_paths: list[str] = []
    for path in sorted(src_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src_root)
        if any(part in {".cache", ".git", "__pycache__"} for part in rel.parts):
            continue
        if path.name.startswith(".") or path.name.endswith((".lock", ".incomplete", ".tmp")):
            continue
        rel_paths.append(rel.as_posix())
    if not rel_paths:
        raise FileNotFoundError(f"No model files found under {src_root}")
    return rel_paths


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


def main(argv: list[str] | None = None) -> int:
    defaults = _load_hosts_defaults()
    tos_cfg = defaults.get("tos", {})
    volc_cfg = defaults.get("volcano", {})

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src", type=Path, default=Path(volc_cfg.get("models_root", "/LargeModelDev/public/models")))
    parser.add_argument("--bucket", default=tos_cfg.get("bucket", "uranus-data"))
    parser.add_argument("--prefix", default=tos_cfg.get("prefix", "model_weights"))
    parser.add_argument("--task-num", type=int, default=16)
    parser.add_argument("--part-size-mib", type=int, default=32)
    parser.add_argument("--all", action="store_true", help="Upload all regular files under --src (skips .cache/.git)")
    parser.add_argument("--file", dest="files", action="append", help="Relative model file path (repeatable); defaults to Wan 1.3B + 5B list")
    args = parser.parse_args(argv)

    if args.all and args.files:
        parser.error("--all and --file cannot be combined")

    ak = os.environ.get("VOLC_ACCESSKEY", "")
    sk = os.environ.get("VOLC_SECRETKEY", "")
    if not ak or not sk:
        parser.error("Missing VOLC_ACCESSKEY or VOLC_SECRETKEY in environment")

    import tos

    endpoint = os.environ.get("VOLC_ENDPOINT") or tos_cfg.get("endpoint") or "tos-cn-beijing.ivolces.com"
    region = os.environ.get("VOLC_REGION") or tos_cfg.get("region") or "cn-beijing"
    client = tos.TosClientV2(ak, sk, endpoint, region, enable_crc=False)
    rel_paths = discover_files(args.src) if args.all else (args.files or DEFAULT_FILES)
    upload_models(client, args.src, args.bucket, args.prefix, rel_paths, args.task_num, args.part_size_mib)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
