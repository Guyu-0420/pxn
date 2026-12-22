#!/bin/sh
# 在 NXP i.MX 95 Yocto Linux 板端运行，一键检查 eIQ Neutron、Python 推理栈、相机与串口驱动

echo "=== 1. 系统与内核信息 ==="
uname -a
cat /etc/os-release 2>/dev/null | head -n 4

echo "\n=== 2. 检查 eIQ Neutron NPU 库与工具 ==="
ls -lh /usr/lib/libneutron_delegate.so* 2>/dev/null || echo "[WARN] 未在 /usr/lib 找到 libneutron_delegate.so"
which benchmark_model 2>/dev/null || find /usr -name "benchmark_model" 2>/dev/null | head -n 3
ls -l /dev/neutron* 2>/dev/null || echo "[INFO] 检查 /dev 下 NPU 设备节点:" && ls /dev/ | grep -iE "neutron|npu|ethos" || true

echo "\n=== 3. 检查 Python 推理依赖 ==="
python3 --version
python3 -c "
for mod in ['numpy', 'cv2', 'tflite_runtime', 'onnxruntime', 'serial']:
    try:
        m = __import__(mod)
        print(f'  [OK]   {mod} ({getattr(m, \"__version__\", \"installed\")})')
    except Exception as e:
        print(f'  [MISS] {mod}: {e}')
"

echo "\n=== 4. 检查 USB 摄像头 (V4L2) 与串口设备 (SO-101 驱动板) ==="
ls -l /dev/video* 2>/dev/null | head -n 8 || echo "[INFO] 当前未插入摄像头"
ls -l /dev/ttyACM* /dev/ttyUSB* 2>/dev/null || echo "[INFO] 当前未插入 USB 串口设备"
zcat /proc/config.gz 2>/dev/null | grep -E "CONFIG_USB_ACM|CONFIG_USB_SERIAL_CH341|CONFIG_USB_SERIAL_FTDI_SIO" || true
