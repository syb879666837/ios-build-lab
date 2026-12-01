#!/usr/bin/env python3
"""MeloNX M2 定制补丁脚本 v1（在云端 runner 上执行，只改克隆下来的副本）。

目标：iPad Pro M2 8GB / iPadOS 16.6 / TrollStore。
设计原则：任何一处没找到都不许让构建失败，只 warning；所有改动幂等（带标记）。

补丁点（按 M2 优化）：
  A. 部署目标 26.2 -> 16.0（否则 16.6 设备装不上，这是硬门槛）
  B. Options.swift 性能默认值：
     - disableShaderCache  true  -> false  （shader 缓存开着，进游戏不再全量重编）
     - enableTextureRecompression true -> false（M2 GPU 8GB 不需要省显存，省 CPU）
     - enableAsyncShaderCompilation false -> true（shader 后台编，不卡帧）
     - ignoreMissingServices false -> true（进菜单缺服务防崩）
  C. 模拟主线程 QoS 钉到 USER_INTERACTIVE（M2 性能核吃满）
  D. NativeAOT 加 IlcOptimizationPreference=Speed
"""
import os
import re
import sys

TARGET_IOS = "16.0"
MARK = "MeloNX-custom"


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
        new, n = re.subn(
            r"(IPHONEOS_DEPLOYMENT_TARGET\s*=\s*)[0-9]+\.[0-9]+",
            r"\g<1>" + TARGET_IOS,
            text,
        )
        if n:
            write(path, new)
            total += n
            files += 1
            print(f"[ok] {os.path.relpath(path, root)}: {n} 处部署目标 -> {TARGET_IOS}")
    print(f"[summary] 部署目标共改 {total} 处，涉及 {files} 个文件")
    if total == 0:
        print("[warn] 一处都没改到，检查上游结构是否变了")


def patch_options_defaults(root):
    """Options.swift 的性能默认值。带标记防重复。"""
    path = os.path.join(root, "src", "MeloNX", "MeloNX", "Core", "Models", "Options", "Options.swift")
    if not os.path.isfile(path):
        print("[warn] 没找到 Options.swift，跳过默认值补丁")
        return
    text = read(path)
    if f"{MARK}: perf-defaults" in text:
        print("[info] Options.swift 已打过性能默认值补丁，跳过")
        return

    changes = []

    def sub(pattern, repl, desc, count=1):
        nonlocal text
        new, n = re.subn(pattern, repl, text, count=count)
        if n:
            text = new
            changes.append(desc)

    sub(r"var disableShaderCache: Bool = true", r"var disableShaderCache: Bool = false  // \g<0>", "disableShaderCache true->false")
    sub(r"var enableTextureRecompression: Bool = true", r"var enableTextureRecompression: Bool = false  // \g<0>", "enableTextureRecompression true->false")
    sub(r"var enableAsyncShaderCompilation: Bool = false", r"var enableAsyncShaderCompilation: Bool = true  // \g<0>", "enableAsyncShaderCompilation false->true")
    sub(r"var ignoreMissingServices: Bool = false", r"var ignoreMissingServices: Bool = true  // \g<0>", "ignoreMissingServices false->true")

    if changes:
        text = text.replace(
            "struct Options {",
            f"// {MARK}: perf-defaults applied (shader cache on, no tex recompress, async shaders, ignore missing services)\nstruct Options {{",
            1,
        )
        write(path, text)
        for c in changes:
            print(f"[ok] Options.swift: {c}")
    else:
        print("[warn] Options.swift 一处都没匹配上（上游常量名可能变了）")


def patch_thread_qos(root):
    """模拟主线程 QoS -> USER_INTERACTIVE（M2 性能核）。幂等。"""
    path = os.path.join(root, "src", "MeloNX", "MeloNX", "Core", "RyujinxController.swift")
    if not os.path.isfile(path):
        print("[warn] 没找到 RyujinxController.swift，跳过 QoS 补丁")
        return
    text = read(path)
    if f"{MARK}: thread-qos" in text:
        print("[info] RyujinxController.swift 已打过 QoS 补丁，跳过")
        return

    anchor = "Thread.detachNewThread {"
    if anchor not in text:
        print("[warn] 没找到 Thread.detachNewThread 锚点，跳过 QoS 补丁")
        return

    qos_code = (
        anchor
        + f"\n            // {MARK}: thread-qos — pin the emulation thread to the highest QoS so the\n"
        + "            // M2 performance cores pick it up immediately (Darwin scheduler hint).\n"
        + "            pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0)\n"
    )
    text = text.replace(anchor, qos_code, 1)

    if "import Darwin" not in text.split("public")[0]:
        text = text.replace("import SwiftUI", "import SwiftUI\nimport Darwin", 1)

    write(path, text)
    print(f"[ok] RyujinxController.swift: 模拟线程 QoS -> USER_INTERACTIVE + import Darwin")


def patch_ilc_speed(root):
    """Ryujinx.Library NativeAOT 编译加 Speed 优先。幂等。"""
    path = os.path.join(root, "src", "Ryujinx.Library", "Ryujinx.Library.csproj")
    if not os.path.isfile(path):
        print("[info] 没找到 Ryujinx.Library.csproj（workflow 命令行也会传 Ilc 参数），跳过")
        return
    text = read(path)
    if "IlcOptimizationPreference" in text:
        print("[info] csproj 已有 Ilc 参数，跳过")
        return
    if "<PropertyGroup>" in text:
        new = text.replace(
            "<PropertyGroup>",
            f"<PropertyGroup>\n    <!-- {MARK}: prefer max native code speed for the AOT core -->\n    <IlcOptimizationPreference>Speed</IlcOptimizationPreference>",
            1,
        )
        write(path, new)
        print("[ok] Ryujinx.Library.csproj: IlcOptimizationPreference=Speed")
    else:
        print("[warn] csproj 没有 PropertyGroup，跳过")


def main():
    if len(sys.argv) < 2:
        print("用法: patch_melonx.py <src> [级别 1|2|3]")
        return 2
    root = sys.argv[1]
    level = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    if not os.path.isdir(root):
        print(f"[error] 目录不存在: {root}")
        return 1

    print(f"=== MeloNX M2 补丁 v1，级别 {level}，源码 {root} ===")
    patch_deployment_target(root)          # A：级别 1 就有（装得上是底线）
    if level >= 2:
        patch_options_defaults(root)       # B
    if level >= 3:
        patch_thread_qos(root)             # C
        patch_ilc_speed(root)              # D
    print("\n=== 补丁脚本结束 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
