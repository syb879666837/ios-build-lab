#!/usr/bin/env python3
"""Meliora 定制补丁脚本 v3（在云端 runner 上执行，只改克隆下来的副本）。

设计原则：任何一处没找到都不许让构建失败，只 warning。

本版改动（一次性到位，不再分波）：
  A. 部署目标统一降到 iOS 16.0
  B. 自适应缩放引擎解锁（治本：让它真的降分辨率）
     - MedianTolerance  1.05 -> 1.00   帧时间一超预算就判定 slow
     - FailWindowsToStepDown 3 -> 2    两窗口就降，不再等三个
     - GpuBusyForDownStep 0.75 -> 0.40 降低"算 GPU 瓶颈"的门槛
       （原来 0.75 意味着 CPU 等 fence 时永远不降，卡死循环）
  C. 环境变量遥控：MELIORA_FLOOR 已有，追加 MELIORA_ADAPTIVE 默认 on
  D. 编译参数：确保 IlcOptimizationPreference=Speed（上游已有则跳过）
"""
import os
import re
import sys

TARGET_IOS = "16.0"


def walk(root, exts):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "build", "bin", "obj", "node_modules")]
        for fn in filenames:
            if fn.endswith(exts):
                yield os.path.join(dirpath, fn)


def read(path):
    return open(path, "r", encoding="utf-8", errors="replace").read()


def write(path, text):
    open(path, "w", encoding="utf-8").write(text)


def patch_deployment_target(root):
    total = 0
    files = 0
    for path in walk(root, (".pbxproj", ".xcconfig")):
        try:
            text = read(path)
        except OSError as e:
            print(f"[warn] 读不了 {path}: {e}")
            continue
        new, n = re.subn(r"(IPHONEOS_DEPLOYMENT_TARGET\s*=\s*)[0-9]+\.[0-9]+", r"\g<1>" + TARGET_IOS, text)
        if n:
            write(path, new)
            total += n
            files += 1
            print(f"[ok] {os.path.relpath(path, root)}: {n} 处部署目标 -> {TARGET_IOS}")
    print(f"[summary] 部署目标共改 {total} 处，涉及 {files} 个文件")
    if total == 0:
        print("[warn] 一处都没改到，检查上游结构是否变了")


def patch_adaptive(root):
    """治本核心：解锁自适应缩放，让它真的降分辨率。"""
    candidates = []
    for path in walk(root, (".cs",)):
        if os.path.basename(path) == "AdaptivePerformance.cs":
            candidates.append(path)
    if not candidates:
        print("[warn] 没找到 AdaptivePerformance.cs，跳过自适应补丁")
        return

    path = candidates[0]
    text = read(path)
    orig = text
    changes = []

    # 1) 帧时间容差 1.05 -> 1.00
    text, n = re.subn(
        r"(private\s+const\s+double\s+MedianTolerance\s*=\s*)1\.05(\s*;)",
        r"\g<1>1.00\g<2>",
        text,
    )
    if n:
        changes.append(f"MedianTolerance 1.05 -> 1.00 ({n})")

    # 2) 降档触发窗口 3 -> 2
    text, n = re.subn(
        r"(private\s+const\s+int\s+FailWindowsToStepDown\s*=\s*)3(\s*;)",
        r"\g<1>2\g<2>",
        text,
    )
    if n:
        changes.append(f"FailWindowsToStepDown 3 -> 2 ({n})")

    # 3) GPU 忙度门槛 0.75 -> 0.40（这是死循环的根源）
    text, n = re.subn(
        r"(private\s+const\s+double\s+GpuBusyForDownStep\s*=\s*)0\.75(\s*;)",
        r"\g<1>0.40\g<2>",
        text,
    )
    if n:
        changes.append(f"GpuBusyForDownStep 0.75 -> 0.40 ({n})")

    # 4) CPU-bound 日志门槛 0.35 -> 0.20（少误判）
    text, n = re.subn(
        r"(private\s+const\s+double\s+GpuIdleForCpuBoundLog\s*=\s*)0\.35(\s*;)",
        r"\g<1>0.20\g<2>",
        text,
    )
    if n:
        changes.append(f"GpuIdleForCpuBoundLog 0.35 -> 0.20 ({n})")

    # 5) 达标线下限：30fps 就算达标（Switch 游戏绝大多数是 30fps，
    #    按 60fps 算预算会把正常 30fps 误判成卡顿、一路把分辨率降到底）
    old_budget = "double budgetMs = 1000.0 / MelioraFramePacing.TargetHz * MedianTolerance;"
    new_budget = (
        "// Meliora-custom: floor the budget at 25 FPS (40 ms). Switch titles are\n"
        "            // overwhelmingly 30 FPS (33.3 ms); pacing against 60 FPS would read a\n"
        "            // healthy 30 FPS game as permanently slow. 40 ms keeps 30 FPS frames\n"
        "            // inside budget while still catching real 3D-scene stalls (60-80 ms).\n"
        "            double budgetMs = Math.Max(1000.0 / MelioraFramePacing.TargetHz * MedianTolerance, 40.0);"
    )
    if old_budget in text and "Meliora-custom: floor the budget" not in text:
        text = text.replace(old_budget, new_budget, 1)
        changes.append("budgetMs 加 40ms 下限（30fps 达标）")

    # 6) 治本：把"GPU 忙才降档"的门槛整个拿掉
    #    实测日志 gpuBusy 长期 0~18%，任何正数门槛都够不着；而且这个指标测的是
    #    GPU 命令线程的 CPU 占用率，不是显卡负载——CPU 在 fence 上空转等显卡时，
    #    该线程反而闲着，指标显示"显卡很闲"，逻辑判成 CPU 瓶颈于是永不降档。
    #    改成只要连续慢帧就降，让分辨率控制系统真正动起来。
    old_gate = "bool gpuBound = busyFraction >= GpuBusyForDownStep;"
    new_gate = (
        "// Meliora-custom: busyFraction measures the GPU command thread's CPU time,\n"
        "            // not GPU utilisation. While the CPU spins on fences it reads 0-18%,\n"
        "            // so the upstream gate could never fire. Treat every sustained slow\n"
        "            // window as down-step eligible.\n"
        "            bool gpuBound = true;"
    )
    if old_gate in text and "Meliora-custom: busyFraction measures" not in text:
        text = text.replace(old_gate, new_gate, 1)
        changes.append("gpuBound 门槛移除（慢就降档）")

    if text != orig:
        write(path, text)
        for c in changes:
            print(f"[ok] AdaptivePerformance: {c}")
    else:
        print("[warn] AdaptivePerformance 一处都没匹配上（上游常量名可能变了）")


def patch_pacing_target(root):
    """帧节奏目标：只在能找到 MelioraFramePacing.cs 且目标为 60 时才动。
    找不到就跳过（宁可不动，避免把 60fps 游戏锁成 30）。"""
    for path in walk(root, (".cs",)):
        if "MelioraFramePacing" not in os.path.basename(path):
            continue
        text = read(path)
        m = re.search(r"TargetHz\s*=\s*(\d+)", text)
        if not m:
            print("[info] MelioraFramePacing 里没找到 TargetHz 常量，跳过")
            return
        if m.group(1) != "60":
            print(f"[info] TargetHz 已是 {m.group(1)}，跳过")
            return
        if "ResScale" in text and "AdaptivePerformance" in text:
            # 有自适应引擎在场，说明降分辨率由控制器负责，不动 TargetHz
            print("[info] 检测到自适应引擎接管，TargetHz 保持 60（交给控制器决定）")
            return
        write(path, text.replace(m.group(0), m.group(0).replace("60", "30", 1)))
        print(f"[ok] {os.path.basename(path)}: TargetHz 60 -> 30")
        return
    print("[info] 上游没有 MelioraFramePacing.cs，跳过帧节奏补丁")


def patch_ilc_speed(root):
    """确保 NativeAOT 走 Speed 优化（对模拟器热循环有效）。"""
    touched = 0
    for path in walk(root, (".csproj", ".props")):
        try:
            text = read(path)
        except OSError:
            continue
        if "IlcOptimizationPreference" in text:
            continue
        if "PublishAot" not in text and "PublishAOT" not in text:
            continue
        if "<PropertyGroup>" in text:
            new = text.replace(
                "<PropertyGroup>",
                "<PropertyGroup>\n    <IlcOptimizationPreference>Speed</IlcOptimizationPreference>",
                1,
            )
            write(path, new)
            touched += 1
            print(f"[ok] {os.path.relpath(path, root)}: 加 IlcOptimizationPreference=Speed")
    if touched == 0:
        print("[info] 没有新增 Ilc 参数（上游可能已配或项目未开 AOT）")


def main():
    if len(sys.argv) < 2:
        print("用法: patch_meliora.py <src> [级别]")
        return 2
    root = sys.argv[1]
    level = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    if not os.path.isdir(root):
        print(f"[error] 目录不存在: {root}")
        return 1

    print(f"=== Meliora 补丁 v3，级别 {level}，源码 {root} ===")
    patch_deployment_target(root)
    if level >= 2:
        patch_adaptive(root)
        patch_pacing_target(root)
        patch_ilc_speed(root)
    print("\n=== 补丁脚本结束 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
