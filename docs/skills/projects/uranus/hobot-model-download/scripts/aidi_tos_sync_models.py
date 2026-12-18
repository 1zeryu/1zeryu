"""Download Wan 1.3B + 5B base models from Volcano TOS to mounted AIDI bucket storage."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

MODEL_FILES = [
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


def emit(stage: str, **fields) -> None:
    print(json.dumps({"stage": stage, **fields}, ensure_ascii=False), flush=True)


def sync_models(
    client,
    bucket: str,
    prefix: str,
    dest_root: Path,
    rel_paths: list[str],
    task_num: int = 16,
    part_size_mib: int = 32,
) -> None:
    clean_prefix = prefix.strip("/")
    sizes: list[tuple[str, str, int]] = []
    for rel in rel_paths:
        key = f"{clean_prefix}/{rel}" if clean_prefix else rel
        head = client.head_object(bucket, key)
        sizes.append((rel, key, int(head.content_length)))

    total_bytes = sum(sz for _, _, sz in sizes)
    emit("start", file_count=len(sizes), total_gib=round(total_bytes / GIB, 3), dest=str(dest_root), task_num=task_num)

    downloaded_bytes = 0
    t_all = time.perf_counter()

    for idx, (rel, key, sz) in enumerate(sizes, 1):
        dst = dest_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_file() and dst.stat().st_size == sz:
            emit("file", idx=idx, total=len(sizes), path=rel, skipped=True, bytes=sz)
            continue

        tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
        if tmp.exists():
            tmp.unlink()
        t_file = time.perf_counter()
        try:
            if sz < part_size_mib * MIB:
                client.get_object_to_file(bucket, key, str(tmp))
            else:
                client.download_file(bucket, key, str(tmp), task_num=task_num, part_size=part_size_mib * MIB)
            actual = tmp.stat().st_size
            if actual != sz:
                raise OSError(f"Size mismatch for {rel}: expected {sz}, got {actual}")
            os.replace(tmp, dst)
        finally:
            if tmp.exists():
                tmp.unlink()

        dt = time.perf_counter() - t_file
        downloaded_bytes += sz
        mib_s = (sz / MIB) / dt if dt > 0 else 0.0
        emit(
            "file",
            idx=idx,
            total=len(sizes),
            path=rel,
            skipped=False,
            bytes=sz,
            elapsed_s=round(dt, 3),
            mib_per_sec=round(mib_s, 2),
        )

    total_elapsed = time.perf_counter() - t_all
    avg_mib_s = (downloaded_bytes / MIB) / total_elapsed if total_elapsed > 0 else 0.0
    emit(
        "summary",
        ok=True,
        file_count=len(sizes),
        total_gib=round(total_bytes / GIB, 3),
        downloaded_gib=round(downloaded_bytes / GIB, 3),
        elapsed_s=round(total_elapsed, 2),
        avg_mib_per_sec=round(avg_mib_s, 2),
    )
    print("TOS_MODEL_SYNC_OK", flush=True)


def list_prefix_files(client, bucket: str, prefix: str) -> list[str]:
    """List all non-empty object paths relative to prefix via TOS list_objects_type2."""
    clean_prefix = prefix.strip("/")
    list_prefix = f"{clean_prefix}/" if clean_prefix else ""
    rel_paths: list[str] = []
    token = ""
    while True:
        out = client.list_objects_type2(
            bucket,
            prefix=list_prefix,
            continuation_token=token,
            list_only_once=True,
        )
        for obj in out.contents or []:
            key = obj.key
            if key.endswith("/"):
                continue
            rel = key[len(list_prefix):] if list_prefix and key.startswith(list_prefix) else key
            if not rel or "/.cache/" in f"/{rel}" or "/.git/" in f"/{rel}":
                continue
            rel_paths.append(rel)
        if not out.is_truncated or not out.next_continuation_token:
            break
        token = out.next_continuation_token
    if not rel_paths:
        raise FileNotFoundError(f"No objects found under tos://{bucket}/{list_prefix}")
    return sorted(rel_paths)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", default="uranus-data")
    parser.add_argument("--prefix", default="model_weights")
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--task-num", type=int, default=16)
    parser.add_argument("--part-size-mib", type=int, default=32)
    parser.add_argument("--all", action="store_true", help="Sync all objects under --prefix via list_objects_type2")
    parser.add_argument("--file", dest="files", action="append", help="Optional relative key list; defaults to Wan 1.3B + 5B")
    args = parser.parse_args(argv)

    if args.all and args.files:
        emit("args", ok=False, reason="--all and --file cannot be combined")
        return 2

    ak = os.environ.get("VOLC_ACCESSKEY", "")
    sk = os.environ.get("VOLC_SECRETKEY", "")
    if not ak or not sk:
        emit("credentials", ok=False, reason="missing VOLC_ACCESSKEY or VOLC_SECRETKEY")
        return 2

    import tos

    endpoint = os.environ.get("VOLC_ENDPOINT") or "tos-cn-beijing.ivolces.com"
    region = os.environ.get("VOLC_REGION") or "cn-beijing"
    client = tos.TosClientV2(ak, sk, endpoint, region, enable_crc=False)
    rel_paths = list_prefix_files(client, args.bucket, args.prefix) if args.all else (args.files or MODEL_FILES)
    sync_models(client, args.bucket, args.prefix, args.dest, rel_paths, args.task_num, args.part_size_mib)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
