---
name: uranus-training-visualization
description: 给 Uranus（机器人视频生成）训练循环挂上可视化：按步数把训练目标视频、skeleton 控制视频、参考帧、相机内外参和解码后的 latents 落到磁盘，用来确认数据管线、值域和 loss 是否真的正常。当用户要「训练时做可视化」「看训练输入长什么样」「debug 黑视频 / loss 异常低」时使用。
---

# Uranus 训练可视化

## 什么时候用

- 训练 loss 降得异常低，怀疑模型在学一个"退化的目标"（例如近全黑视频）。
- 数据格式改造后（pkl → lerobot、新增相机、换机器人），要肉眼确认喂进模型的像素是对的。
- 要判断问题出在**数据**（输入就是黑的）还是**模型**（输入正常、生成黑）。
- 需要把某一阶段的训练样本留档，做跨实验对比。

核心判断：**先看 dump 出来的 `input_video`（训练目标）**。它黑了，问题在数据管线；它正常但生成黑，问题在模型或推理参数。

## 核心机制

三个文件，职责单一：

1. `uranus/config/configs.py` —— `VisualizeConfig`，挂在 `GlobalConfigTrain.visualization` 上，由 yaml 配置。
2. `uranus/models/visualization.py` —— 唯一入口 `visualize(pipe, latents, inputs, force=False)`，负责门控、解码、落盘。
3. `uranus/models/uranus.py` 的 `forward()` —— 在 loss 算完后调用一次。

配置项：

```yaml
visualization:
  enabled: true        # 总开关
  interval: 100        # 每 N 个 optimizer step dump 一次
  until_step: -1       # 只 dump step <= 该值；-1 不限制
  save_latents: true   # 把 latents 用 VAE 解码成视频
  save_inputs: true    # dump 像素输入 + 相机参数
  dirname: debug_visual
  fps: 10
  quality: 5
```

### 为什么是模块级 CONFIG 而不是从 cfg 传参

`forward()` 拿不到 `cfg`（它只拿到 batch）。所以 `visualization.py` 里放一个模块级的 `CONFIG = VisualizeConfig()`，在 `train.py` 启动时用 `dataclasses.asdict(cfg.visualization)` 原地写入：

```python
from uranus.models import visualization

for name, value in dataclasses.asdict(cfg.visualization).items():
    setattr(visualization.CONFIG, name, value)
```

注意 draccus 加载出来的 `cfg.visualization` 和模块里的 `CONFIG` 是**两个对象**，不写回就等于配置没生效。

### 依赖的两个 pipe 属性

`visualize()` 靠 `pipe.output_path` 找落盘位置、靠 `pipe.global_step` 做步数门控。这两个必须由 runner 在每个 step 前设置：

```python
self.model.pipe.output_path = self.cfg.logger.output_path
self.model.pipe.global_step = self.model_logger.num_steps + 1
```

**缺了 `output_path` 会静默什么都不发生**（`_step_dir` 返回 None 就 return），这是最容易白跑一次训练的地方。

## 落地清单

| 文件 | 改动 |
|------|------|
| `uranus/config/configs.py` | 新增 `VisualizeConfig`；`GlobalConfigTrain` 加 `visualization` 字段（`default_factory`） |
| `uranus/models/visualization.py` | 新增：门控 + latent 解码 + 输入 dump |
| `train.py` | 启动时把 `cfg.visualization` 写进模块级 `CONFIG` |
| `uranus/models/uranus.py` | `forward()` units 之前快照 `viz_inputs`，loss 之后调 `visualize()` |
| `configs/exp/.../xxx.yaml` | 加 `visualization:` 段 |

`forward()` 里的两处关键代码：

```python
inputs_shared, inputs_posi, inputs_nega = inputs
# 必须在 pipeline units 跑之前快照
viz_inputs = {**inputs_shared, "prompt": inputs_posi.get("prompt")}
...
visualize(
    self.pipe,
    latents={"target_latents": input_latents} if isinstance(input_latents, torch.Tensor) else None,
    inputs=viz_inputs,
)
```

## 六个坑

### 1. 快照时机：必须在 units 之前

`inputs_shared` 是**被 pipeline units 原地改写的**：

- VAE encode unit 把 `input_video` 换成 `input_latents`；
- skeleton controller 会把 `uranus_skeleton_video` 消费掉/删掉。

如果等 loss 之后再取 `inputs_shared`，像素输入已经没了。所以要在 `for unit in units` 之前拷贝一份 `viz_inputs`。

`prompt` 在 `inputs_posi` 里，不在 `inputs_shared`，要单独合并进去。

### 2. 键名：aligner 的 `video` ≠ pipeline 的 `input_video`

Dataset/aligner 输出字典的键是 `video`，而 `get_pipeline_inputs()` 把它重命名成 `input_video` 塞进 `inputs_shared`。可视化读的是后者。

如果你绕过训练、直接拿 aligner 的样本喂 `visualize()`（冒烟测试常见），要手动改名：

```python
viz_inputs = {**sample, "input_video": sample["video"]}
```

### 3. 值域：[0,1] 与 [0,255] 混用会产出黑视频

Uranus 的 VAE 预处理按 **[0,255]** 设计（内部做 `x * 2/255 - 1`）。但不同数据源出来的值域不同：

| 来源 | 值域 |
|------|------|
| pkl 路径 `load_sequence` | uint8 [0,255] |
| skeleton `render_skeleton_frames` | uint8 [0,255] |
| `MultiLeRobotDataset` | **float [0,1]**（且没有 `return_uint8` 选项） |

lerobot 的 [0,1] 会被压成约 `[-1, -0.99]` → 训练目标和生成结果**双双近黑**，而且 loss 会降到很低（重建黑色太容易），极具迷惑性。

修复要在数据入口做，统一乘回 255：

```python
frame = frame.float()
if frame.max() <= 1.5:   # 阈值判断，兼容已经是 [0,255] 的路径
    frame = frame * 255.0
```

用 `max() <= 1.5` 而不是判断 dtype，才能同时兼容 uint8 路径和 float 路径。

### 4. `pipe()` 返回的是 PIL.Image 列表

推理/解码出来的帧是 `list[PIL.Image]`，不是 tensor 也不是 numpy。直接 `.dtype` / `.astype` 会崩。写一个统一转换函数：

```python
def frames_to_arrays(frames):
    out = []
    for frame in frames:
        if isinstance(frame, Image.Image):
            out.append(np.array(frame))
        elif isinstance(frame, torch.Tensor):
            ...
    return out
```

`save_video` 接受 PIL 列表、也接受 uint8 numpy，但**不接受 float tensor**。

### 5. 多相机的 batch 形态不统一

同一个字段可能是：

- `list[cam]`，每个元素 `[T, C, H, W]`
- `list[cam]`，每个元素 `[B, T, C, H, W]`
- 单个 tensor，6 维 `[B, N_CAM, C, T, H, W]` 或 5 维 `[B, T, C, H, W]`

所以用 `_split_cameras()` 先归一化成 `list[cam]`，再在 `_to_pil_frames()` 里用 `while ndim > 4: frames = frames[0]` 剥掉多余 batch 维。

### 6. tqdm / decode 输出会污染日志

`save_video` 和 `vae.decode` 往 stderr 打进度条，而训练循环把 stderr 重定向进了 WARNING 级 logger，日志会被刷爆。用上下文管理器吞掉：

```python
with torch.no_grad(), contextlib.redirect_stderr(io.StringIO()):
    ...
```

另外 **只在 rank 0 dump**（`dist.get_rank() != 0` 直接返回），否则 8 个 rank 同时解码同一份数据，白白拖慢训练。

## 输出结构

```
{output_path}/{exp_name}/{dirname}/step_{N}/
├── input_video_cam{0,1,2}.mp4        # 训练目标（真实画面）← 优先看这个
├── skeleton_cam{0,1,2}.mp4           # 渲染的 skeleton 控制视频
├── reference_cam{0,1,2}.mp4          # 参考帧（首帧）
├── reference_skeleton_cam{0,1,2}.mp4
├── target_latents_cam{0,1,2}.mp4     # input_latents 解码后的视频
├── camera_intrinsics.npy / camera_extrinsics.npy
├── reference_camera_intrinsics.npy / reference_camera_extrinsics.npy
└── meta.txt                          # prompt / 帧号 / 分辨率 / num_cameras
```

路径由 `train.py` 的 `output_path = join(output_path, exp_name)` 决定，所以实际位置是
`{logger.output_path}/{exp_name}/debug_visual/step_{N}/`。

## 验证方法

不要直接提交训练任务赌它能跑，先在开发机上做一次离线冒烟：

```python
# 用真实 dataset + aligner 造一个样本，伪造最小 pipe
class FakePipe:
    global_step = 100
    output_path = "/tmp/viz_smoke"
    torch_dtype = torch.bfloat16
    def get_execution_device(self): return torch.device("cpu")

viz.CONFIG.save_latents = False   # 冒烟时跳过 VAE，避免依赖显存
viz.visualize(FakePipe(), inputs=viz_inputs)
```

期望产出 17 个文件（5 组视频 × 3 相机 + 4 个 npy + meta.txt）。数量对了，再上真机。

上真机后第一件事：**打开 `input_video_cam0.mp4` 确认不是黑的**。黑的话回到坑 3 查值域。

## 扩展点

- **加新字段**：在 `_dump_inputs()` 里加一行 `_dump_video(inputs.get("xxx"), out_dir, "xxx")`；标量/数组用 `_dump_array()`。
- **加 latent 对比条**：`latents` 参数支持 `{tag: (tensor, row_labels)}`，`row_labels` 会在视频上逐行画文字（用于多个 sigma 采样叠成一条竖排对比）。
- **强制 dump**：调 `visualize(..., force=True)` 跳过步数门控，适合在某个特定事件（如轨迹结束）时抓一次。
