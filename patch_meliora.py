#!/usr/bin/env python3
"""Meliora 定制补丁脚本 v4（在云端 runner 上执行，只改克隆下来的副本）。

设计原则：任何一处没找到都不许让构建失败，只 warning。

v4 相对 v3 的变化（依据 2026-12-01 00:56–01:02 真机日志）：
  实测自适应已经会降档（1.000x -> 0.950x -> 0.900x），但：
    * FloorFraction = 0.90 只允许降 10%，力度远远不够
    * DownStep = 0.95 每步只降 5%，场景一换就追不上
    * UpStep = 1.06 / PassWindowsToStepUp = 5 太急，画面忽糊忽清来回横跳
    * gpuBusy 在 3D 场景实测 99%，说明这个指标本身有效 → 恢复门槛（v3 里
      整个拿掉会在 CPU 瓶颈时无脑降分辨率，白糊画面）

本版改动：
  A. 部署目标统一降到 iOS 16.0
  B. 自适应缩放参数（核心）
     - MedianTolerance 1.05 -> 1.00
     - FailWindowsToStepDown 3 -> 2
     - GpuBusyForDownStep 0.75 -> 0.40
     - GpuIdleForCpuBoundLog 0.35 -> 0.20
     - budgetMs 下限 40ms（30fps 达标）
     - FloorFraction 0.90 -> 0.60        ← v4 新增
     - AbsoluteFloor 0.50 -> 0.45        ← v4 新增
     - DownStep 0.95 -> 0.85             ← v4 新增
     - UpStep 1.06 -> 1.03               ← v4 新增
     - PassWindowsToStepUp 5 -> 8        ← v4 新增
     - UpCooldownMs 8000 -> 15000        ← v4 新增
     - GpuBusyForUpStep 0.50 -> 0.35     ← v4 新增
  C. 编译参数：确保 IlcOptimizationPreference=Speed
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


def _sub_double(text, name, old, new, changes):
    text2, n = re.subn(
        r"(private\s+const\s+(?:float|double)\s+" + name + r"\s*=\s*)" + re.escape(old) + r"(f?\s*;)",
        r"\g<1>" + new + r"\g<2>",
        text,
    )
    if n:
        changes.append(f"{name} {old} -> {new} ({n})")
    return text2


def _sub_int(text, name, old, new, changes):
    text2, n = re.subn(
        r"(private\s+const\s+int\s+" + name + r"\s*=\s*)" + re.escape(old) + r"(\s*;)",
        r"\g<1>" + new + r"\g<2>",
        text,
    )
    if n:
        changes.append(f"{name} {old} -> {new} ({n})")
    return text2


def patch_adaptive(root):
    """治本核心：解锁自适应缩放并加大降档力度。"""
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

    text = _sub_double(text, "MedianTolerance", "1.05", "1.00", changes)
    text = _sub_int(text, "FailWindowsToStepDown", "3", "2", changes)
    text = _sub_double(text, "GpuBusyForDownStep", "0.75", "0.40", changes)
    text = _sub_double(text, "GpuIdleForCpuBoundLog", "0.35", "0.20", changes)

    # v4：降档力度与迟滞
    text = _sub_double(text, "FloorFraction", "0.90f", "0.60f", changes)
    text = _sub_double(text, "AbsoluteFloor", "0.5f", "0.45f", changes)
    text = _sub_double(text, "DownStep", "0.95f", "0.85f", changes)
    text = _sub_double(text, "UpStep", "1.06f", "1.03f", changes)
    text = _sub_int(text, "PassWindowsToStepUp", "5", "8", changes)
    text = _sub_int(text, "UpCooldownMs", "8000", "15000", changes)
    text = _sub_double(text, "GpuBusyForUpStep", "0.50", "0.35", changes)

    # 达标线下限：30fps 就算达标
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

    if text != orig:
        write(path, text)
        for c in changes:
            print(f"[ok] AdaptivePerformance: {c}")
    else:
        print("[warn] AdaptivePerformance 一处都没匹配上（上游常量名可能变了）")


def patch_pacing_target(root):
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
            print("[info] 检测到自适应引擎接管，TargetHz 保持 60（交给控制器决定）")
            return
        write(path, text.replace(m.group(0), m.group(0).replace("60", "30", 1)))
        print(f"[ok] {os.path.basename(path)}: TargetHz 60 -> 30")
        return
    print("[info] 上游没有 MelioraFramePacing.cs，跳过帧节奏补丁")


def patch_ilc_speed(root):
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

    print(f"=== Meliora 补丁 v4，级别 {level}，源码 {root} ===")
    patch_deployment_target(root)
    if level >= 2:
        patch_adaptive(root)
        patch_pacing_target(root)
        patch_ilc_speed(root)
    print("\n=== 补丁脚本结束 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
