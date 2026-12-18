---
name: vci-batch-jobs
description: 使用火山引擎 VKE + VCI（弹性容器实例）运行大规模纯 CPU 批量分布式任务（数据清洗、分片合并落盘、批量转码、TOS 扫描核验等）。包含 Indexed Job 扇出架构、四可用区打散突破单区配额、TOS 内网 endpoint 覆盖、轻量化镜像打包与无 kubectl 控制脚本，适用于需要几十到上百个并发容器按秒计费跑批的场景。
---

# 火山引擎 VCI 批量分布式任务实战指南

## 什么时候用

- 需要处理数万到数十万级独立单元（视频解码、分片合并、格式转换、TOS 全量核验），单台开发机需要几天，希望用几十到上百个按秒计费的无状态容器在几十分钟内跑完。
- 任务**不需要 GPU**（纯 CPU + 内存 + TOS 内网 I/O），刚好避开 VCI GPU 卡数配额竞争，直接利用各可用区充沛的通用型 `vci.u1` 资源。
- 集群没有持久化共享数据库，希望零状态协调、支持幂等重跑与随时扩容。

---

## 一、核心架构：Indexed Job + 静态压缩清单 + TOS 汇总

不要在集群里部署数据库或消息队列来做任务分发，直接用 Kubernetes 原生 **`Indexed Job`**（`completionMode: Indexed`）：

```text
本地/开发机
  ├─ 1. 把全量任务目标（如 11 万条 out_dir）压成 out_dirs.txt.gz（~440 KiB）打进镜像（或放 TOS）
  └─ 2. 按可用区（a/b/c/d）拆成 N 个 Indexed Job 下发
          │
          ▼  Pod 启动读取 JOB_COMPLETION_INDEX + shard_offset
    [VCI Pod × ~96 并发，4c/16Gi，走内网 tos-cn-beijing.ivolces.com]
          ├─ 已存在目标文件 → 秒级 skip（幂等）
          ├─ 存在待处理分片 → 多线程拉取 + 流式写 .tmp → mv 原子提交
          └─ 结束写回 TOS: _vci_reports/<run>/shard_XXXX.json
          │
          ▼
本地/开发机运行 merge_reports.py 汇聚 100 份 JSON，得到全量结果清单
```

**为什么这样最稳**：
1. **零锁零冲突**：第 `k` 个 Pod 只处理 `items[k::num_shards]`，Pod 之间完全不相交。
2. **天然幂等**：每个输出先写 `.tmp` 再 `mv` 正式名；重跑或部分重试时已完成的自动 `skip`。
3. **无常驻成本**：容器退出即释放按秒计费，不占常驻节点资源。

---

## 二、实战踩过的六个关键坑与解法

### 1. 不指定可用区会导致 Pod 全挤在同一个区撞配额
- **现象**：100 个 Pod 全部被调度到 `vci-node1-cn-beijing-b`，只跑起来 24 个（`4 vCPU × 24 = 96 <= 100 vCPU`），其余 76 个卡在 `Pending` 报错：
  `ExceededQuota.Resource: The specified quota vci/vci.u1/vcpu of cn-beijing-b is exceeded` 并触发 `InnerCreateContainerInstance` 频控。
- **根因**：VCI 虚拟节点都会向调度器上报一个很大的虚假容量，调度打分永远平局，每次都选中同一个虚拟节点。
- **解法**：按可用区（`cn-beijing-a/b/c/d`）拆成 4 个独立 `Indexed Job`：
  - 每个 Job 通过 `nodeSelector: {"topology.kubernetes.io/zone": zone}` 钉死一个可用区；
  - 用 `--shard-offset`（`0, 25, 50, 75`）配合 `--num-shards=100` 均分分片；
  - 单区 `parallelism` 设为略低于单区配额的值（如 `24`），四区合计 **96 Pod 同时满载**且零 `Pending` 重试。

### 2. 集群 Secret 里的 `VOLC_ENDPOINT` 可能是慢速公网域名
- **现象**：复用了 `uranus-vci` Secret，容器内下载大文件频频超时（120–300s 卡死）。
- **根因**：`uranus-vci` 中历史配置 `VOLC_ENDPOINT=https://tos-cn-beijing.volces.com`（公网网关），在 VCI 内网访问既慢又受限。实测同区域内网 `tos-cn-beijing.ivolces.com` 列表延迟 **`0.062s` vs `0.41s`**（快 6.6×），且下载吞吐稳定跑满。
- **解法**：
  - Worker 代码读取顺序：`TOS_ENDPOINT` 优先于 `VOLC_ENDPOINT`；
  - Job YAML 中在 `envFrom: secretRef: uranus-vci` 之后显式添加环境变量 `TOS_ENDPOINT=tos-cn-beijing.ivolces.com` 覆盖。

### 3. 大对象内存按「最坏帧数 × 实际分辨率」算，Pod 内降低并发防 OOM
- **现象**：以为是 480p、设 `8 GiB` 内存 + `workers=4`，结果实测样本为 `720×1280`、长达 3,401 帧，`float16 + uint8` 单集就要占 **`~9.4 GiB`** 内存，直接撑爆或异常。
- **解法**：
  - 宁可把单 Pod 内存配足（如 `4c/16Gi`，对齐 `vci.u1` 1:4 档位），Pod 内改为 **`--workers=1`**（一次只处理 1 个大对象）+ **单对象内部多线程拉分片**（如 `LAND_SHARD_PAR=8`），既吃满网络带宽又绝对不 OOM；
  - 每次处理完显式 `del` 大数组并 `gc.collect()`；
  - 所有容器 `requests == limits`，避免 VCI 向上取整规格多花钱（CPU 通用型不要写 `preferred-instance-types`）。

### 4. 流式写 > 4 GiB 的 ZIP/NPZ 必须开 `ZIP64`
- **现象**：3,118 帧 `720×1280` `float16` 数组大小 `5.74 GB`（超过 4 GiB），Python 默认 `zipfile.ZipFile(...).open(name, "w")` 未开 `force_zip64=True`，触发 `LargeZipFile` 异常并回退到容器本地盘写临时文件，导致速度暴跌甚至撑爆容器临时存储。
- **解法**：流式写 TOS 对象时务必同时打开：
  ```python
  zf = zipfile.ZipFile(stream, "w", zipfile.ZIP_STORED, allowZip64=True)
  with zf.open("depth.npy", "w", force_zip64=True) as entry:
      np.lib.format.write_array(entry, arr)
  ```
- **加分技巧**：下游训练如果只需要读其中一部分帧，只要上游写成 `ZIP_STORED`（无压缩），训练侧就能用 HTTP Range Read（注意 `tosfsspec` 打开时需传 `with_sliding_window=False` 关闭整文件滑窗预读）只拉几十帧字节，彻底省掉把大包拆成数千万张小图片落盘的成本。

### 5. Docker 构建：用最小临时上下文 + 区内 PyPI 源
- **现象**：直接在项目根目录 `docker build`，会把几百 MB 的 `data/samples/`、日志或 `.git` 打进 build context。
- **解法**：先把所需脚本和清单拷贝到 `/tmp/build_ctx`（通常 < 500 KiB），`Dockerfile` 基于 `python:3.11-slim`，`pip install --index-url https://mirrors.ivolces.com/pypi/simple`，不装 `torch`、`pylance` 等重包——镜像压缩到 ~250 MB，推送和 VCI 冷启动只需几秒。

### 6. 先跑 1-Pod `--dry-run` 探针，再全量扇出
- 上百个 Pod 并发前，先起一个单分片探针（`backoffLimit: 0`，`--dry-run` 或 `--shard-index=99`），10 秒内验证三件事：
  1. `imagePullSecrets`（`uranus-cr`）能正常拉镜像；
  2. `uranus-vci` Secret 里的 AK/SK 没有过期/轮换（避免 100 个 Pod 同时报 `403 InvalidAccessKeyId`）；
  3. 摸底真实待处理比例与单集耗时，估算合理分片数与超时（`activeDeadlineSeconds`）。

---

## 三、集群基础标识速查（Uranus VKE）

| 项 | 值 / 约定 |
|---|---|
| 命名空间 | `uranus` |
| 镜像仓库 CR | `d-robotics-image-dev-cn-beijing.cr.volces.com/uranus/<name>:<tag>` |
| 拉取密钥 | `imagePullSecrets: [{name: uranus-cr}]` |
| TOS 凭据 Secret | `uranus-vci`（含 `VOLC_ACCESSKEY` / `VOLC_SECRETKEY`；**必须用 `TOS_ENDPOINT=tos-cn-beijing.ivolces.com` 覆盖**） |
| VCI 必填注解 | `vke.volcengine.com/burst-to-vci: "enforce"`<br>`vci.vke.volcengine.com/fail-strategy: "fail-back"` |
| 可用区虚拟节点 | `cn-beijing-a`, `cn-beijing-b`, `cn-beijing-c`, `cn-beijing-d`（标签 `topology.kubernetes.io/zone`） |
| 安全红线 | **绝不**在镜像、YAML、脚本或 Git 仓库里硬编码 AK/SK 或 `kubeconfig` |

---

## 四、无 `kubectl` 环境的轻量操作模板

部分云上构建机只装了 `docker` 没有 `kubectl`。只要有内网可通 API Server 的 `kubeconfig`（`chmod 600 ~/.kube/config`），可直接用本 skill 配套的纯 Python 标准库脚本 [`scripts/vci_kube.py`](scripts/vci_kube.py) 维护多可用区 Job（零第三方依赖，不装 PyYAML/kubernetes）：

```bash
# 1. 下发四可用区 96 并发 Indexed Jobs
python3 scripts/vci_kube.py launch \
    --image d-robotics-image-dev-cn-beijing.cr.volces.com/uranus/<name>:<tag> \
    --prefix my-batch-job \
    --num-shards 100 \
    --parallelism-per-zone 24 \
    --cpu 4 --memory 16Gi \
    --extra-args "--manifest=/app/data/items.txt.gz --workers=1"

# 2. 查看四区进度（succeeded / active / failed 与 Pod 状态分布）
python3 scripts/vci_kube.py status --prefix my-batch-job

# 3. 抽查日志或事件 / 清理任务
python3 scripts/vci_kube.py logs --prefix my-batch-job --tail 30
python3 scripts/vci_kube.py delete --prefix my-batch-job
```

完整业务落地参考案例：Uranus 项目中的 [`scripts/data_processing/vci_land/`](../../../../projects/Uranus-aux-depth-loss/scripts/data_processing/vci_land/README.md)（11 万条 DROID 深度分片合并落盘）。
