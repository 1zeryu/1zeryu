---
name: hobot-model-download
description: Hobot 模型下载：通过「火山开发机 → 火山 TOS → AIDI 集群挂载 Bucket」高速下载并同步模型权重、Tokenizer 与 checkpoint 到 Hobot 平台。当用户需要在无法直连外网或 TOS 的 Hobot 开发机准备 Wan 1.3B / 5B 等模型权重，或通过 AIDI 挂载 d-robotics-bucket 下载 TOS 上的模型文件时使用。
---

# Hobot 模型下载（经 TOS + AIDI 同步到 Hobot 平台）

## 什么时候用

- 地平线开发机（如 `aidc-gpu-dev5090-090`）无法直连 HuggingFace / ModelScope / 火山 TOS（代理返回 `403` 或超时），本地中转（Mac `scp` 约 `1.8 MiB/s`）太慢。
- 需要把火山开发机上的公共底座权重（1.3B + 5B 合计 `37.452 GiB`）或训练产出的 `.pt` checkpoint 快速同步到地平线共享存储 `/horizon-bucket/d-robotics-bucket/`。

实测参考速度（18 个文件，共 `37.452 GiB`）：
- **火山开发机 → 火山 TOS**（`tos-cn-beijing.ivolces.com`，16 并发分片）：**`447.4 MiB/s`**，总耗时 **`85.7s`**。
- **火山 TOS → AIDI 挂载 `d-robotics-bucket`**（H20 节点，16 并发分片）：**`276.34 MiB/s`**，总耗时 **`138.78s`**。

---

## 开发机配置文件（`hosts.toml`）

所有火山开发机与地平线开发机的非密钥连接信息统一维护在 skill 目录下的 `hosts.toml`（已在 `.gitignore` 中忽略，**禁止写入任何 AK/SK、Token 或密码**；首次克隆仓库时可复制 [hosts.example.toml](hosts.example.toml) 为 `hosts.toml`）。当开发机 IP、SSH 端口、容器名、挂载路径或默认队列变更时，**直接修改 `hosts.toml` 即可**；Agent 执行本 skill 前先读取 `hosts.toml`，不再重复询问机器地址：

- `[volcano]`：`host`、`port`、`user`、`models_root`、`user_models_root`、`python`
- `[hobot]`：`host`、`user`、`aidi_container`、`set_tos_script`、`models_dest`、`mount_bucket`、`project_id`、`queue`、`image`
- `[tos]`：`bucket`、`prefix`、`endpoint`、`region`

`scripts/tos_upload_models.py` 与 `scripts/submit_aidi_model_sync.py` 在 Python 3.11+ 下会自动读取 `hosts.toml` 作为默认参数，命令行传参可随时覆盖。

---

## 核心链路与文件清单

```text
火山开发机 (/LargeModelDev/public/models)
   │  [scripts/tos_upload_models.py]  (~447 MiB/s, 内网 TOS)
   ▼
火山 TOS (tos://uranus-data/model_weights/)
   │  [scripts/submit_aidi_model_sync.py → AIDI H20 节点 + Mount d-robotics-bucket] (~276 MiB/s)
   ▼
地平线 Bucket (/horizon-bucket/d-robotics-bucket/users/<user>/models/)
   │  软链 / 复制 / .env 指向 DIFFSYNTH_MODEL_BASE_PATH
   ▼
地平线 5090 开发机容器 (uranus-hobot:cu128-py311)
```

### 1.3B + 5B 完整模块清单（18 个文件，不遗漏模块）

| 模块 | 相对路径（`DIFFSYNTH_MODEL_BASE_PATH` 下） | 说明 |
|---|---|---|
| 共享 T5 & 1.3B VAE | `DiffSynth-Studio/Wan-Series-Converted-Safetensors/models_t5_umt5-xxl-enc-bf16.safetensors`<br>`DiffSynth-Studio/Wan-Series-Converted-Safetensors/Wan2.1_VAE.safetensors` | `uranus_pipeline.py` 的 `REDIRECT_COMMON_FILES` 默认将 `1.3b.yaml` / `5b.yaml` 的 T5 与 1.3B VAE 重定向到此路径 |
| 共享 Tokenizer | `Wan-AI/Wan2.1-T2V-1.3B/google/umt5-xxl/{special_tokens_map.json,spiece.model,tokenizer.json,tokenizer_config.json}` | `UranusTrainingModule` 与 `UranusPipeline.from_pretrained` 默认加载路径 |
| 1.3B DiT + VACE | `Wan-AI/Wan2.1-VACE-1.3B/diffusion_pytorch_model.safetensors` | 对应 `configs/base/model/1.3b.yaml` |
| 5B DiT + VAE + 配置 | `Wan-AI/Wan2.2-TI2V-5B/Wan2.2_VAE.safetensors`<br>`Wan-AI/Wan2.2-TI2V-5B/diffusion_pytorch_model-00001..00003-of-00003.safetensors`<br>`Wan-AI/Wan2.2-TI2V-5B/{config.json,configuration.json,diffusion_pytorch_model.safetensors.index.json}`<br>`Wan-AI/Wan2.2-TI2V-5B/google/umt5-xxl/*` | 对应 `configs/base/model/5b.yaml` |

---

## 操作步骤

### 第一步：在火山开发机上传模型到 TOS

在有 `/LargeModelDev/public/models` 和 `tos` SDK（如 `/LargeModelDev/users/<user>/codes/projects/Uranus/.venv/bin/python`）的火山开发机执行；通过 `read -rsp` 临时导入 `VOLC_ACCESSKEY` / `VOLC_SECRETKEY`（不落盘、不进镜像）：

```bash
read -rsp 'VOLC_ACCESSKEY: ' VOLC_ACCESSKEY; echo
read -rsp 'VOLC_SECRETKEY: ' VOLC_SECRETKEY; echo
export VOLC_ACCESSKEY VOLC_SECRETKEY

/LargeModelDev/users/<user>/codes/projects/Uranus/.venv/bin/python \
  scripts/tos_upload_models.py \
  --src /LargeModelDev/public/models \
  --bucket uranus-data \
  --prefix model_weights
```

脚本内置：
- `head_object` 对比字节大小，已存在且大小一致会自动跳过；
- 大文件 `32 MiB × 16 并发` 上传并每 5 秒打印进度百分比、速率与 `ETA`；
- 结束时全部走 `head_object` 复核字节大小。

### 第二步：向 AIDI 提交挂载 `d-robotics-bucket` 的同步任务

在已配置 AIDI Token 的提交容器（`aidisdk==0.20.23`，例如 `zyk-uranus` 或 `uranus-hobot:cu128-py311`）中执行：

```bash
# 容器内默认 HOME=/root 时若 token 保存在个人目录下，需显式指定 HOME
export HOME=/home/users/<user>
set -a && source /path/to/set_tos.sh && set +a

/opt/hobot/venv/bin/python scripts/submit_aidi_model_sync.py \
  --bucket uranus-data \
  --prefix model_weights \
  --dest /horizon-bucket/d-robotics-bucket/users/<user>/models \
  --mount-bucket d-robotics-bucket \
  --project-id GA2020005 \
  --queue project-h20-hpc1-digua-vcloud
```

查看运行状态与日志（不重提）：

```bash
/opt/hobot/venv/bin/python scripts/submit_aidi_model_sync.py \
  --status ~/my_tmp/uranus/<run_name>/submission.json --logs
```

### 第三步：在地平线 5090 开发机使用与校验

1. 核对目标目录下 18 个文件大小完整、无 `.tmp` 残留（`37.452 GiB`）。
2. 将 Uranus 项目 `.env` 中的 `DIFFSYNTH_MODEL_BASE_PATH` 指向该目录（或软链到 `/home/users/<user>/models`），保持 `DIFFSYNTH_SKIP_DOWNLOAD=True`。
3. 5090 开发机容器使用兼容驱动 `570.169` 的镜像 `uranus-hobot:cu128-py311`（共享版 Python 3.11.13 + `torch 2.9.1+cu128` + `torchcodec 0.9.0+cu128` + 去 `pillow-simd`）。

---

### 任意新模型目录通用同步（`--all`）

除默认 Wan 1.3B + 5B 清单外，上述脚本均支持 `--all` 自动递归发现并同步任意模型目录（如 `Amazon-FAR/Ora-BF16`）：

```bash
# 1. 火山开发机：递归上传某模型目录下全部文件（自动跳过 .cache/.git）
$VOLC_PYTHON scripts/tos_upload_models.py \
  --src /LargeModelDev/users/<user>/models/Amazon-FAR/Ora-BF16 \
  --bucket uranus-data \
  --prefix model_weights/Amazon-FAR/Ora-BF16 \
  --all

# 2. 地平线 AIDI 提交容器：从 TOS prefix 列举并同步全部文件到挂载 Bucket
/opt/hobot/venv/bin/python scripts/submit_aidi_model_sync.py \
  --bucket uranus-data \
  --prefix model_weights/Amazon-FAR/Ora-BF16 \
  --dest /horizon-bucket/d-robotics-bucket/users/<user>/models/Amazon-FAR/Ora-BF16 \
  --all
```

---

## 安全红线与常见踩坑

1. **凭据不进代码包与回执**：`set_tos.sh` 建议 `chmod 600` 且**不要写进 `payload/`、容器镜像或 Git**。`submit_aidi_model_sync.py` 仅在提交瞬间将 AK/SK 注入 `dag.new_job(..., env=...)`，并立即剔除 `ClusterOSEnviron.token_symbol`，不写入 `submission.json`。
2. **AIDI SDK 版本与入口**：必须使用 `aidisdk==0.20.23` 且显式传 `endpoint="http://aidi.hobot.cc"`；`0.18.0` 或默认 `model.aidi.hobot.cc` 会报 `405 Method Not Allowed`。
3. **优先选择空闲队列与高优先级提交（`--auto-queue` / `--priority 5`）**：
   - `aidisdk` 中 `priority=3` 为 `medium`、`priority >= 4`（默认 `5`）为 `high`。提交同步任务前应使用 `--priority 5`，并用 `--auto-queue` 自动探测当前排队数（`list_jobv2_api(phase="Queuing").total`）最少的可用队列。
   - **网络连通性红线**：并非所有空闲集群都能访问火山 TOS。实测只有同在火山云内网的 **`vcloud` 集群**（如 `project-h20-hpc1-digua-vcloud`、`project-h20-hpc1-digua-public-vcloud`）可高速直连 `tos-cn-beijing.ivolces.com`；`bcloud`（如 `share-4090-bcloud`）和 `acloud-langfang`（如 `share-5000pro-acloud-langfang`）虽然经常 `queuing=0` 秒调度，但无法访问或会在 `tos-cn-beijing.volces.com` 上 `ReadTimeout`。因此 `--auto-queue` 默认仅在 `--allow-clusters vcloud` 中择优（且在 `project-h20-hpc1-digua-public-vcloud` 等允许单卡的队列中按需申请 `--gpu 1 --cpu 12` 减少排队）；`project-h20-hpc1-digua-vcloud` 整节点约束仍为 `gpu=8, cpu=64, cpu_mem_ratio=4`。
   - 此外，`share-*` 共享队列的 `q.project_id` 为空字符串，校验权限时须允许 `q.project_id in ("", project_id)`。
4. **内网源 `NO_PROXY`**：worker 安装 `tos==2.9.3` 时需把 `pypi.hobot.cc` 与 `horizon-devops-artifactory.cn-beijing-vpc.oss.aliyuncs.com` 加入 `NO_PROXY`。如后续需要安装 `tosfsspec==2026.4.22`，需同时固定 `tosnativeclient==1.1.17`，避免解析 `1.1.20` 超时。
5. **5090 推理环境 3 个前置条件**：基础镜像自带 Python 3.11.13 为静态编译，必须用 `--enable-shared` 重编才能加载 `torchcodec`；宿主机驱动 12.8 需配 `+cu128` PyTorch；`pillow` 与 `pillow-simd` 不能共存。
