# NXP i.MX 95 独立控制 SO-101 机械臂：软件推进指南

> 架构目标：**NVIDIA GPU 服务器训练与导出 + NXP i.MX 95 离线独立控制（相机直插、本地 NPU/CPU 推理、串口直驱 SO-101）**。

---

## Step 0：i.MX 95 板端环境体检（10 分钟）

将 `imx95_env_check.sh` 拷到 i.MX 95 上执行：

```bash
sh imx95_env_check.sh
```

重点确认 4 件事：
1. `/usr/lib/libneutron_delegate.so` 存在；
2. `benchmark_model` 可执行；
3. Python3 里有 `numpy`、`cv2`、`tflite_runtime`（若缺 `onnxruntime` 或 `pyserial` 可用 pip 补装）；
4. 内核已启用 `CONFIG_USB_ACM`（飞特微雪驱动板插上后会识别为 `/dev/ttyACM0`）。

---

## Step 1：GPU 服务器安装 LeRobot 并产出第一个 ACT 基准模型（半天）

在你的 NVIDIA GPU 服务器（Linux）上执行：

```bash
# 1. 创建独立环境
conda create -y -n lerobot python=3.10
conda activate lerobot

# 2. 安装 LeRobot（含仿真环境 pusht）
git clone https://github.com/huggingface/lerobot.git
cd lerobot
pip install -e ".[pusht]"
pip install onnx onnxruntime

# 3. 方式 A：直接从 Hugging Face 拉一个现成的 SO-101 / PushT ACT 模型，省去训练等待
# 方式 B：快速跑一次本地短训练（确认完整训练管线通畅）
lerobot-train \
  --policy.type=act \
  --env.type=pusht \
  --dataset.repo_id=lerobot/pusht \
  --steps=2000 \
  --output_dir=outputs/train/act_pusht_test
```

---

## Step 2：拆图导出 ONNX → TFLite INT8 → i.MX 95 Neutron 编译测速（1–2 天）

1. **在 GPU 服务器运行拆图脚本**：
   ```bash
   python export_act_split.py \
     --policy-path outputs/train/act_pusht_test/checkpoints/last/pretrained_model \
     --out-dir ./imx95_bundle \
     --img-h 224 --img-w 224
   ```
2. **将视觉编码器 `act_vision_encoder.onnx` 转为 INT8 TFLite**（推荐使用 `onnx2tf` 或 NXP eIQ Toolkit，并用真实相机图做 100 张代表性校准）：
   ```bash
   pip install onnx2tf
   onnx2tf -i imx95_bundle/act_vision_encoder.onnx -o imx95_bundle/tflite_out -oiqt
   ```
3. **用 NXP eIQ `neutron-converter` 编译为 i.MX 95 NPU 可执行 `.tflite`**：
   ```bash
   neutron-converter --target imx95 \
     --input imx95_bundle/tflite_out/act_vision_encoder_full_integer_quant.tflite \
     --output imx95_bundle/act_vision_neutron.tflite
   ```
   > 重点查看编译日志里 **Neutron 子图覆盖率**（ResNet-18 理论上应接近 100% 卸载到 NPU）。
4. **拷到 i.MX 95 上跑官方 `benchmark_model` 测硬延迟**：
   ```bash
   benchmark_model \
     --graph=act_vision_neutron.tflite \
     --external_delegate_path=/usr/lib/libneutron_delegate.so \
     --warmup_runs=5 --num_runs=50
   ```

---

## Step 3：无舵机先在 i.MX 95 上跑通独立双线程闭环（半天）

把 `imx95_standalone_runner.py` 和 `act_vision_neutron.tflite` 拷到 i.MX 95 上：

```bash
# 不插摄像头、不插舵机，纯测 NPU 推理 + 30Hz 双线程框架
python3 imx95_standalone_runner.py \
  --vision-tflite act_vision_neutron.tflite \
  --mock --mock-cam --control-hz 30 --duration 15

# 插上一个普通 USB 摄像头，测“真实采图 + Neutron NPU 推理 + 30Hz 虚拟舵机输出”
python3 imx95_standalone_runner.py \
  --vision-tflite act_vision_neutron.tflite \
  --mock --cam-id 0 --control-hz 30 --duration 15
```

---

## Step 4：SO-101 电子件到货后的实机对接

1. 在 PC 上用 LeRobot 遥操作录 50 条 SO-101 抓取数据并训练 `ACT`；
2. 跑 Step 2 脚本一键导出 `act_vision_neutron.tflite` + `act_policy_head.onnx` + `act_meta.json` 拷入 i.MX 95；
3. 在 `imx95_standalone_runner.py` 的 `ServoInterface` 中接入飞特 `scservo_sdk` 读写 `/dev/ttyACM0`，拔掉 PC，即可实现 **i.MX 95 独立离线控制 SO-101**！

---

## 串口日志与远程同步

i.MX 95 的 Linux 控制台使用 `COM15`，参数为 `115200 8N1`。在 Windows 仓库根目录执行：

```powershell
powershell -ExecutionPolicy Bypass -File .\imx95_so101\tools\capture_serial.ps1
```

- 可交互的脱敏日志追加到 `imx95_so101/logs/imx95_serial.log`，并每 60 秒尝试推送到远端。
- 完整原始日志写入 `imx95_so101/logs/imx95_serial.raw.log`，该文件被 `.gitignore` 排除，不会公开。
- 日志中的 MAC、UID、machine-id、boot-id、密码和 token 会被替换为 `<redacted>`。
- 按 `Ctrl+C` 结束串口会话时，会再执行一次同步。

仅同步现有日志：

```powershell
powershell -ExecutionPolicy Bypass -File .\imx95_so101\tools\sync_serial_log.ps1
```
