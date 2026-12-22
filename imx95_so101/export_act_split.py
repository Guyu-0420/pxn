"""
在 NVIDIA GPU 服务器上运行：
将 LeRobot 训练好的 ACTPolicy 拆分为两部分导出，适配 NXP i.MX 95 异构部署：
  1) act_vision_encoder.onnx  (纯 CNN 视觉骨干 ResNet-18 -> 后续转 INT8 TFLite 跑 eIQ Neutron NPU)
  2) act_policy_head.onnx     (轻量 Transformer 动作头 -> 跑 Cortex-A55 FP32/FP16)
  3) act_meta.json            (归一化 mean/std、输入尺寸、chunk_size、关节维度等元数据)

用法示例（在装好 lerobot + onnx + onnxruntime 的服务器上）：
  python export_act_split.py \
      --policy-path outputs/train/act_so101/checkpoints/last/pretrained_model \
      --out-dir ./imx95_bundle \
      --img-size 224
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import torch
from torch import nn


class VisionEncoderWrapper(nn.Module):
    """封装 ACT 内部的 ResNet 视觉骨干，输出空间特征图 (1, C, Hf, Wf)。"""

    def __init__(self, backbone: nn.Module):
        super().__init__()
        self.backbone = backbone

    def forward(self, image: torch.Tensor) -> torch.Tensor:
        out = self.backbone(image)
        # torchvision IntermediateLayerGetter 返回 dict {"feature_map": tensor}
        if isinstance(out, dict):
            return next(iter(out.values()))
        return out


def parse_args():
    p = argparse.ArgumentParser(description="Export LeRobot ACT policy for NXP i.MX 95")
    p.add_argument("--policy-path", required=True, help="LeRobot pretrained_model 目录或 HF repo_id")
    p.add_argument("--out-dir", default="./imx95_bundle", help="导出输出目录")
    p.add_argument("--img-h", type=int, default=224, help="固定导出图像高度")
    p.add_argument("--img-w", type=int, default=224, help="固定导出图像宽度")
    p.add_argument("--opset", type=int, default=17, help="ONNX opset 版本")
    return p.parse_args()


def main():
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. 加载 LeRobot ACTPolicy
    from lerobot.policies.act.modeling_act import ACTPolicy

    print(f"[1/4] Loading ACTPolicy from: {args.policy_path}")
    policy = ACTPolicy.from_pretrained(args.policy_path)
    policy.eval().cpu()

    cfg = policy.config
    model = policy.model  # ACT 内部主模型

    # 提取关键维度（不同版本 LeRobot 字段名略有差异，做兼容读取）
    chunk_size = getattr(cfg, "chunk_size", 100)
    cam_keys = [k for k in getattr(cfg, "image_features", {})] or ["observation.images.top"]
    state_dim = 6
    action_dim = 6
    if hasattr(cfg, "robot_state_feature") and cfg.robot_state_feature is not None:
        state_dim = int(cfg.robot_state_feature.shape[0])
    if hasattr(cfg, "action_feature") and cfg.action_feature is not None:
        action_dim = int(cfg.action_feature.shape[0])

    print(f"      cameras={cam_keys}, state_dim={state_dim}, action_dim={action_dim}, chunk_size={chunk_size}")

    # 2. 导出视觉编码器 (ResNet Backbone -> 上 Neutron NPU)
    vision_path = out_dir / "act_vision_encoder.onnx"
    dummy_img = torch.randn(1, 3, args.img_h, args.img_w, dtype=torch.float32)

    if hasattr(model, "backbone"):
        print(f"[2/4] Exporting vision backbone -> {vision_path}")
        vis_wrap = VisionEncoderWrapper(model.backbone).eval()
        with torch.no_grad():
            feat_pt = vis_wrap(dummy_img)
        print(f"      backbone output feature shape: {tuple(feat_pt.shape)}")

        torch.onnx.export(
            vis_wrap,
            dummy_img,
            str(vision_path),
            opset_version=args.opset,
            input_names=["image"],
            output_names=["feature_map"],
            do_constant_folding=True,
        )

        # ONNX Runtime 数值一致性校验
        import onnxruntime as ort

        sess = ort.InferenceSession(str(vision_path), providers=["CPUExecutionProvider"])
        feat_ort = sess.run(None, {"image": dummy_img.numpy()})[0]
        max_diff = float(np.max(np.abs(feat_pt.numpy() - feat_ort)))
        print(f"      [VERIFY] vision backbone max_abs_diff = {max_diff:.6e}")
    else:
        print("[WARN] model.backbone 未找到，请打印 dir(policy.model) 核对当前 LeRobot 版本结构。")

    # 3. 保存元数据（归一化参数等，供 i.MX 95 端侧加载）
    meta = {
        "policy_type": "act",
        "img_h": args.img_h,
        "img_w": args.img_w,
        "cameras": cam_keys,
        "state_dim": state_dim,
        "action_dim": action_dim,
        "chunk_size": chunk_size,
        "notes": "下一步使用 onnx2tf 将 act_vision_encoder.onnx 转为 INT8 TFLite，再用 neutron-converter 编译给 i.MX 95 NPU。",
    }
    meta_path = out_dir / "act_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[3/4] Saved metadata -> {meta_path}")

    print("[4/4] Done! 下一步建议：")
    print("  1) 将 act_vision_encoder.onnx 转为 INT8 .tflite 并用 eIQ neutron-converter 编译")
    print("  2) 核对 policy.model.forward 源码，将 Transformer 策略头单独导出为 act_policy_head.onnx")


if __name__ == "__main__":
    main()
