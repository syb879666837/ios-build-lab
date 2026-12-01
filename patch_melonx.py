#!/usr/bin/env python3
"""MeloNX M2 定制补丁脚本 v2（在云端 runner 上执行，只改克隆下来的副本）。

目标：iPad Pro M2 8GB / iPadOS 16.6 / TrollStore。
设计原则：任何一处没找到都不许让构建失败，只 warning；所有改动幂等（带标记）。

v2 大改翻译层（治本）：
  E. CPU 翻译层：解锁 Hypervisor 虚拟化直通（尼尔单核卡顿的根刀）
     - ArmProcessContextFactory.cs：IsMacOS() -> IsMacOS()||IsIOS()（上游硬编码把 iOS 排除了）
     - Library.cs：appleHV 分支不再强制 IOS=false（16.4+ 走正常逻辑）
     - HvEngine.cs/HvCpuContext.cs/HvMemoryManager.cs/HvExecutionContextVcpu.cs 等：
       [SupportedOSPlatform("macos")] -> "macos,ios"（没这个属性 iOS 侧 NativeAOT 编译警告+运行时直接拒绝）
     - HvApi.cs：同上
     - Options.swift：useHypervisor 默认 true
     - MeloNX.entitlements：加 com.apple.private.hypervisor（TrollStore 能签）
  F. shader 翻译层：移植 lucasmrd 的 ClipDistance 修复（十三机兵闪屏/崩溃同类根因）
     - VertexToCompute.cs / GeometryToCompute.cs：Invalid output 分支加 DiscardOutputAccess
     - VertexToCompute.cs：新增 DiscardOutputAccess 方法
  （v1 的 A-D 保留：部署目标 16.0、性能默认值、QoS、ILC Speed）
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
    path = os.path.join(root, "MeloNX", "MeloNX", "Core", "Models", "Options", "Options.swift")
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
    path = os.path.join(root, "MeloNX", "MeloNX", "Core", "RyujinxController.swift")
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
    path = os.path.join(root, "Ryujinx.Library", "Ryujinx.Library.csproj")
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


HV_DIR_MARKER = f"{MARK}: hv-ios-unlock"


def _hv_files(root):
    hvdir = os.path.join(root, "Ryujinx.Cpu", "AppleHv")
    out = []
    if os.path.isdir(hvdir):
        for dirpath, dirnames, filenames in os.walk(hvdir):
            for fn in filenames:
                if fn.endswith(".cs"):
                    out.append(os.path.join(dirpath, fn))
    return out


def patch_hv_ios_unlock(root):
    """E1: AppleHv 全目录 SupportedOSPlatform("macos") -> "macos,ios"（幂等，目录级标记）。"""
    files = _hv_files(root)
    if not files:
        print("[warn] 没找到 Ryujinx.Cpu/AppleHv 目录，跳过 HV 解锁")
        return
    # 目录级幂等标记：找第一个文件检查
    marker_found = False
    for f in files:
        if 'SupportedOSPlatform("macos,ios")' in read(f):
            marker_found = True
            break
    if marker_found:
        print("[info] AppleHv 已解锁 iOS，跳过")
        return
    total = 0
    for path in files:
        text = read(path)
        new, n = re.subn(
            r'\[SupportedOSPlatform\("macos"\)\]',
            f'[{ "SupportedOSPlatform" }("macos,ios")]  // {MARK}: hv-ios-unlock',
            text,
        )
        if n:
            write(path, new)
            total += n
            print(f"[ok] {os.path.relpath(path, root)}: {n} 处 SupportedOSPlatform -> macos,ios")
    print(f"[summary] AppleHv 平台解锁共改 {total} 处")
    if total == 0:
        print("[warn] 一处都没改到（上游可能已改结构）")


def patch_factory_ios(root):
    """E2: ArmProcessContextFactory.cs 的 IsMacOS() || IsIOS()（CPU 引擎选择处，根刀）。"""
    path = os.path.join(root, "Ryujinx.HLE", "HOS", "ArmProcessContextFactory.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 ArmProcessContextFactory.cs，跳过")
        return
    text = read(path)
    if f"{MARK}: hv-ios-unlock" in text:
        print("[info] Factory 已解锁 iOS，跳过")
        return
    old = "if (OperatingSystem.IsMacOS() && isArm64Host && for64Bit && context.Device.Configuration.UseHypervisor)"
    new = f"if ((OperatingSystem.IsMacOS() || OperatingSystem.IsIOS()) && isArm64Host && for64Bit && context.Device.Configuration.UseHypervisor)  // {MARK}: hv-ios-unlock"
    if old in text:
        text = text.replace(old, new, 1)
        write(path, text)
        print("[ok] ArmProcessContextFactory: HV 引擎选择解锁 iOS")
    else:
        print("[warn] ArmProcessContextFactory 锚点没匹配上（上游可能改了条件）")


def patch_library_hv(root):
    """E3: Ryujinx.Library/Library.cs 的 appleHV 强制 IOS=false 分支去掉。"""
    path = os.path.join(root, "Ryujinx.Library", "Library.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 Library.cs，跳过")
        return
    text = read(path)
    if f"{MARK}: hv-ios-unlock" in text:
        print("[info] Library.cs 已解锁 HV，跳过")
        return
    old = (
        "            bool appleHV;\n"
        "            if (!OperatingSystem.IsIOSVersionAtLeast(16, 4) && options.UseHypervisor)\n"
        "                appleHV = true;\n"
        "            else if (OperatingSystem.IsIOS())\n"
        "                appleHV = false;\n"
        "            else\n"
        "                appleHV = options.UseHypervisor;"
    )
    new = (
        "            bool appleHV;\n"
        f"            // {MARK}: hv-ios-unlock — iOS 16.4+ ships the Hypervisor.framework; let the\n"
        "            // engine pick it when the user asked for it instead of hard-coding it off.\n"
        "            if (!OperatingSystem.IsIOSVersionAtLeast(16, 4) && options.UseHypervisor)\n"
        "                appleHV = false;  // below 16.4 there is no Hypervisor.framework on iOS\n"
        "            else\n"
        "                appleHV = options.UseHypervisor;"
    )
    if old in text:
        text = text.replace(old, new, 1)
        write(path, text)
        print("[ok] Library.cs: appleHV 不再强制 IOS=false（16.4+ 走用户设置）")
    else:
        print("[warn] Library.cs appleHV 块没匹配上（上游可能改了）")


def patch_options_hv_default(root):
    """E4: Options.swift useHypervisor 默认 true。"""
    path = os.path.join(root, "MeloNX", "MeloNX", "Core", "Models", "Options", "Options.swift")
    if not os.path.isfile(path):
        print("[warn] 没找到 Options.swift，跳过 HV 默认值")
        return
    text = read(path)
    if f"{MARK}: hv-default" in text:
        print("[info] Options.swift useHypervisor 已改，跳过")
        return
    old = "var useHypervisor: Bool = false"
    new = f"var useHypervisor: Bool = true  // {MARK}: hv-default — virtualize instead of JIT-translate"
    if old in text:
        text = text.replace(old, new, 1)
        write(path, text)
        print("[ok] Options.swift: useHypervisor 默认 true")
    else:
        print("[warn] useHypervisor 默认值没匹配上")


def patch_entitlements_hv(root):
    """E5: MeloNX.entitlements 加 hypervisor 权限（TrollStore 重签时生效）。"""
    path = os.path.join(root, "MeloNX", "MeloNX", "MeloNX.entitlements")
    if not os.path.isfile(path):
        print("[warn] 没找到 MeloNX.entitlements，跳过")
        return
    text = read(path)
    if "com.apple.private.hypervisor" in text:
        print("[info] entitlements 已有 hypervisor，跳过")
        return
    key = "\t<key>com.apple.developer.kernel.increased-memory-limit</key>\n\t<true/>\n"
    add = (
        "\t<key>com.apple.private.hypervisor</key>\n"
        "\t<true/>\n"
    )
    if key in text:
        text = text.replace(key, key + add, 1)
        write(path, text)
        print("[ok] MeloNX.entitlements: 加 com.apple.private.hypervisor")
    else:
        # 兜底：插在 </dict> 前
        if "</dict>" in text:
            text = text.replace("</dict>", add + "</dict>", 1)
            write(path, text)
            print("[ok] MeloNX.entitlements: 加 com.apple.private.hypervisor（兜底插入）")
        else:
            print("[warn] entitlements 结构不认识，跳过")


CLIP_MARKER = f"{MARK}: clipdistance-fix"


def _patch_clip_file(path, rel, is_vertex):
    text = read(path)
    if CLIP_MARKER in text:
        print(f"[info] {rel} 已打 ClipDistance 修复，跳过")
        return
    changes = 0
    # 1) Invalid output 分支加 DiscardOutputAccess 调用（GeometryToCompute 和 VertexToCompute 同款）
    old = 'context.GpuAccessor.Log($"Invalid output \\"{(IoVariable)operation.GetSource(0).Value}\\".");\n'
    new = old + f"                            newNode = VertexToCompute.DiscardOutputAccess(node, operation);  // {CLIP_MARKER}\n"
    # GeometryToCompute 里缩进是 28 空格层级（在 else 里再套一层）
    n_indent = text.count(old)
    if n_indent:
        text = text.replace(old, new)
        changes += n_indent
    # 2) 只有 VertexToCompute 需要：DiscardOutputAccess 方法本体（插在 class 结尾前最稳——
    #    用文件里最后一个方法定义行 GenerateVertexOffset 前插也行，但注意：上面 step1 已经
    #    在 text 里替换过，此时 text 里已含 DiscardOutputAccess 调用，直接搜 "DiscardOutputAccess" 
    #    判断会误判"已打过"，必须先记 flag）
    if is_vertex:
        anchor = "        private static Operand GenerateVertexOffset(ResourceManager resourceManager, LinkedListNode<INode> node, int location, int component)\n"
        method = (
            "        /// <summary>\n"
            f"        /// {CLIP_MARKER}: replaces an access to an output that has no slot reserved\n"
            "        /// for vertex-as-compute (e.g. a clip distance the shader writes but its\n"
            "        /// header does not declare as written). Hardware ignores such outputs, so\n"
            "        /// the store is dropped and a load reads zero. Leaving the original op in\n"
            "        /// place makes the SPIR-V backend look up an output variable a compute\n"
            "        /// shader never declares (KeyNotFoundException -> black flash / crash).\n"
            "        /// Ported from lucasmrd/MeloNX-ClipDistance-Fix commit 91eb2b6.\n"
            "        /// </summary>\n"
            "        internal static LinkedListNode<INode> DiscardOutputAccess(LinkedListNode<INode> node, Operation operation)\n"
            "        {\n"
            "            Operand dest = operation.Inst == Instruction.Load ? operation.Dest : Local();\n"
            "\n"
            "            return node.List.AddBefore(node, new Operation(Instruction.Copy, dest, Const(0)));\n"
            "        }\n\n"
        )
        # 判断方法本体是否已存在（不能用 "DiscardOutputAccess" in text——step1 的调用也含这个词）
        has_method = "internal static LinkedListNode<INode> DiscardOutputAccess" in text
        if anchor in text and not has_method:
            text = text.replace(anchor, method + anchor, 1)
            changes += 1
        elif has_method:
            pass  # 方法已在，只补了调用也 OK
    if changes:
        write(path, text)
        print(f"[ok] {rel}: ClipDistance 修复 {changes} 处")
    else:
        print(f"[warn] {rel} 一处都没匹配上（上游结构可能变了）")


def patch_clipdistance(root):
    """F: 移植 lucasmrd 的 vertex/geometry-as-compute 输出访问修复。"""
    v = os.path.join(root, "Ryujinx.Graphics.Shader", "Translation", "Transforms", "VertexToCompute.cs")
    g = os.path.join(root, "Ryujinx.Graphics.Shader", "Translation", "Transforms", "GeometryToCompute.cs")
    if os.path.isfile(v):
        _patch_clip_file(v, "VertexToCompute.cs", is_vertex=True)
    else:
        print("[warn] 没找到 VertexToCompute.cs，跳过")
    if os.path.isfile(g):
        _patch_clip_file(g, "GeometryToCompute.cs", is_vertex=False)
    else:
        print("[warn] 没找到 GeometryToCompute.cs，跳过")


def main():
    if len(sys.argv) < 2:
        print("用法: patch_melonx.py <src> [级别 1|2|3|4]")
        return 2
    root = sys.argv[1]
    level = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    if not os.path.isdir(root):
        print(f"[error] 目录不存在: {root}")
        return 1

    print(f"=== MeloNX M2 补丁 v2，级别 {level}，源码 {root} ===")
    patch_deployment_target(root)          # A：级别 1 就有（装得上是底线）
    if level >= 2:
        patch_options_defaults(root)       # B
    if level >= 3:
        patch_thread_qos(root)             # C
        patch_ilc_speed(root)              # D
    if level >= 4:
        # E：翻译层大改——Hypervisor 虚拟化直通（尼尔单核卡顿的根刀）
        patch_hv_ios_unlock(root)          # E1
        patch_factory_ios(root)            # E2
        patch_library_hv(root)             # E3
        patch_options_hv_default(root)     # E4
        patch_entitlements_hv(root)        # E5
        # F：shader 翻译层——ClipDistance/VAC 输出访问修复（闪屏根刀）
        patch_clipdistance(root)
    print("\n=== 补丁脚本结束 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
