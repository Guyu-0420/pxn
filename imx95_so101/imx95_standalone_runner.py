"""
NXP i.MX 95 独立运行端侧控制骨架（不依赖 PyTorch，不依赖上位机 PC）。

架构：
  - 推理线程（低频 10-20 Hz）：读 V4L2 摄像头 + 当前关节角 -> Neutron NPU (TFLite) 跑视觉编码 ->
    Cortex-A55 (ONNX Runtime) 跑策略头 -> 更新动作块缓存 (Action Chunk)。
  - 控制线程（高频 30-50 Hz）：按固定周期从动作块取目标关节角 -> 限幅与平滑 -> 串口发给 SO-101 舵机。

无实机时可直接加 --mock 在 i.MX 95 上测试全链路延迟与稳定性：
  python3 imx95_standalone_runner.py --mock --vision-tflite act_vision_neutron.tflite --control-hz 30
"""
from __future__ import annotations

import argparse
import threading
import time
from dataclasses import dataclass, field

import numpy as np


@dataclass
class SharedState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    current_joints: np.ndarray = field(default_factory=lambda: np.zeros(6, dtype=np.float32))
    action_chunk: np.ndarray | None = None  # shape: (chunk_size, 6)
    chunk_idx: int = 0
    stop_event: threading.Event = field(default_factory=threading.Event)


class VisionNPU:
    """加载编译给 i.MX 95 eIQ Neutron NPU 的 INT8 TFLite 视觉编码器。"""

    def __init__(self, tflite_path: str | None, delegate_path: str):
        self.interpreter = None
        if tflite_path is None:
            print("[VisionNPU] 未提供 tflite 模型，使用纯占位模式 (dummy inference)。")
            return

        import tflite_runtime.interpreter as tflite

        delegates = []
        try:
            delegates.append(tflite.load_delegate(delegate_path))
            print(f"[VisionNPU] 已加载 Neutron Delegate: {delegate_path}")
        except Exception as e:
            print(f"[VisionNPU][WARN] 加载 Neutron Delegate 失败，回退 CPU: {e}")

        self.interpreter = tflite.Interpreter(model_path=tflite_path, experimental_delegates=delegates)
        self.interpreter.allocate_tensors()
        self.in_det = self.interpreter.get_input_details()[0]
        self.out_det = self.interpreter.get_output_details()[0]
        print(f"[VisionNPU] input={self.in_det['shape']} {self.in_det['dtype']} -> output={self.out_det['shape']}")

    def infer(self, img_rgb: np.ndarray) -> np.ndarray:
        if self.interpreter is None:
            time.sleep(0.015)  # 模拟 ~15ms 视觉推理
            return np.zeros((1, 512, 7, 7), dtype=np.float32)

        x = img_rgb
        if self.in_det["dtype"] == np.int8:
            scale, zp = self.in_det["quantization"]
            x = np.clip(np.round(x / scale + zp), -128, 127).astype(np.int8)
        else:
            x = x.astype(self.in_det["dtype"])
        self.interpreter.set_tensor(self.in_det["index"], x)
        self.interpreter.invoke()
        return self.interpreter.get_tensor(self.out_det["index"])


class ServoInterface:
    """SO-101 飞特 STS3215 串口抽象；--mock 模式下无需硬件即可跑通控制环。"""

    def __init__(self, port: str, mock: bool = True):
        self.mock = mock
        self.port = port
        self._sim_pos = np.zeros(6, dtype=np.float32)
        if not mock:
            raise NotImplementedError(
                "实机模式请接入 Feetech scservo_sdk 或 LeRobot FeetechMotorsBus 读写 /dev/ttyACM0。"
            )

    def read_joints(self) -> np.ndarray:
        return self._sim_pos.copy()

    def write_joints(self, target: np.ndarray) -> None:
        # 安全保护：单步最大变化限幅，防止飞车
        delta = np.clip(target - self._sim_pos, -0.05, 0.05)
        self._sim_pos = self._sim_pos + delta


def inference_loop(state: SharedState, vision: VisionNPU, cam_id: int, img_size: int, mock_cam: bool):
    cap = None
    if not mock_cam:
        import cv2
        cap = cv2.VideoCapture(cam_id, cv2.CAP_V4L2)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)

    count = 0
    while not state.stop_event.is_set():
        t0 = time.perf_counter()
        if cap is not None:
            import cv2
            ok, frame = cap.read()
            if not ok:
                time.sleep(0.01)
                continue
            frame = cv2.resize(frame, (img_size, img_size))
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
            img_in = np.expand_dims(frame, axis=0)  # NHWC for TFLite
        else:
            img_in = np.zeros((1, img_size, img_size, 3), dtype=np.float32)

        t1 = time.perf_counter()
        _feat = vision.infer(img_in)
        t2 = time.perf_counter()

        # TODO: 在此处调用 act_policy_head.onnx (Cortex-A55) 输出 shape=(chunk_size, 6) 的动作块
        fake_chunk = np.sin(np.linspace(0, 1, 50)[:, None] + count * 0.1).astype(np.float32) * np.ones((1, 6), dtype=np.float32)

        with state.lock:
            state.action_chunk = fake_chunk
            state.chunk_idx = 0

        count += 1
        if count % 20 == 0:
            print(f"[Infer #{count}] cam={(t1-t0)*1e3:.1f}ms | vision={(t2-t1)*1e3:.1f}ms | total={(time.perf_counter()-t0)*1e3:.1f}ms")

    if cap is not None:
        cap.release()


def control_loop(state: SharedState, servo: ServoInterface, hz: float):
    period = 1.0 / hz
    ticks = 0
    while not state.stop_event.is_set():
        t0 = time.perf_counter()
        joints = servo.read_joints()
        with state.lock:
            state.current_joints = joints
            target = None
            if state.action_chunk is not None and state.chunk_idx < len(state.action_chunk):
                target = state.action_chunk[state.chunk_idx]
                state.chunk_idx += 1

        if target is not None:
            servo.write_joints(target)

        ticks += 1
        if ticks % int(hz * 2) == 0:
            print(f"[Ctrl {hz:.0f}Hz] ticks={ticks} | pos={np.round(servo.read_joints(), 3)}")

        sleep_t = period - (time.perf_counter() - t0)
        if sleep_t > 0:
            time.sleep(sleep_t)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--vision-tflite", default=None, help="Neutron 编译后的视觉编码器 .tflite")
    p.add_argument("--delegate", default="/usr/lib/libneutron_delegate.so")
    p.add_argument("--cam-id", type=int, default=0)
    p.add_argument("--img-size", type=int, default=224)
    p.add_argument("--port", default="/dev/ttyACM0")
    p.add_argument("--control-hz", type=float, default=30.0)
    p.add_argument("--mock", action="store_true", help="无舵机硬件时启用虚拟舵机模式")
    p.add_argument("--mock-cam", action="store_true", help="无摄像头时启用虚拟图像输入")
    p.add_argument("--duration", type=float, default=10.0, help="试运行时长(秒)，0表示一直运行")
    args = p.parse_args()

    state = SharedState()
    vision = VisionNPU(args.vision_tflite, args.delegate)
    servo = ServoInterface(args.port, mock=args.mock)

    t_inf = threading.Thread(target=inference_loop, args=(state, vision, args.cam_id, args.img_size, args.mock_cam), daemon=True)
    t_ctrl = threading.Thread(target=control_loop, args=(state, servo, args.control_hz), daemon=True)
    t_inf.start()
    t_ctrl.start()

    try:
        if args.duration > 0:
            time.sleep(args.duration)
        else:
            while True:
                time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        state.stop_event.set()
        t_inf.join(timeout=2)
        t_ctrl.join(timeout=2)
        print("Stopped cleanly.")


if __name__ == "__main__":
    main()
