#!/usr/bin/env python3
"""MeloNX M2 定制补丁脚本 v3（在云端 runner 上执行，只改克隆下来的副本）。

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

v3 级别 5“M2 硬改”（跳过死掉的 HV，补回性能）：
  G1 翻译线程 8 核 1->2；G2 shader 编译 worker 8 核 3->4；
  G3 纹理缓存 768->1024 MiB（除数 8->7）；G4 buffer 缓存 768->896 MiB（除数 12->10）；
  G5 JIT 代码缓存 256->512 MiB；G6 MoltenVK 每队列 command buffer 32->64；
  G7 新装默认 0.5x + MetalFX + 关各向异性 + 跳过文件校验。

v4 级别 6「测量版」：
  H. Ryujinx.Common/ThreadCpuMonitor.cs：用 Mach task_threads/thread_info 每 2 秒采样
     每线程 CPU 时间与 QoS，写 Documents/logs/threadmon.log；启动 20 秒后把
     HLE.* / GPU.* / GUI.RenderLoop 提升到 USER_INTERACTIVE（pthread override）。
     纯观测构建，便于决定下一步优化。
  I. MVK 环境变量/最终配置落盘 tmp/mvkdiag.txt。

v6 级别 7「帧时间分阶段测量」：
  J. WindowBase.Render 主循环记录 WaitFifo/ProcessFrame/PresentLoop 耗时，
     写 Documents/logs/frametime.log；Vulkan Window.Present 记录
     acquire/flush/fence/submit 耗时，写 Documents/logs/presenttime.log。
     用来判定 9fps 卡在 guest CPU、FIFO 处理、还是 GPU/呈现。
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


# ---------- v3：M2 硬改（级别 5，全部带 m2-hard 标记，幂等） ----------

M2_MARK = f"{MARK}: m2-hard"


def _replace_once(path, old, new, desc, probe=None):
    """单行精确替换；old 不在但 probe 在就当作已打过。"""
    text = read(path)
    if old in text:
        write(path, text.replace(old, new, 1))
        print(f"[ok] {desc}")
        return True
    if probe and probe in text:
        print(f"[info] {desc} 已打过，跳过")
    else:
        print(f"[warn] {desc} 锚点没匹配上")
    return False


def patch_translator_threads(root):
    """G1：后台翻译线程 8 核 1 -> 2（公式 (n-6)/3 -> (n-4)/2）。"""
    path = os.path.join(root, "ARMeilleure", "Translation", "Translator.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 Translator.cs，跳过翻译线程补丁")
        return
    _replace_once(
        path,
        "int unboundedThreadCount = Math.Max(1, (Environment.ProcessorCount - 6) / 3);",
        f"int unboundedThreadCount = Math.Max(1, (Environment.ProcessorCount - 4) / 2);  // {M2_MARK}-translator",
        "Translator.cs: 后台翻译线程 8 核 1->2",
        f"{M2_MARK}-translator",
    )


def patch_compile_workers(root):
    """G2：shader/pipeline 后台编译 worker 8 核 3 -> 4（>=8 核才加）。"""
    path = os.path.join(root, "Ryujinx.Graphics.Vulkan", "BackgroundCompilationScheduler.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 BackgroundCompilationScheduler.cs，跳过编译线程补丁")
        return
    old = "return Math.Clamp((Environment.ProcessorCount - 2) / 2, 1, 3);"
    new = (
        "return Environment.ProcessorCount >= 8\n"
        "                ? 4\n"
        "                : Math.Clamp((Environment.ProcessorCount - 2) / 2, 1, 3);"
        f"  // {M2_MARK}-shader-workers"
    )
    _replace_once(
        path, old, new,
        "BackgroundCompilationScheduler: 8 核编译 worker 3->4",
        f"{M2_MARK}-shader-workers",
    )


def patch_texture_cache(root):
    """G3：纹理缓存上限 768->1024 MiB，受限内存除数 8->7。"""
    path = os.path.join(root, "Ryujinx.Graphics.Gpu", "Image", "AutoDeleteCache.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 AutoDeleteCache.cs，跳过纹理缓存补丁")
        return
    _replace_once(
        path,
        "private const ulong MaxUnifiedTextureSizeCapacity = 768 * MiB;",
        f"private const ulong MaxUnifiedTextureSizeCapacity = 1024 * MiB;  // {M2_MARK}-texture",
        "AutoDeleteCache: 纹理缓存上限 768->1024 MiB",
        f"{M2_MARK}-texture",
    )
    _replace_once(
        path,
        "private const int ConstrainedMemoryDivisor = 8;",
        f"private const int ConstrainedMemoryDivisor = 7;  // {M2_MARK}-texture",
        "AutoDeleteCache: 受限内存除数 8->7",
        f"{M2_MARK}-texture",
    )


def patch_buffer_cache(root):
    """G4：buffer 缓存上限 768->896 MiB，受限内存除数 12->10。"""
    path = os.path.join(root, "Ryujinx.Graphics.Gpu", "Memory", "BufferCache.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 BufferCache.cs，跳过 buffer 缓存补丁")
        return
    _replace_once(
        path,
        "private const ulong MaxUnifiedBufferBytes = 768 * MiB;",
        f"private const ulong MaxUnifiedBufferBytes = 896 * MiB;  // {M2_MARK}-buffer",
        "BufferCache: 上限 768->896 MiB",
        f"{M2_MARK}-buffer",
    )
    _replace_once(
        path,
        "private const int ConstrainedMemoryDivisor = 12;",
        f"private const int ConstrainedMemoryDivisor = 10;  // {M2_MARK}-buffer",
        "BufferCache: 受限内存除数 12->10",
        f"{M2_MARK}-buffer",
    )


def patch_jit_cache(root):
    """G5：JIT 代码缓存 256->512 MiB（虚拟预留，按需提交）。"""
    path = os.path.join(root, "ARMeilleure", "Translation", "Cache", "JitCache.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 JitCache.cs，跳过 JIT 缓存补丁")
        return
    _replace_once(
        path,
        "private const int CacheSize = 256 * 1024 * 1024;",
        f"private const int CacheSize = 512 * 1024 * 1024;  // {M2_MARK}-jit",
        "JitCache: 256->512 MiB",
        f"{M2_MARK}-jit",
    )


def patch_mvk_tuning(root):
    """G6：MoltenVK 每队列在飞 command buffer 32 -> 64。"""
    path = os.path.join(root, "Ryujinx.Graphics.Vulkan", "MoltenVK", "MVKInitialization.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 MVKInitialization.cs，跳过 MoltenVK 补丁")
        return
    _replace_once(
        path,
        "private const uint MaxActiveMetalCommandBuffersPerQueue = 32;",
        f"private const uint MaxActiveMetalCommandBuffersPerQueue = 64;  // {M2_MARK}-mvk",
        "MVKInitialization: command buffers/queue 32->64",
        f"{M2_MARK}-mvk",
    )


def patch_m2_defaults(root):
    """G7：新装默认值对齐 M2 性能档（0.5x + MetalFX + 关各向异性 + 跳过文件校验）。"""
    path = os.path.join(root, "MeloNX", "MeloNX", "Core", "Models", "Options", "Options.swift")
    if not os.path.isfile(path):
        print("[warn] 没找到 Options.swift，跳过 M2 默认值补丁")
        return
    pairs = [
        ("var disableFsIntegrityChecks: Bool = false",
         f"var disableFsIntegrityChecks: Bool = true  // {M2_MARK}-defaults",
         "Options.swift: disableFsIntegrityChecks 默认 true"),
        ("var resScale: Float = 1.0",
         f"var resScale: Float = 0.5  // {M2_MARK}-defaults",
         "Options.swift: resScale 默认 0.5"),
        ("var maxAnisotropy: Float = -1.0",
         f"var maxAnisotropy: Float = 0.0  // {M2_MARK}-defaults",
         "Options.swift: maxAnisotropy 默认 0"),
        ("var scalingFilter: ScalingFilter = .bilinear",
         f"var scalingFilter: ScalingFilter = .metalFx  // {M2_MARK}-defaults",
         "Options.swift: scalingFilter 默认 MetalFX"),
    ]
    for old, new, desc in pairs:
        _replace_once(path, old, new, desc, f"{M2_MARK}-defaults")


THREADMON_MARK = f"{MARK}: threadmon"

THREADMON_CS = r'''using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace Ryujinx.Common
{
    /// <summary>
    /// MeloNX-custom: threadmon.
    /// Samples per-thread CPU time and QoS class with Mach APIs, writes a compact report to
    /// Documents/logs/threadmon.log, and after a short baseline raises the QoS of the emulation
    /// threads (guest CPU, GPU command, render submit) so the M2 scheduler keeps them hot.
    /// </summary>
    public static class ThreadCpuMonitor
    {
        private const string Marker = "MeloNX-custom: threadmon";
        private const uint ThreadBasicInfo = 3;
        private const uint ThreadBasicInfoCount = 10;
        private const uint QosUserInteractive = 0x21;
        private const double BoostAfterSeconds = 20.0;
        private const int TopThreads = 18;

        private static int _started;
        private static string _logPath = "";
        private static string _nativeError = "";
        private static readonly object _logLock = new object();
        private static readonly Stopwatch _clock = new Stopwatch();
        private static readonly Dictionary<IntPtr, double> _lastCpu = new Dictionary<IntPtr, double>();
        private static readonly Dictionary<IntPtr, IntPtr> _overrides = new Dictionary<IntPtr, IntPtr>();
        private static double _lastSampleTime;
        private static bool _boosted;

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate uint TaskSelfTrapFn();

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate int TaskThreadsFn(uint task, out IntPtr list, out uint count);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate int ThreadInfoFn(uint thread, uint flavor, IntPtr info, ref uint count);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate int MachPortDeallocateFn(uint task, uint name);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate int VmDeallocateFn(uint task, IntPtr address, IntPtr size);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate IntPtr PthreadFromMachFn(uint machThread);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate int PthreadGetNameFn(IntPtr thread, IntPtr name, IntPtr len);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate int PthreadGetQosFn(IntPtr thread, out uint qos, out int relative);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate IntPtr PthreadOverrideQosFn(IntPtr thread, uint qos, int relative);

        private static TaskSelfTrapFn _taskSelfTrap;
        private static TaskThreadsFn _taskThreads;
        private static ThreadInfoFn _threadInfo;
        private static MachPortDeallocateFn _machPortDeallocate;
        private static VmDeallocateFn _vmDeallocate;
        private static PthreadFromMachFn _pthreadFromMach;
        private static PthreadGetNameFn _pthreadGetName;
        private static PthreadGetQosFn _pthreadGetQos;
        private static PthreadOverrideQosFn _pthreadOverride;

        public static void Start()
        {
            if (!OperatingSystem.IsIOS())
            {
                return;
            }

            if (Interlocked.Exchange(ref _started, 1) != 0)
            {
                return;
            }

            try
            {
                _logPath = ResolveLogPath();
                string dir = Path.GetDirectoryName(_logPath);
                if (!string.IsNullOrEmpty(dir))
                {
                    Directory.CreateDirectory(dir);
                }

                _clock.Start();

                Log("=== " + Marker + " start ===");
                Log("pid=" + Environment.ProcessId + " cpus=" + Environment.ProcessorCount + " os=" + RuntimeInformation.OSDescription);
                Log("log=" + _logPath + " boost_after=" + BoostAfterSeconds + "s top=" + TopThreads);

                Thread worker = new Thread(Loop)
                {
                    IsBackground = true,
                    Name = "MeloNX.ThreadMon",
                };

                try
                {
                    worker.Priority = ThreadPriority.Lowest;
                }
                catch
                {
                }

                worker.Start();
            }
            catch (Exception e)
            {
                try
                {
                    Console.WriteLine(Marker + " start failed: " + e);
                }
                catch
                {
                }
            }
        }

        private static string ResolveLogPath()
        {
            string home = Environment.GetEnvironmentVariable("HOME");
            if (!string.IsNullOrEmpty(home))
            {
                return Path.Combine(home, "Documents", "logs", "threadmon.log");
            }

            return Path.Combine(Path.GetTempPath(), "threadmon.log");
        }

        private static void Loop()
        {
            try
            {
                Thread.Sleep(5000);

                if (!InitNative())
                {
                    Log("FATAL native init: " + _nativeError);
                    return;
                }

                Log("native OK; baseline samples start");
                TakeSample(true, 0.0);

                while (true)
                {
                    Thread.Sleep(2000);

                    double now = _clock.Elapsed.TotalSeconds;
                    double dt = now - _lastSampleTime;

                    if (!_boosted && now >= BoostAfterSeconds)
                    {
                        _boosted = true;
                        ApplyBoost();
                    }

                    TakeSample(false, dt);
                }
            }
            catch (Exception e)
            {
                Log("FATAL loop: " + e);
            }
        }

        private static bool InitNative()
        {
            string[] candidates = { "libSystem.dylib", "libSystem.B.dylib", "/usr/lib/libSystem.B.dylib" };
            IntPtr lib = IntPtr.Zero;

            for (int i = 0; i < candidates.Length; i++)
            {
                if (NativeLibrary.TryLoad(candidates[i], out lib) && lib != IntPtr.Zero)
                {
                    break;
                }

                lib = IntPtr.Zero;
            }

            if (lib == IntPtr.Zero)
            {
                _nativeError = "could not load libSystem";
                return false;
            }

            if (!TryExport(lib, "task_self_trap", out _taskSelfTrap)) return false;
            if (!TryExport(lib, "task_threads", out _taskThreads)) return false;
            if (!TryExport(lib, "thread_info", out _threadInfo)) return false;
            if (!TryExport(lib, "mach_port_deallocate", out _machPortDeallocate)) return false;
            if (!TryExport(lib, "vm_deallocate", out _vmDeallocate)) return false;
            if (!TryExport(lib, "pthread_from_mach_thread_np", out _pthreadFromMach)) return false;
            if (!TryExport(lib, "pthread_getname_np", out _pthreadGetName)) return false;
            if (!TryExport(lib, "pthread_get_qos_class_np", out _pthreadGetQos)) return false;
            if (!TryExport(lib, "pthread_override_qos_class_start_np", out _pthreadOverride)) return false;

            return true;
        }

        private static bool TryExport<T>(IntPtr lib, string name, out T fn) where T : Delegate
        {
            fn = null;

            IntPtr address;
            if (!NativeLibrary.TryGetExport(lib, name, out address))
            {
                _nativeError = "missing export " + name;
                return false;
            }

            fn = Marshal.GetDelegateForFunctionPointer<T>(address);
            return true;
        }

        private struct ThreadEntry
        {
            public IntPtr Pthread;
            public string Name;
            public uint Qos;
            public double Cpu;
        }

        private struct Row
        {
            public string Name;
            public uint Qos;
            public double Cores;
            public double Total;
            public bool IsNew;
        }

        private static List<ThreadEntry> Enumerate()
        {
            List<ThreadEntry> result = new List<ThreadEntry>(64);
            uint task = _taskSelfTrap();

            IntPtr ports;
            uint count;
            int kr = _taskThreads(task, out ports, out count);
            if (kr != 0)
            {
                throw new InvalidOperationException("task_threads kr=" + kr);
            }

            IntPtr info = Marshal.AllocHGlobal(64);

            try
            {
                for (uint i = 0; i < count; i++)
                {
                    uint port = (uint)Marshal.ReadInt32(ports, (int)(i * 4));
                    uint infoCount = ThreadBasicInfoCount;
                    int ir = _threadInfo(port, ThreadBasicInfo, info, ref infoCount);

                    if (ir == 0)
                    {
                        IntPtr pthread = _pthreadFromMach(port);
                        string name = "";
                        uint qos = 0;
                        int relative = 0;

                        if (pthread != IntPtr.Zero)
                        {
                            IntPtr buffer = Marshal.AllocHGlobal(128);
                            try
                            {
                                if (_pthreadGetName(pthread, buffer, (IntPtr)128) == 0)
                                {
                                    name = Marshal.PtrToStringUTF8(buffer) ?? "";
                                }
                            }
                            finally
                            {
                                Marshal.FreeHGlobal(buffer);
                            }

                            _pthreadGetQos(pthread, out qos, out relative);
                        }

                        double user = Marshal.ReadInt32(info, 0) + (Marshal.ReadInt32(info, 4) / 1000000.0);
                        double system = Marshal.ReadInt32(info, 8) + (Marshal.ReadInt32(info, 12) / 1000000.0);

                        ThreadEntry entry = new ThreadEntry();
                        entry.Pthread = pthread;
                        entry.Name = name;
                        entry.Qos = qos;
                        entry.Cpu = user + system;
                        result.Add(entry);
                    }

                    _machPortDeallocate(task, port);
                }
            }
            finally
            {
                Marshal.FreeHGlobal(info);
                _vmDeallocate(task, ports, (IntPtr)((long)count * 4));
            }

            return result;
        }

        private static void TakeSample(bool baseline, double dt)
        {
            double now = _clock.Elapsed.TotalSeconds;
            _lastSampleTime = now;

            List<ThreadEntry> threads;
            try
            {
                threads = Enumerate();
            }
            catch (Exception e)
            {
                Log("sample failed: " + e.Message);
                return;
            }

            List<Row> rows = new List<Row>(threads.Count);
            HashSet<IntPtr> alive = new HashSet<IntPtr>();
            double total = 0.0;

            for (int i = 0; i < threads.Count; i++)
            {
                ThreadEntry t = threads[i];
                IntPtr key = t.Pthread;

                if (key == IntPtr.Zero)
                {
                    key = (IntPtr)(0x70000000L + i);
                }

                alive.Add(key);

                Row row = new Row();
                row.Name = t.Name;
                row.Qos = t.Qos;
                row.Total = t.Cpu;

                double previous;
                if (!baseline && _lastCpu.TryGetValue(key, out previous))
                {
                    double delta = t.Cpu - previous;
                    if (delta < 0.0)
                    {
                        delta = 0.0;
                    }

                    row.Cores = dt > 0.001 ? delta / dt : 0.0;
                    total += row.Cores;
                }
                else
                {
                    row.IsNew = !baseline;
                }

                rows.Add(row);
                _lastCpu[key] = t.Cpu;
            }

            if (_lastCpu.Count > alive.Count)
            {
                List<IntPtr> dead = null;
                foreach (IntPtr key in _lastCpu.Keys)
                {
                    if (!alive.Contains(key))
                    {
                        if (dead == null)
                        {
                            dead = new List<IntPtr>();
                        }

                        dead.Add(key);
                    }
                }

                if (dead != null)
                {
                    for (int i = 0; i < dead.Count; i++)
                    {
                        _lastCpu.Remove(dead[i]);
                    }
                }
            }

            if (_boosted)
            {
                EnsureBoost(threads, false);
            }

            rows.Sort(delegate (Row a, Row b)
            {
                if (baseline)
                {
                    return b.Total.CompareTo(a.Total);
                }

                return b.Cores.CompareTo(a.Cores);
            });

            StringBuilder sb = new StringBuilder(2048);
            sb.Append('[').Append(DateTime.Now.ToString("HH:mm:ss", CultureInfo.InvariantCulture)).Append("] ");

            if (baseline)
            {
                sb.Append("BASELINE ");
            }
            else
            {
                sb.Append('t').Append(now.ToString("F0", CultureInfo.InvariantCulture)).Append("s ");
            }

            sb.Append("total=").Append(total.ToString("F2", CultureInfo.InvariantCulture)).Append(" cores");

            if (_boosted)
            {
                sb.Append(" [boosted]");
            }

            sb.Append('\n');

            int shown = 0;
            for (int i = 0; i < rows.Count && shown < TopThreads; i++)
            {
                Row r = rows[i];

                if (!baseline && !r.IsNew && r.Cores < 0.02 && shown > 0)
                {
                    continue;
                }

                sb.Append("  ")
                  .Append(Pad(DisplayName(r.Name), 30))
                  .Append(" qos=0x").Append(r.Qos.ToString("X2", CultureInfo.InvariantCulture))
                  .Append(' ')
                  .Append(r.IsNew ? "   new " : r.Cores.ToString("F2", CultureInfo.InvariantCulture).PadLeft(6))
                  .Append(" cores total=").Append(r.Total.ToString("F1", CultureInfo.InvariantCulture)).Append("s\n");

                shown++;
            }

            LogBlock(sb.ToString());
        }

        private static void ApplyBoost()
        {
            List<ThreadEntry> threads;
            try
            {
                threads = Enumerate();
            }
            catch (Exception e)
            {
                Log("boost enumerate failed: " + e.Message);
                return;
            }

            EnsureBoost(threads, true);
        }

        private static void EnsureBoost(List<ThreadEntry> threads, bool logEmpty)
        {
            HashSet<IntPtr> alive = new HashSet<IntPtr>();
            StringBuilder sb = new StringBuilder();
            int count = 0;

            for (int i = 0; i < threads.Count; i++)
            {
                ThreadEntry t = threads[i];

                if (t.Pthread == IntPtr.Zero)
                {
                    continue;
                }

                alive.Add(t.Pthread);

                if (!IsEmulationThread(t.Name) || t.Qos >= QosUserInteractive || _overrides.ContainsKey(t.Pthread))
                {
                    continue;
                }

                IntPtr handle = _pthreadOverride(t.Pthread, QosUserInteractive, 0);
                if (handle != IntPtr.Zero)
                {
                    _overrides[t.Pthread] = handle;
                    count++;

                    if (sb.Length < 800)
                    {
                        sb.Append(' ').Append(DisplayName(t.Name));
                    }
                }
            }

            if (_overrides.Count > alive.Count)
            {
                List<IntPtr> dead = null;
                foreach (IntPtr key in _overrides.Keys)
                {
                    if (!alive.Contains(key))
                    {
                        if (dead == null)
                        {
                            dead = new List<IntPtr>();
                        }

                        dead.Add(key);
                    }
                }

                if (dead != null)
                {
                    for (int i = 0; i < dead.Count; i++)
                    {
                        _overrides.Remove(dead[i]);
                    }
                }
            }

            if (count > 0 || logEmpty)
            {
                LogBlock("[boost] qos->0x21 applied=" + count + ":" + sb.ToString() + "\n");
            }
        }

        private static bool IsEmulationThread(string name)
        {
            if (string.IsNullOrEmpty(name))
            {
                return false;
            }

            if (name.StartsWith("HLE.", StringComparison.Ordinal))
            {
                return true;
            }

            if (name.StartsWith("GPU.", StringComparison.Ordinal))
            {
                return true;
            }

            return name == "GUI.RenderLoop";
        }

        private static string DisplayName(string name)
        {
            return string.IsNullOrEmpty(name) ? "(unnamed)" : name;
        }

        private static string Pad(string value, int width)
        {
            if (value.Length >= width)
            {
                return value.Substring(0, width);
            }

            return value.PadRight(width);
        }

        private static void Log(string line)
        {
            LogBlock(line + "\n");
        }

        private static void LogBlock(string text)
        {
            try
            {
                lock (_logLock)
                {
                    File.AppendAllText(_logPath, text);
                }
            }
            catch
            {
            }
        }
    }
}
'''


def patch_thread_monitor(root):
    """H（级别 6）：Mach 线程 CPU/QoS 采样 + 发射线程 QoS 提升。"""
    common = os.path.join(root, "Ryujinx.Common")
    if not os.path.isdir(common):
        print("[warn] 没找到 Ryujinx.Common，跳过 threadmon")
        return

    target = os.path.join(common, "ThreadCpuMonitor.cs")
    current = read(target) if os.path.isfile(target) else ""
    if THREADMON_CS.strip() not in current:
        write(target, THREADMON_CS)
        print("[ok] 新增 Ryujinx.Common/ThreadCpuMonitor.cs（每线程 CPU/QoS 采样）")
    else:
        print("[info] ThreadCpuMonitor.cs 已存在，跳过")

    path = os.path.join(root, "Ryujinx.HLE", "HOS", "Kernel", "KernelContext.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 KernelContext.cs，跳过 threadmon 钩子")
        return

    text = read(path)
    if f"{THREADMON_MARK}-hook" in text:
        print("[info] KernelContext.cs 已挂 threadmon 钩子，跳过")
        return

    anchor = "            StartPreemptionThread();\n"
    hook = (
        anchor
        + f"\n            // {THREADMON_MARK}-hook — sample per-thread CPU/QoS, then pin hot threads\n"
        + "            Ryujinx.Common.ThreadCpuMonitor.Start();\n"
    )

    if anchor in text:
        write(path, text.replace(anchor, hook, 1))
        print("[ok] KernelContext.cs: 启动 ThreadCpuMonitor")
    else:
        print("[warn] KernelContext StartPreemptionThread 锚点没匹配上")


M2_MVK_DIAG_MARK = f"{MARK}: mvk-diag"


def patch_mvk_diag(root):
    """记录 MVK 环境变量与最终配置到 app 沙盒 tmp/mvkdiag.txt（幂等）。"""
    path = os.path.join(root, "Ryujinx.Graphics.Vulkan", "MoltenVK", "MVKInitialization.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 MVKInitialization.cs，跳过 MVK 诊断")
        return
    text = read(path)
    if M2_MVK_DIAG_MARK in text:
        print("[info] MVKInitialization.cs 已有 MVK 诊断，跳过")
        return
    anchor = "vkGetMoltenVKConfigurationMVK(nint.Zero, out MVKConfiguration config, configSize);"
    if anchor not in text:
        print("[warn] 没找到 vkGetMoltenVKConfigurationMVK 锚点，跳过 MVK 诊断")
        return
    diag_block = '''
            // __MARK__
            try
            {
                static string Env(string k) => Environment.GetEnvironmentVariable(k) ?? "(unset)";
                string line = "env USE_AB=" + Env("MVK_CONFIG_USE_METAL_ARGUMENT_BUFFERS")
                    + " LOGLVL=" + Env("MVK_CONFIG_LOG_LEVEL")
                    + " FAST_MATH=" + Env("MELONX_METAL_FAST_MATH")
                    + " MAXCB=" + Env("MVK_CONFIG_MAX_ACTIVE_METAL_COMMAND_BUFFERS_PER_QUEUE")
                    + " PREFILL=" + Env("MVK_CONFIG_PREFILL_METAL_COMMAND_BUFFERS")
                    + " PREALLOC=" + Env("MVK_CONFIG_PREALLOCATE_DESCRIPTORS")
                    + " PRESENT_CB=" + Env("MVK_CONFIG_PRESENT_WITH_COMMAND_BUFFER")
                    + " | cfg UseAB=" + config.UseMetalArgumentBuffers
                    + " SyncQ=" + config.SynchronousQueueSubmits
                    + " PresentCB=" + config.PresentWithCommandBuffer
                    + " MaxCB=" + config.MaxActiveMetalCommandBuffersPerQueue
                    + " FastMath=" + config.FastMathEnabled;
                System.IO.File.AppendAllText(System.IO.Path.Combine(System.IO.Path.GetTempPath(), "mvkdiag.txt"), line + "\\n");
            }
            catch { }
'''.replace("__MARK__", M2_MVK_DIAG_MARK)
    text = text.replace(anchor, anchor + "\n" + diag_block, 1)
    write(path, text)
    print("[ok] MVKInitialization.cs: MVK 诊断写沙盒 tmp/mvkdiag.txt")


M2_PERF_MARK = f"{MARK}: frame-profiler"

FRAMEPROFILER_CS = r'''using System;
using System.Diagnostics;
using System.IO;

namespace Ryujinx.Library
{
    /// <summary>
    /// MeloNX-custom: frame-profiler.
    /// Accumulates render-loop phase timings and appends one line per wall second to
    /// Documents/logs/frametime.log, so field runs show where frame time actually goes.
    /// </summary>
    internal static class FrameProfiler
    {
        private const string Marker = "MeloNX-custom: frame-profiler";
        private static readonly object _lock = new object();
        private static readonly Stopwatch _wall = Stopwatch.StartNew();
        private static string _path;
        private static long _lastFlush;
        private static long _loops;
        private static long _fifo;
        private static long _presented;
        private static long _wait;
        private static long _process;
        private static long _present;

        public static void Sample(long t0, long t1, long t2, long t3, bool hadFifo, bool presented)
        {
            _loops++;
            if (hadFifo)
            {
                _fifo++;
            }
            if (presented)
            {
                _presented++;
            }
            _wait += t1 - t0;
            _process += t2 - t1;
            _present += t3 - t2;

            long now = _wall.ElapsedTicks;
            if (now - _lastFlush < Stopwatch.Frequency)
            {
                return;
            }

            double ms = 1000.0 / Stopwatch.Frequency;
            string line = string.Format(
                "{0:HH:mm:ss.fff} {1} wall={2:F0}ms loops={3} fifo={4} presented={5} wait={6:F0}ms process={7:F0}ms present={8:F0}ms",
                DateTime.UtcNow, Marker, (now - _lastFlush) * ms, _loops, _fifo, _presented,
                _wait * ms, _process * ms, _present * ms);

            _lastFlush = now;
            _loops = 0;
            _fifo = 0;
            _presented = 0;
            _wait = 0;
            _process = 0;
            _present = 0;

            try
            {
                if (_path == null)
                {
                    string home = Environment.GetEnvironmentVariable("HOME");
                    _path = string.IsNullOrEmpty(home)
                        ? Path.Combine(Path.GetTempPath(), "frametime.log")
                        : Path.Combine(home, "Documents", "logs", "frametime.log");
                    string dir = Path.GetDirectoryName(_path);
                    if (!string.IsNullOrEmpty(dir))
                    {
                        Directory.CreateDirectory(dir);
                    }
                }
                lock (_lock)
                {
                    File.AppendAllText(_path, line + "\n");
                }
            }
            catch
            {
            }
        }
    }
}
'''

PRESENTPROFILER_CS = r'''using System;
using System.Diagnostics;
using System.IO;

namespace Ryujinx.Graphics.Vulkan
{
    /// <summary>
    /// MeloNX-custom: present-profiler.
    /// Splits Vulkan present into acquire / flush / fence / submit phases and appends one
    /// line per wall second to Documents/logs/presenttime.log.
    /// </summary>
    internal static class PresentProfiler
    {
        private const string Marker = "MeloNX-custom: present-profiler";
        private static readonly object _lock = new object();
        private static readonly Stopwatch _wall = Stopwatch.StartNew();
        private static string _path;
        private static long _lastFlush;
        private static long _frames;
        private static long _acquire;
        private static long _flush;
        private static long _fence;
        private static long _submit;

        public static void Sample(long t0, long t1, long t2, long t3, long t4)
        {
            _frames++;
            _acquire += t1 - t0;
            _flush += t2 - t1;
            _fence += t3 - t2;
            _submit += t4 - t3;

            long now = _wall.ElapsedTicks;
            if (now - _lastFlush < Stopwatch.Frequency)
            {
                return;
            }

            double ms = 1000.0 / Stopwatch.Frequency;
            string line = string.Format(
                "{0:HH:mm:ss.fff} {1} wall={2:F0}ms frames={3} acquire={4:F0}ms flush={5:F0}ms fence={6:F0}ms submit={7:F0}ms",
                DateTime.UtcNow, Marker, (now - _lastFlush) * ms, _frames,
                _acquire * ms, _flush * ms, _fence * ms, _submit * ms);

            _lastFlush = now;
            _frames = 0;
            _acquire = 0;
            _flush = 0;
            _fence = 0;
            _submit = 0;

            try
            {
                if (_path == null)
                {
                    string home = Environment.GetEnvironmentVariable("HOME");
                    _path = string.IsNullOrEmpty(home)
                        ? Path.Combine(Path.GetTempPath(), "presenttime.log")
                        : Path.Combine(home, "Documents", "logs", "presenttime.log");
                    string dir = Path.GetDirectoryName(_path);
                    if (!string.IsNullOrEmpty(dir))
                    {
                        Directory.CreateDirectory(dir);
                    }
                }
                lock (_lock)
                {
                    File.AppendAllText(_path, line + "\n");
                }
            }
            catch
            {
            }
        }
    }
}
'''


def patch_frame_profiler(root):
    """J（级别 7）：渲染主循环/呈现路径分阶段计时，落盘 Documents/logs/*time.log。"""
    lib = os.path.join(root, "Ryujinx.Library")
    vk = os.path.join(root, "Ryujinx.Graphics.Vulkan")
    if not os.path.isdir(lib) or not os.path.isdir(vk):
        print("[warn] 没找到 Ryujinx.Library / Ryujinx.Graphics.Vulkan，跳过帧计时")
        return

    target = os.path.join(lib, "FrameProfiler.cs")
    if "class FrameProfiler" not in (read(target) if os.path.isfile(target) else ""):
        write(target, FRAMEPROFILER_CS)
        print("[ok] 新增 Ryujinx.Library/FrameProfiler.cs（主循环分阶段计时）")
    else:
        print("[info] FrameProfiler.cs 已存在，跳过")

    target = os.path.join(vk, "PresentProfiler.cs")
    if "class PresentProfiler" not in (read(target) if os.path.isfile(target) else ""):
        write(target, PRESENTPROFILER_CS)
        print("[ok] 新增 Ryujinx.Graphics.Vulkan/PresentProfiler.cs（呈现分阶段计时）")
    else:
        print("[info] PresentProfiler.cs 已存在，跳过")

    path = os.path.join(lib, "Window", "WindowBase.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 WindowBase.cs，跳过主循环插桩")
    else:
        text = read(path)
        if "FrameProfiler.Sample" in text:
            print("[info] WindowBase.cs 已插桩，跳过")
        else:
            anchor = (
                "                    if (Device.WaitFifo())\n"
                "                    {\n"
                "                        Device.Statistics.RecordFifoStart();\n"
                "                        Device.ProcessFrame();\n"
                "                        Device.Statistics.RecordFifoEnd();\n"
                "                    }\n"
                "\n"
                "                    if (Device.PresentLoop(SwapBuffers))\n"
            )
            repl = (
                "                    long __meloT0 = Stopwatch.GetTimestamp(); // MeloNX-custom: perf\n"
                "                    bool __meloFifo = Device.WaitFifo(); // MeloNX-custom: perf\n"
                "                    long __meloT1 = Stopwatch.GetTimestamp(); // MeloNX-custom: perf\n"
                "\n"
                "                    if (__meloFifo)\n"
                "                    {\n"
                "                        Device.Statistics.RecordFifoStart();\n"
                "                        Device.ProcessFrame();\n"
                "                        Device.Statistics.RecordFifoEnd();\n"
                "                    }\n"
                "\n"
                "                    long __meloT2 = Stopwatch.GetTimestamp(); // MeloNX-custom: perf\n"
                "                    bool __meloPres = Device.PresentLoop(SwapBuffers); // MeloNX-custom: perf\n"
                "\n"
                "                    if (__meloPres)\n"
            )
            if anchor not in text:
                print("[warn] WindowBase.cs 主循环锚点没匹配上")
            else:
                text = text.replace(anchor, repl, 1)
                stat_anchor = "                    if (_ticks >= _ticksPerFrame)\n"
                stat_repl = (
                    "                    long __meloT3 = Stopwatch.GetTimestamp(); // MeloNX-custom: perf\n"
                    "                    FrameProfiler.Sample(__meloT0, __meloT1, __meloT2, __meloT3, __meloFifo, __meloPres);\n"
                    "\n"
                    + stat_anchor
                )
                if stat_anchor not in text:
                    print("[warn] WindowBase.cs 统计锚点没匹配上，插桩未落全")
                else:
                    text = text.replace(stat_anchor, stat_repl, 1)
                    write(path, text)
                    print("[ok] WindowBase.cs: 主循环分阶段计时")

    path = os.path.join(vk, "Window.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 Vulkan Window.cs，跳过呈现插桩")
        return
    text = read(path)
    if "PresentProfiler.Sample" in text:
        print("[info] Vulkan Window.cs 已插桩，跳过")
        return

    ok = True

    a0 = "            uint nextImage = 0;\n            int semaphoreIndex"
    r0 = (
        "            long __meloP0 = System.Diagnostics.Stopwatch.GetTimestamp(); // MeloNX-custom: perf\n"
        + a0
    )
    if a0 in text:
        text = text.replace(a0, r0, 1)
    else:
        ok = False
        print("[warn] Window.cs acquire 起点锚点没匹配上")

    a1 = (
        "            Image swapchainImage = _swapchainImages[nextImage];\n"
        "\n"
        "            _gd.FlushAllCommands();\n"
    )
    r1 = (
        "            long __meloP1 = System.Diagnostics.Stopwatch.GetTimestamp(); // MeloNX-custom: perf\n"
        "            Image swapchainImage = _swapchainImages[nextImage];\n"
        "\n"
        "            _gd.FlushAllCommands();\n"
        "            long __meloP2 = System.Diagnostics.Stopwatch.GetTimestamp(); // MeloNX-custom: perf\n"
    )
    if a1 in text:
        text = text.replace(a1, r1, 1)
    else:
        ok = False
        print("[warn] Window.cs flush 锚点没匹配上")

    a2 = (
        "                cbs.GetFence().Wait();\n"
        "            }\n"
        "\n"
        "            // TODO: Present queue.\n"
    )
    r2 = (
        "                cbs.GetFence().Wait();\n"
        "            }\n"
        "\n"
        "            long __meloP3 = System.Diagnostics.Stopwatch.GetTimestamp(); // MeloNX-custom: perf\n"
        "\n"
        "            // TODO: Present queue.\n"
    )
    if a2 in text:
        text = text.replace(a2, r2, 1)
    else:
        ok = False
        print("[warn] Window.cs fence 锚点没匹配上")

    a3 = (
        "            lock (_gd.QueueLock)\n"
        "            {\n"
        "                if (metalFxPrepared)\n"
        "                {\n"
        "                    _metalFxScalingFilter.Encode();\n"
        "                }\n"
        "\n"
        "                _gd.SwapchainApi.QueuePresent(_gd.Queue, in presentInfo);\n"
        "            }\n"
        "        }\n"
    )
    r3 = (
        "            lock (_gd.QueueLock)\n"
        "            {\n"
        "                if (metalFxPrepared)\n"
        "                {\n"
        "                    _metalFxScalingFilter.Encode();\n"
        "                }\n"
        "\n"
        "                _gd.SwapchainApi.QueuePresent(_gd.Queue, in presentInfo);\n"
        "            }\n"
        "\n"
        "            PresentProfiler.Sample(__meloP0, __meloP1, __meloP2, __meloP3, System.Diagnostics.Stopwatch.GetTimestamp());\n"
        "        }\n"
    )
    if a3 in text:
        text = text.replace(a3, r3, 1)
    else:
        ok = False
        print("[warn] Window.cs QueuePresent 锚点没匹配上")

    if ok:
        write(path, text)
        print("[ok] Vulkan Window.cs: 呈现分阶段计时")
    else:
        print("[warn] Vulkan Window.cs 插桩不完整，文件保持原样")


M2_PIPE_MARK = f"{MARK}: pipe-profiler"

PROCPROFILER_CS = r'''using System;
using System.Diagnostics;
using System.IO;

namespace Ryujinx.HLE
{
    /// <summary>
    /// MeloNX-custom: proc-profiler.
    /// Breaks ProcessFrame into stages (shader cache queue / pre-frame / GPFIFO dispatch)
    /// and appends one line per wall second to Documents/logs/proctime.log.
    /// </summary>
    internal static class ProcProfiler
    {
        private const string Marker = "MeloNX-custom: proc-profiler";
        private static readonly object _lock = new object();
        private static readonly Stopwatch _wall = Stopwatch.StartNew();
        private static string _path;
        private static long _lastFlush;
        private static long _frames;
        private static long _misc;
        private static long _shader;
        private static long _pre;
        private static long _dispatch;
        private static long _deferred;
        private static long _fetch;
        private static long _process;
        private static long _buffers;
        private static long _words;

        public static void Sample(
            long misc, long shader, long pre, long dispatch,
            long deferred, long fetch, long process, long buffers, long words)
        {
            _frames++;
            _misc += misc;
            _shader += shader;
            _pre += pre;
            _dispatch += dispatch;
            _deferred += deferred;
            _fetch += fetch;
            _process += process;
            _buffers += buffers;
            _words += words;

            long now = _wall.ElapsedTicks;
            if (now - _lastFlush < Stopwatch.Frequency)
            {
                return;
            }

            double ms = 1000.0 / Stopwatch.Frequency;
            string line = string.Format(
                "{0:HH:mm:ss.fff} {1} wall={2:F0}ms frames={3} misc={4:F0}ms shaderQ={5:F0}ms pre={6:F0}ms dispatch={7:F0}ms deferred={8:F0}ms fetch={9:F0}ms process={10:F0}ms buffers={11} kwords={12:F1}",
                DateTime.UtcNow, Marker, (now - _lastFlush) * ms, _frames,
                _misc * ms, _shader * ms, _pre * ms, _dispatch * ms,
                _deferred * ms, _fetch * ms, _process * ms, _buffers, _words / 1000.0);

            line += " thr=" + (System.Threading.Thread.CurrentThread.Name ?? System.Threading.Thread.CurrentThread.ManagedThreadId.ToString());
            line += " " + Ryujinx.Graphics.Gpu.GpuMethodProbe.Take();
            line += " " + Ryujinx.Graphics.Gpu.GpuSyncProbe.Take();
            line += " " + Ryujinx.Graphics.Gpu.GpuDispatchProbe.Take();

            _lastFlush = now;
            _frames = 0;
            _misc = 0;
            _shader = 0;
            _pre = 0;
            _dispatch = 0;
            _deferred = 0;
            _fetch = 0;
            _process = 0;
            _buffers = 0;
            _words = 0;

            try
            {
                if (_path == null)
                {
                    string home = Environment.GetEnvironmentVariable("HOME");
                    _path = string.IsNullOrEmpty(home)
                        ? Path.Combine(Path.GetTempPath(), "proctime.log")
                        : Path.Combine(home, "Documents", "logs", "proctime.log");
                    string dir = Path.GetDirectoryName(_path);
                    if (!string.IsNullOrEmpty(dir))
                    {
                        Directory.CreateDirectory(dir);
                    }
                }
                lock (_lock)
                {
                    File.AppendAllText(_path, line + "\n");
                }
            }
            catch
            {
            }
        }
    }
}
'''

PIPEPROFILER_CS = r'''using System;
using System.Diagnostics;
using System.IO;
using System.Threading;

namespace Ryujinx.Graphics.Vulkan
{
    /// <summary>
    /// MeloNX-custom: pipe-profiler.
    /// Measures command buffer pool pressure (rent waits = GPU back-pressure),
    /// queue submit cost, and draw call volume. Appends one line per wall second
    /// to Documents/logs/pipetime.log.
    /// </summary>
    internal static class PipeProfiler
    {
        private const string Marker = "MeloNX-custom: pipe-profiler";
        private static readonly object _lock = new object();
        private static readonly Stopwatch _wall = Stopwatch.StartNew();
        private static string _path;
        private static long _lastFlush;
        private static long _rents;
        private static long _rentWaits;
        private static long _rentWaitTicks;
        private static long _submits;
        private static long _submitTicks;
        private static long _begins;
        private static long _beginWaitTicks;
        private static long _maxInUse;
        private static long _endCmds;
        private static long _endCmdTicks;
        private static long _fenceWaits;
        private static long _fenceWaitTicks;

        public static void Rent(long waitTicks)
        {
            Interlocked.Increment(ref _rents);

            if (waitTicks > 0)
            {
                Interlocked.Increment(ref _rentWaits);
                Interlocked.Add(ref _rentWaitTicks, waitTicks);
            }

            FlushIfDue();
        }

        public static void Begin(long ticks)
        {
            Interlocked.Increment(ref _begins);
            Interlocked.Add(ref _beginWaitTicks, ticks);
        }

        public static void Submit(long ticks)
        {
            Interlocked.Increment(ref _submits);
            Interlocked.Add(ref _submitTicks, ticks);
        }

        public static void EndCmd(long ticks)
        {
            Interlocked.Increment(ref _endCmds);
            Interlocked.Add(ref _endCmdTicks, ticks);
        }

        public static void FenceWait(long ticks)
        {
            Interlocked.Increment(ref _fenceWaits);
            Interlocked.Add(ref _fenceWaitTicks, ticks);
        }

        public static void Observe(int inUse)
        {
            long current = Interlocked.Read(ref _maxInUse);

            while (inUse > current)
            {
                long previous = Interlocked.CompareExchange(ref _maxInUse, inUse, current);

                if (previous == current)
                {
                    break;
                }

                current = previous;
            }
        }

        private static void FlushIfDue()
        {
            lock (_lock)
            {
                long now = _wall.ElapsedTicks;

                if (now - _lastFlush < Stopwatch.Frequency)
                {
                    return;
                }

                long rents = Interlocked.Exchange(ref _rents, 0);
                long rentWaitTicks = Interlocked.Exchange(ref _rentWaitTicks, 0);
                long rentWaits = Interlocked.Exchange(ref _rentWaits, 0);
                long submits = Interlocked.Exchange(ref _submits, 0);
                long submitTicks = Interlocked.Exchange(ref _submitTicks, 0);
                long begins = Interlocked.Exchange(ref _begins, 0);
                long beginWaitTicks = Interlocked.Exchange(ref _beginWaitTicks, 0);
                long maxInUse = Interlocked.Exchange(ref _maxInUse, 0);
                long endCmds = Interlocked.Exchange(ref _endCmds, 0);
                long endCmdTicks = Interlocked.Exchange(ref _endCmdTicks, 0);
                long fenceWaits = Interlocked.Exchange(ref _fenceWaits, 0);
                long fenceWaitTicks = Interlocked.Exchange(ref _fenceWaitTicks, 0);
                long draws = DrawStats.Take();

                long lastFlush = _lastFlush;
                _lastFlush = now;
                double ms = 1000.0 / Stopwatch.Frequency;

                string line = string.Format(
                    "{0:HH:mm:ss.fff} {1} wall={2:F0}ms rents={3} rentWait={4:F1}ms rentWaits={5} submits={6} submit={7:F1}ms begins={8} beginWait={9:F1}ms maxInUse={10} draws={11}",
                    DateTime.UtcNow, Marker, (now - lastFlush) * ms, rents,
                    rentWaitTicks * ms, rentWaits, submits, submitTicks * ms,
                    begins, beginWaitTicks * ms, maxInUse, draws);

                line += string.Format(" endcb={0:F1}ms/{1} fencewait={2:F1}ms/{3} thr={4}",
                    endCmdTicks * ms, endCmds, fenceWaitTicks * ms, fenceWaits,
                    System.Threading.Thread.CurrentThread.Name ?? System.Threading.Thread.CurrentThread.ManagedThreadId.ToString());

                try
                {
                    if (_path == null)
                    {
                        string home = Environment.GetEnvironmentVariable("HOME");
                        _path = string.IsNullOrEmpty(home)
                            ? Path.Combine(Path.GetTempPath(), "pipetime.log")
                            : Path.Combine(home, "Documents", "logs", "pipetime.log");
                        string dir = Path.GetDirectoryName(_path);
                        if (!string.IsNullOrEmpty(dir))
                        {
                            Directory.CreateDirectory(dir);
                        }
                    }
                    File.AppendAllText(_path, line + "\n");
                }
                catch
                {
                }
            }
        }
    }
}
'''

DRAWSTATS_CS = r'''using System.Threading;

namespace Ryujinx.Graphics.Vulkan
{
    /// <summary>
    /// MeloNX-custom: pipe-profiler draw counter.
    /// </summary>
    internal static class DrawStats
    {
        public static long TotalDraws;

        public static void Increment()
        {
            Interlocked.Increment(ref TotalDraws);
        }

        public static long Take()
        {
            return Interlocked.Exchange(ref TotalDraws, 0);
        }
    }
}
'''


GPU_PROBE_CS = r'''using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Text;

namespace Ryujinx.Graphics.Gpu
{
    /// <summary>
    /// MeloNX-custom: v13 probe. Per-method wall time on the GPFIFO processing thread
    /// (top offenders), plus fast uniform/inline-data copy cost.
    /// </summary>
    public static class GpuMethodProbe
    {
        private const int SlotCount = 0x4000;
        private const int EngineCount = 5;
        private const int TopCount = 8;

        private static readonly long[] Ticks = new long[EngineCount * SlotCount];
        private static readonly int[] Counts = new int[EngineCount * SlotCount];
        private static long _sendTicks;
        private static long _sendCalls;
        private static long _uboAttempts;
        private static long _uboTicks;
        private static long _uboSuccess;
        private static long _i2mAttempts;
        private static long _i2mTicks;
        private static long _i2mSuccess;

        public static void Add(int engine, int offset, long ticks)
        {
            int slot = (engine * SlotCount) + (offset & (SlotCount - 1));
            Ticks[slot] += ticks;
            Counts[slot]++;
            _sendTicks += ticks;
            _sendCalls++;
        }

        public static void FastUbo(long ticks, bool success)
        {
            _uboAttempts++;
            _uboTicks += ticks;
            if (success) _uboSuccess++;
        }

        public static void FastI2m(long ticks, bool success)
        {
            _i2mAttempts++;
            _i2mTicks += ticks;
            if (success) _i2mSuccess++;
        }

        public static string Take()
        {
            double ms = 1000.0 / Stopwatch.Frequency;
            StringBuilder sb = new StringBuilder();
            sb.Append(string.Format("send={0:F0}ms/{1} fastubo={2:F0}ms/{3}ok/{4}try fasti2m={5:F0}ms/{6}ok/{7}try",
                _sendTicks * ms, _sendCalls,
                _uboTicks * ms, _uboSuccess, _uboAttempts,
                _i2mTicks * ms, _i2mSuccess, _i2mAttempts));
            for (int n = 0; n < TopCount; n++)
            {
                long best = 0;
                int bestIndex = -1;
                for (int i = 0; i < Ticks.Length; i++)
                {
                    if (Ticks[i] > best)
                    {
                        best = Ticks[i];
                        bestIndex = i;
                    }
                }
                if (bestIndex < 0) break;
                int engine = bestIndex / SlotCount;
                int offset = bestIndex % SlotCount;
                sb.Append(string.Format(" m{0}:0x{1:X}:{2:F1}ms/{3}", engine, offset, best * ms, Counts[bestIndex]));
                Ticks[bestIndex] = 0;
            }
            _sendTicks = 0;
            _sendCalls = 0;
            _uboAttempts = 0;
            _uboTicks = 0;
            _uboSuccess = 0;
            _i2mAttempts = 0;
            _i2mTicks = 0;
            _i2mSuccess = 0;
            Array.Clear(Ticks, 0, Ticks.Length);
            Array.Clear(Counts, 0, Counts.Length);
            return sb.ToString();
        }
    }

    /// <summary>
    /// MeloNX-custom: v13 probe. Time spent waiting on guest syncpoints
    /// and creating host syncs on the GPFIFO processing thread.
    /// </summary>
    public static class GpuSyncProbe
    {
        private static long _waitTicks;
        private static long _waits;
        private static long _maxWaitTicks;
        private static long _createTicks;
        private static long _creates;

        public static void Wait(long ticks)
        {
            _waitTicks += ticks;
            _waits++;
            if (ticks > _maxWaitTicks) _maxWaitTicks = ticks;
        }

        public static void Create(long ticks)
        {
            _createTicks += ticks;
            _creates++;
        }

        public static string Take()
        {
            double ms = 1000.0 / Stopwatch.Frequency;
            string result = string.Format("syncwait={0:F0}ms/waits={1}/max={2:F1}ms hostsync={3:F1}ms/{4}",
                _waitTicks * ms, _waits, _maxWaitTicks * ms, _createTicks * ms, _creates);
            _waitTicks = 0;
            _waits = 0;
            _maxWaitTicks = 0;
            _createTicks = 0;
            _creates = 0;
            return result;
        }
    }

    /// <summary>
    /// MeloNX-custom: v14 probe. Breaks ComputeClass.SendSignalingPcasB into
    /// prep/qmd/cbuf/shader/tex/sb/align/bind/commit/vk/force stages, counts
    /// unique shader VAs and storage buffers per second. Values are total/max ms.
    /// </summary>
    public static class GpuDispatchProbe
    {
        private const int StageCount = 11;

        private static readonly long[] Ticks = new long[StageCount];
        private static readonly long[] MaxTicks = new long[StageCount];
        private static readonly HashSet<ulong> ShaderVas = new HashSet<ulong>();
        private static long _calls;
        private static long _sbTotal;

        public static void Mark(int stage, ref long last)
        {
            long now = Stopwatch.GetTimestamp();
            long delta = now - last;
            last = now;
            Ticks[stage] += delta;
            if (delta > MaxTicks[stage]) MaxTicks[stage] = delta;
        }

        public static void Done(ulong shaderVa, int sbCount)
        {
            _calls++;
            _sbTotal += sbCount;
            ShaderVas.Add(shaderVa);
        }

        public static string Take()
        {
            double ms = 1000.0 / Stopwatch.Frequency;
            StringBuilder sb = new StringBuilder();
            long total = 0;
            for (int i = 0; i < StageCount; i++) total += Ticks[i];
            sb.Append(string.Format("disp={0:F1}ms/{1} sva={2}/{1} sbn={3:F1}",
                total * ms, _calls, ShaderVas.Count, _calls == 0 ? 0.0 : (double)_sbTotal / _calls));
            string[] names = { "prep", "qmd", "cbuf", "shader", "tex", "sb", "align", "bind", "commit", "vk", "force" };
            for (int i = 0; i < StageCount; i++)
            {
                sb.Append(string.Format(" {0}={1:F1}/{2:F1}", names[i], Ticks[i] * ms, MaxTicks[i] * ms));
            }
            Array.Clear(Ticks, 0, Ticks.Length);
            Array.Clear(MaxTicks, 0, MaxTicks.Length);
            ShaderVas.Clear();
            _calls = 0;
            _sbTotal = 0;
            return sb.ToString();
        }
    }
}
'''

DRAWPROFILER_CS = r"""using System;
using System.Diagnostics;
using System.IO;
using System.Threading;

namespace Ryujinx.Graphics.Vulkan
{
    /// <summary>
    /// MeloNX-custom: draw-profiler (v9).
    /// Splits per-draw time into prep (state setup) vs vk (command recording),
    /// counts command-buffer flushes and GPFIFO words. Appends one line per wall
    /// second to Documents/logs/drawtime.log.
    /// </summary>
    internal static class DrawProfiler
    {
        private const string Marker = "MeloNX-custom: draw-profiler";
        private static readonly object _lock = new object();
        private static readonly Stopwatch _wall = Stopwatch.StartNew();
        private static string _path;
        private static long _lastFlush;
        private static long _draws;
        private static long _drawTicks;
        private static long _vkTicks;
        private static long _flushes;
        private static long _flushTicks;

        public static void RecordDraw(long ticks)
        {
            Interlocked.Increment(ref _draws);
            Interlocked.Add(ref _drawTicks, ticks);
            FlushIfDue();
        }

        public static void RecordVk(long ticks)
        {
            Interlocked.Add(ref _vkTicks, ticks);
        }

        public static void RecordFlush(long ticks)
        {
            Interlocked.Increment(ref _flushes);
            Interlocked.Add(ref _flushTicks, ticks);
            FlushIfDue();
        }

        private static void FlushIfDue()
        {
            lock (_lock)
            {
                long now = _wall.ElapsedTicks;

                if (now - _lastFlush < Stopwatch.Frequency)
                {
                    return;
                }

                long draws = Interlocked.Exchange(ref _draws, 0);
                long drawTicks = Interlocked.Exchange(ref _drawTicks, 0);
                long vkTicks = Interlocked.Exchange(ref _vkTicks, 0);
                long flushes = Interlocked.Exchange(ref _flushes, 0);
                long flushTicks = Interlocked.Exchange(ref _flushTicks, 0);

                long lastFlush = _lastFlush;
                _lastFlush = now;
                double ms = 1000.0 / Stopwatch.Frequency;

                string line = string.Format(
                    "{0:HH:mm:ss.fff} {1} wall={2:F0}ms draws={3} draw={4:F0}ms vk={5:F0}ms prep={6:F0}ms flushes={7} flush={8:F0}ms",
                    DateTime.UtcNow, Marker, (now - lastFlush) * ms, draws,
                    drawTicks * ms, vkTicks * ms, (drawTicks - vkTicks) * ms,
                    flushes, flushTicks * ms);

                try
                {
                    if (_path == null)
                    {
                        string home = Environment.GetEnvironmentVariable("HOME");
                        _path = string.IsNullOrEmpty(home)
                            ? Path.Combine(Path.GetTempPath(), "drawtime.log")
                            : Path.Combine(home, "Documents", "logs", "drawtime.log");
                        string dir = Path.GetDirectoryName(_path);
                        if (!string.IsNullOrEmpty(dir))
                        {
                            Directory.CreateDirectory(dir);
                        }
                    }
                    File.AppendAllText(_path, line + "\n");
                }
                catch
                {
                }
            }
        }
    }
}
"""

FLUSHPARTS_CS = r"""using System;
using System.Diagnostics;
using System.IO;
using System.Threading;

namespace Ryujinx.Graphics.Vulkan
{
    /// <summary>
    /// MeloNX-custom: flush-parts (v11).
    /// Breaks FlushCommandsImpl cost into endpass / submit / tail / other,
    /// one line per wall second to Documents/logs/flushparts.log.
    /// </summary>
    internal static class FlushPartsProfiler
    {
        private const string Marker = "MeloNX-custom: flush-parts";
        private static readonly object _lock = new object();
        private static readonly Stopwatch _wall = Stopwatch.StartNew();
        private static string _path;
        private static long _lastFlush;
        private static long _count;
        private static long _totalTicks;
        private static long _endPassTicks;
        private static long _submitTicks;
        private static long _tailTicks;
        private static readonly long[] _causes = new long[8];

        public static void Cause(int id)
        {
            Interlocked.Increment(ref _causes[id]);
        }

        public static void Record(long total, long endPass, long submit, long tail)
        {
            Interlocked.Increment(ref _count);
            Interlocked.Add(ref _totalTicks, total);
            Interlocked.Add(ref _endPassTicks, endPass);
            Interlocked.Add(ref _submitTicks, submit);
            Interlocked.Add(ref _tailTicks, tail);
            FlushIfDue();
        }

        private static void FlushIfDue()
        {
            lock (_lock)
            {
                long now = _wall.ElapsedTicks;

                if (now - _lastFlush < Stopwatch.Frequency)
                {
                    return;
                }

                long count = Interlocked.Exchange(ref _count, 0);
                long total = Interlocked.Exchange(ref _totalTicks, 0);
                long endPass = Interlocked.Exchange(ref _endPassTicks, 0);
                long submit = Interlocked.Exchange(ref _submitTicks, 0);
                long tail = Interlocked.Exchange(ref _tailTicks, 0);
                long c1 = Interlocked.Exchange(ref _causes[1], 0);
                long c2 = Interlocked.Exchange(ref _causes[2], 0);
                long c3 = Interlocked.Exchange(ref _causes[3], 0);
                long c4 = Interlocked.Exchange(ref _causes[4], 0);
                long c5 = Interlocked.Exchange(ref _causes[5], 0);

                long lastFlush = _lastFlush;
                _lastFlush = now;
                double ms = 1000.0 / Stopwatch.Frequency;
                long other = total - endPass - submit - tail;

                string line = string.Format(
                    "{0:HH:mm:ss.fff} {1} wall={2:F0}ms flushes={3} total={4:F0}ms endpass={5:F0}ms submit={6:F0}ms tail={7:F0}ms other={8:F0}ms",
                    DateTime.UtcNow, Marker, (now - lastFlush) * ms, count,
                    total * ms, endPass * ms, submit * ms, tail * ms, other * ms);

                line += string.Format(" causes={0}/{1}/{2}/{3}/{4} thr={5}", c1, c2, c3, c4, c5,
                    System.Threading.Thread.CurrentThread.Name ?? System.Threading.Thread.CurrentThread.ManagedThreadId.ToString());

                try
                {
                    if (_path == null)
                    {
                        string home = Environment.GetEnvironmentVariable("HOME");
                        _path = string.IsNullOrEmpty(home)
                            ? Path.Combine(Path.GetTempPath(), "flushparts.log")
                            : Path.Combine(home, "Documents", "logs", "flushparts.log");
                        string dir = Path.GetDirectoryName(_path);
                        if (!string.IsNullOrEmpty(dir))
                        {
                            Directory.CreateDirectory(dir);
                        }
                    }
                    File.AppendAllText(_path, line + "\n");
                }
                catch
                {
                }
            }
        }
    }
}
"""

def patch_pipeline_profiler(root):
    """K（级别 8）：ProcessFrame / GPFIFO / 命令缓冲池 / draw 数量细分计时（测量版 v7）。"""
    hle = os.path.join(root, "Ryujinx.HLE")
    gpfifo = os.path.join(root, "Ryujinx.Graphics.Gpu", "Engine", "GPFifo", "GPFifoDevice.cs")
    vk = os.path.join(root, "Ryujinx.Graphics.Vulkan")

    if os.path.isdir(hle):
        target = os.path.join(hle, "ProcProfiler.cs")
        if "class ProcProfiler" not in (read(target) if os.path.isfile(target) else ""):
            write(target, PROCPROFILER_CS)
            print("[ok] 新增 Ryujinx.HLE/ProcProfiler.cs（ProcessFrame 分阶段计时）")
        else:
            print("[info] ProcProfiler.cs 已存在，跳过")
    else:
        print("[warn] 没找到 Ryujinx.HLE，跳过 proc-profiler")

    if os.path.isdir(vk):
        target = os.path.join(vk, "PipeProfiler.cs")
        if "class PipeProfiler" not in (read(target) if os.path.isfile(target) else ""):
            write(target, PIPEPROFILER_CS)
            print("[ok] 新增 Ryujinx.Graphics.Vulkan/PipeProfiler.cs（命令池/提交/draw 计时）")
        else:
            print("[info] PipeProfiler.cs 已存在，跳过")

        target = os.path.join(vk, "DrawStats.cs")
        if "class DrawStats" not in (read(target) if os.path.isfile(target) else ""):
            write(target, DRAWSTATS_CS)
            print("[ok] 新增 Ryujinx.Graphics.Vulkan/DrawStats.cs（draw 计数）")
        else:
            print("[info] DrawStats.cs 已存在，跳过")

    path = os.path.join(hle, "Switch.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 Switch.cs，跳过 ProcessFrame 插桩")
    else:
        text = read(path)
        if "class Switch" not in text:
            print("[warn] Switch.cs 内容不对（没有 class Switch），跳过 ProcessFrame 插桩")
        elif "ProcProfiler.Sample" in text:
            print("[info] Switch.ProcessFrame 已插桩，跳过")
        else:
            old = (
                "        public void ProcessFrame()\n"
                "        {\n"
                "            MemoryPressureLevel pressure = MemoryPressureMonitor.ConsumePendingLevel();\n"
                "\n"
                "            if (pressure != MemoryPressureLevel.Normal)\n"
                "            {\n"
                "                Gpu.TrimCaches(pressure);\n"
                "            }\n"
                "\n"
                "            Gpu.ProcessShaderCacheQueue();\n"
                "            Gpu.Renderer.PreFrame();\n"
                "            Gpu.GPFifo.DispatchCalls();\n"
                "        }\n"
            )
            new = (
                "        public void ProcessFrame()\n"
                "        {\n"
                f"            // {M2_PIPE_MARK}\n"
                "            long __meloT0 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            MemoryPressureLevel pressure = MemoryPressureMonitor.ConsumePendingLevel();\n"
                "\n"
                "            if (pressure != MemoryPressureLevel.Normal)\n"
                "            {\n"
                "                Gpu.TrimCaches(pressure);\n"
                "            }\n"
                "\n"
                "            long __meloT1 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            Gpu.ProcessShaderCacheQueue();\n"
                "            long __meloT2 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            Gpu.Renderer.PreFrame();\n"
                "            long __meloT3 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            Gpu.GPFifo.DispatchCalls();\n"
                "            long __meloT4 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            ProcProfiler.Sample(\n"
                "                __meloT1 - __meloT0, __meloT2 - __meloT1, __meloT3 - __meloT2, __meloT4 - __meloT3,\n"
                "                Gpu.GPFifo.LastDispatchDeferredTicks, Gpu.GPFifo.LastDispatchFetchTicks,\n"
                "                Gpu.GPFifo.LastDispatchProcessTicks, Gpu.GPFifo.LastDispatchBuffers,\n"
                "                Gpu.GPFifo.LastDispatchWords);\n"
                "        }\n"
            )
            if old in text:
                write(path, text.replace(old, new, 1))
                print("[ok] Switch.ProcessFrame: 分阶段计时（misc/shaderQ/pre/dispatch）")
            else:
                print("[warn] Switch.ProcessFrame 锚点没匹配上")

    if not os.path.isfile(gpfifo):
        print("[warn] 没找到 GPFifoDevice.cs，跳过 dispatch 插桩")
    else:
        text = read(gpfifo)
        if "class GPFifoDevice" not in text:
            print("[warn] GPFifoDevice.cs 内容不对（没有 class GPFifoDevice），跳过 dispatch 插桩")
        elif "LastDispatchDeferredTicks" in text:
            print("[info] GPFifoDevice 已插桩，跳过")
        else:
            prop_anchor = "        private bool _interrupt;\n        private int _flushSkips;\n"
            props = (
                "        private bool _interrupt;\n        private int _flushSkips;\n\n"
                f"        // {M2_PIPE_MARK}\n"
                "        public long LastDispatchDeferredTicks { get; private set; }\n"
                "        public long LastDispatchFetchTicks { get; private set; }\n"
                "        public long LastDispatchProcessTicks { get; private set; }\n"
                "        public long LastDispatchBuffers { get; private set; }\n"
                "        public long LastDispatchWords { get; private set; }\n"
            )
            if prop_anchor in text:
                text = text.replace(prop_anchor, props, 1)
            else:
                print("[warn] GPFifoDevice 属性锚点没匹配上")
            old = (
                "        public void DispatchCalls()\n"
                "        {\n"
                "            // Use this opportunity to also dispose any pending channels that were closed.\n"
                "            _context.RunDeferredActions();\n"
                "\n"
                "            // Process command buffers.\n"
                "            while (_ibEnable && !_interrupt && _commandBufferQueue.TryDequeue(out CommandBuffer entry))\n"
                "            {\n"
                "                bool flushCommandBuffer = true;\n"
                "\n"
                "                if (_flushSkips != 0)\n"
                "                {\n"
                "                    _flushSkips--;\n"
                "                    flushCommandBuffer = false;\n"
                "                }\n"
                "\n"
                "                ReadOnlySpan<int> words = entry.Fetch(entry.Processor.MemoryManager, flushCommandBuffer);\n"
                "\n"
                "                // If we are changing the current channel,\n"
                "                // we need to force all the host state to be updated.\n"
                "                if (_prevChannelProcessor != entry.Processor)\n"
                "                {\n"
                "                    _prevChannelProcessor = entry.Processor;\n"
                "                    entry.Processor.ForceAllDirty();\n"
                "                }\n"
                "\n"
                "                entry.Processor.Process(entry.EntryAddress, words);\n"
                "            }\n"
                "\n"
                "            _interrupt = false;\n"
                "        }\n"
            )
            new = (
                "        public void DispatchCalls()\n"
                "        {\n"
                f"            // {M2_PIPE_MARK}\n"
                "            long __meloD0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            // Use this opportunity to also dispose any pending channels that were closed.\n"
                "            _context.RunDeferredActions();\n"
                "            long __meloD1 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "\n"
                "            long __meloFetch = 0, __meloProcess = 0, __meloWords = 0, __meloBuffers = 0;\n"
                "\n"
                "            // Process command buffers.\n"
                "            while (_ibEnable && !_interrupt && _commandBufferQueue.TryDequeue(out CommandBuffer entry))\n"
                "            {\n"
                "                bool flushCommandBuffer = true;\n"
                "\n"
                "                if (_flushSkips != 0)\n"
                "                {\n"
                "                    _flushSkips--;\n"
                "                    flushCommandBuffer = false;\n"
                "                }\n"
                "\n"
                "                long __meloF0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                ReadOnlySpan<int> words = entry.Fetch(entry.Processor.MemoryManager, flushCommandBuffer);\n"
                "                long __meloF1 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "\n"
                "                // If we are changing the current channel,\n"
                "                // we need to force all the host state to be updated.\n"
                "                if (_prevChannelProcessor != entry.Processor)\n"
                "                {\n"
                "                    _prevChannelProcessor = entry.Processor;\n"
                "                    entry.Processor.ForceAllDirty();\n"
                "                }\n"
                "\n"
                "                entry.Processor.Process(entry.EntryAddress, words);\n"
                "                long __meloF2 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "\n"
                "                __meloFetch += __meloF1 - __meloF0;\n"
                "                __meloProcess += __meloF2 - __meloF1;\n"
                "                __meloWords += words.Length;\n"
                "                __meloBuffers++;\n"
                "            }\n"
                "\n"
                "            _interrupt = false;\n"
                "            LastDispatchDeferredTicks = __meloD1 - __meloD0;\n"
                "            LastDispatchFetchTicks = __meloFetch;\n"
                "            LastDispatchProcessTicks = __meloProcess;\n"
                "            LastDispatchBuffers = __meloBuffers;\n"
                "            LastDispatchWords = __meloWords;\n"
                "        }\n"
            )
            if old in text:
                write(gpfifo, text.replace(old, new, 1))
                print("[ok] GPFifoDevice.DispatchCalls: deferred/fetch/process/buffers/words 计时")
            else:
                print("[warn] GPFifoDevice.DispatchCalls 锚点没匹配上")

    path = os.path.join(vk, "CommandBufferPool.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 CommandBufferPool.cs，跳过命令池插桩")
    else:
        text = read(path)
        if "PipeProfiler.Rent" in text:
            print("[info] CommandBufferPool 已插桩，跳过")
        else:
            old = (
                "        public CommandBufferScoped Rent()\n"
                "        {\n"
                "            lock (_commandBuffers)\n"
                "            {\n"
                "                int cursor = FreeConsumed(_inUseCount + _queuedCount == _totalCommandBuffers);\n"
            )
            new = (
                "        public CommandBufferScoped Rent()\n"
                "        {\n"
                f"            // {M2_PIPE_MARK}\n"
                "            long __meloR0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            lock (_commandBuffers)\n"
                "            {\n"
                "                int cursor = FreeConsumed(_inUseCount + _queuedCount == _totalCommandBuffers);\n"
                "                long __meloR1 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                PipeProfiler.Rent(__meloR1 - __meloR0);\n"
                "                PipeProfiler.Observe(_inUseCount + _queuedCount);\n"
            )
            if old in text:
                text = text.replace(old, new, 1)
            else:
                print("[warn] CommandBufferPool.Rent 锚点没匹配上")
            old2 = (
                "                        lock (_queueLock)\n"
                "                        {\n"
                "                            _api.QueueSubmit(_queue, 1, in sInfo, entry.Fence.GetUnsafe()).ThrowOnError();\n"
                "                        }\n"
            )
            new2 = (
                "                        lock (_queueLock)\n"
                "                        {\n"
                "                            long __meloS0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                            _api.QueueSubmit(_queue, 1, in sInfo, entry.Fence.GetUnsafe()).ThrowOnError();\n"
                "                            PipeProfiler.Submit(System.Diagnostics.Stopwatch.GetTimestamp() - __meloS0);\n"
                "                        }\n"
            )
            if old2 in text:
                text = text.replace(old2, new2, 1)
            else:
                print("[warn] CommandBufferPool.Return 提交锚点没匹配上")
            old3 = (
                "                        _api.BeginCommandBuffer(entry.CommandBuffer, in commandBufferBeginInfo).ThrowOnError();\n"
                "\n"
                "                        return new CommandBufferScoped(this, entry.CommandBuffer, cursor);\n"
            )
            new3 = (
                "                        long __meloB0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                        _api.BeginCommandBuffer(entry.CommandBuffer, in commandBufferBeginInfo).ThrowOnError();\n"
                "                        PipeProfiler.Begin(System.Diagnostics.Stopwatch.GetTimestamp() - __meloB0);\n"
                "\n"
                "                        return new CommandBufferScoped(this, entry.CommandBuffer, cursor);\n"
            )
            if old3 in text:
                text = text.replace(old3, new3, 1)
            else:
                print("[warn] CommandBufferPool.Rent BeginCommandBuffer 锚点没匹配上")
            write(path, text)
            print("[ok] CommandBufferPool: rent 等待/begin/提交计时")

    path = os.path.join(vk, "PipelineBase.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 PipelineBase.cs，跳过 draw 计数")
    else:
        text = read(path)
        if "DrawStats.Increment" in text:
            print("[info] PipelineBase 已插桩，跳过")
        else:
            count = text.count("DrawCount++;")
            text = text.replace("DrawCount++;", "DrawCount++; DrawStats.Increment();")
            write(path, text)
            print(f"[ok] PipelineBase: draw 计数（{count} 处）")


def patch_draw_profiler(root):
    """M（级别 10）：draw 内部细分计时（v9）——prep/vk/flush/sends/words 每秒总账。"""
    vk = os.path.join(root, "Ryujinx.Graphics.Vulkan")
    gpu = os.path.join(root, "Ryujinx.Graphics.Gpu", "Engine", "GPFifo")

    if os.path.isdir(vk):
        target = os.path.join(vk, "DrawProfiler.cs")
        if "class DrawProfiler" not in (read(target) if os.path.isfile(target) else ""):
            write(target, DRAWPROFILER_CS)
            print("[ok] 新增 Ryujinx.Graphics.Vulkan/DrawProfiler.cs（draw/vk/flush 计时）")
        else:
            print("[info] DrawProfiler.cs 已存在，跳过")
    else:
        print("[warn] 没找到 Ryujinx.Graphics.Vulkan，跳过 draw-profiler")
        return

    # ---- PipelineBase.cs：6 个 Draw 入口包 try/finally + vkCmd 调用计时 ----
    path = os.path.join(vk, "PipelineBase.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 PipelineBase.cs，跳过 draw 插桩")
    else:
        text = read(path)
        if "DrawProfiler.RecordDraw" in text:
            print("[info] PipelineBase 已插桩，跳过")
        else:
            ok = 0

            # 函数签名锚点（唯一）
            for sig in [
                "        public void Draw(int vertexCount, int instanceCount, int firstVertex, int firstInstance)\n        {\n",
                "        public void DrawIndexed(int indexCount, int instanceCount, int firstIndex, int firstVertex, int firstInstance)\n        {\n",
                "        public void DrawIndexedIndirect(BufferRange indirectBuffer)\n        {\n",
                "        public void DrawIndexedIndirectCount(BufferRange indirectBuffer, BufferRange parameterBuffer, int maxDrawCount, int stride)\n        {\n",
                "        public void DrawIndirect(BufferRange indirectBuffer)\n        {\n",
                "        public void DrawIndirectCount(BufferRange indirectBuffer, BufferRange parameterBuffer, int maxDrawCount, int stride)\n        {\n",
            ]:
                new_sig = sig + "            long __melDT0 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n            try\n            {\n"
                if sig in text:
                    text = text.replace(sig, new_sig, 1)
                    ok += 1
                else:
                    print(f"[warn] Draw 入口锚点没匹配上: {sig.split(chr(10))[0].strip()[:60]}")

            # 函数体结束锚点：这 6 个函数都以 vkCmd 调用 + ";\n        }\n" 收尾。
            # 在每个 "Gd.Api.Cmd" 调用行外包计时（简单 replace 整行不可靠），
            # 改为：给每个 vk 调用前抓时间戳、后累加 —— 用逐行处理。
            lines = text.split("\n")
            out = []
            i = 0
            vk_wrapped = 0
            while i < len(lines):
                line = lines[i]
                stripped = line.strip()
                # 单行 vkCmd 调用（以 ; 结尾）
                if (stripped.startswith("Gd.Api.Cmd") or stripped.startswith("Gd.DrawIndirectCountApi.Cmd")) and stripped.endswith(";"):
                    indent = line[: len(line) - len(line.lstrip())]
                    var = f"__melVK{vk_wrapped}"
                    out.append(indent + f"long {var} = global::System.Diagnostics.Stopwatch.GetTimestamp();")
                    out.append(line)
                    out.append(indent + f"DrawProfiler.RecordVk(global::System.Diagnostics.Stopwatch.GetTimestamp() - {var});")
                    vk_wrapped += 1
                else:
                    out.append(line)
                i += 1
            text = "\n".join(out)

            # 收尾：6 个函数的结束 "        }\n" 不好逐个定位；
            # 用 finally 兜底：把刚才 try 后的函数体尾部补 finally。
            # 处理方式：对每个插入过 try 的函数，找到它的 vkCmd 计时行之后第一个 8 空格缩进的 "        }"，
            # 在其前插入 finally 块。逐行扫描状态机实现。
            lines = text.split("\n")
            out = []
            i = 0
            finally_added = 0
            in_draw_fn = 0  # 未闭合的 try 数
            while i < len(lines):
                line = lines[i]
                if "long __melDT0 = global::System.Diagnostics.Stopwatch.GetTimestamp();" in line:
                    in_draw_fn += 1
                    out.append(line)
                elif in_draw_fn > 0 and line == "        }":
                    # 这是函数级结束（8 空格 + }）
                    out.append("            }")
                    out.append("            finally")
                    out.append("            {")
                    out.append("                DrawProfiler.RecordDraw(global::System.Diagnostics.Stopwatch.GetTimestamp() - __melDT0);")
                    out.append("            }")
                    out.append(line)
                    in_draw_fn -= 1
                    finally_added += 1
                else:
                    out.append(line)
                i += 1
            text = "\n".join(out)

            write(path, text)
            print(f"[ok] PipelineBase: {ok}/6 draw 入口 try/finally, {vk_wrapped} 个 vkCmd 计时, {finally_added} 个 finally")

    # ---- PipelineFull.cs：FlushCommandsImpl 计时 ----
    path = os.path.join(vk, "PipelineFull.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 PipelineFull.cs，跳过 flush 插桩")
    else:
        text = read(path)
        if "DrawProfiler.RecordFlush" in text:
            print("[info] PipelineFull 已插桩，跳过")
        else:
            old = (
                "        public void FlushCommandsImpl()\n"
                "        {\n"
                "            AutoFlush.RegisterFlush(DrawCount);\n"
                "            EndRenderPass();\n"
            )
            new = (
                "        public void FlushCommandsImpl()\n"
                "        {\n"
                "            // MeloNX-custom: draw-profiler\n"
                "            long __melFL0 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            try\n"
                "            {\n"
                "            AutoFlush.RegisterFlush(DrawCount);\n"
                "            EndRenderPass();\n"
            )
            if old in text:
                text = text.replace(old, new, 1)
                # 对应收尾：Restore(); 之后的函数结束 } 前插 finally
                old2 = (
                    "            Gd.ResetCounterPool();\n"
                    "\n"
                    "            Restore();\n"
                    "        }\n"
                )
                new2 = (
                    "            Gd.ResetCounterPool();\n"
                    "\n"
                    "            Restore();\n"
                    "            }\n"
                    "            finally\n"
                    "            {\n"
                    "                DrawProfiler.RecordFlush(global::System.Diagnostics.Stopwatch.GetTimestamp() - __melFL0);\n"
                    "            }\n"
                    "        }\n"
                )
                if old2 in text:
                    text = text.replace(old2, new2, 1)
                    write(path, text)
                    print("[ok] PipelineFull.FlushCommandsImpl: flush 计时")
                else:
                    print("[warn] FlushCommandsImpl 收尾锚点没匹配上（try 已插入但 finally 没补上，需人工检查）")
                    write(path, text)
            else:
                print("[warn] FlushCommandsImpl 锚点没匹配上")

    # GPFifoProcessor（Gpu 层）不引用 Graphics.Vulkan，Send 计数已砍掉——
    # words 数量已有 proctime.log 的 kwords 覆盖，避免跨层依赖。


def patch_autoflush_tuning(root):
    """N（级别 11）：AutoFlushCounter 阈值放大 4 倍（v10）——TBDR 上减少 render pass 边界。"""
    vk = os.path.join(root, "Ryujinx.Graphics.Vulkan")
    path = os.path.join(vk, "AutoFlushCounter.cs")

    if not os.path.isfile(path):
        print("[warn] 没找到 AutoFlushCounter.cs，跳过 autoflush 调参")
        return

    text = read(path)
    if "MeloNX-custom: autoflush-tuning" in text:
        print("[info] AutoFlushCounter 已调参，跳过")
        return

    ok = 0
    subs = [
        ("        private readonly static long _drawFlushTimer = Stopwatch.Frequency / 666; // (1.5ms)\n",
         "        // MeloNX-custom: autoflush-tuning\n        private readonly static long _drawFlushTimer = Stopwatch.Frequency / 166; // (6ms)\n"),
        ("        private readonly static long _framebufferFlushTimer = Stopwatch.Frequency / 1000; // (1ms)\n",
         "        // MeloNX-custom: autoflush-tuning\n        private readonly static long _framebufferFlushTimer = Stopwatch.Frequency / 250; // (4ms)\n"),
        ("        private const int MinDrawCountForFlush = 10;\n",
         "        // MeloNX-custom: autoflush-tuning\n        private const int MinDrawCountForFlush = 40;\n"),
    ]
    for old, new in subs:
        if old in text:
            text = text.replace(old, new, 1)
            ok += 1
        else:
            print(f"[warn] autoflush 锚点没匹配上: {old.strip()[:60]}")

    write(path, text)
    print(f"[ok] AutoFlushCounter: {ok}/3 阈值放大（draw 1.5->6ms, fb 1->4ms, minDraw 10->40）")


def patch_autoflush_tuning_v11(root):
    """O（级别 12）：AutoFlush 阈值再放大到 50ms/30ms/400（v11）——flush 415/s -> ~50/s。"""
    vk = os.path.join(root, "Ryujinx.Graphics.Vulkan")
    path = os.path.join(vk, "AutoFlushCounter.cs")

    if not os.path.isfile(path):
        print("[warn] 没找到 AutoFlushCounter.cs，跳过 v11 autoflush 调参")
        return

    text = read(path)
    if "MeloNX-custom: autoflush-v11" in text:
        print("[info] AutoFlushCounter 已是 v11 阈值，跳过")
        return

    ok = 0
    subs = [
        ("        private readonly static long _drawFlushTimer = Stopwatch.Frequency / 166; // (6ms)\n",
         "        // MeloNX-custom: autoflush-v11\n        private readonly static long _drawFlushTimer = Stopwatch.Frequency / 20; // (50ms)\n"),
        ("        private readonly static long _framebufferFlushTimer = Stopwatch.Frequency / 250; // (4ms)\n",
         "        // MeloNX-custom: autoflush-v11\n        private readonly static long _framebufferFlushTimer = Stopwatch.Frequency / 33; // (30ms)\n"),
        ("        private const int MinDrawCountForFlush = 40;\n",
         "        // MeloNX-custom: autoflush-v11\n        private const int MinDrawCountForFlush = 400;\n"),
    ]
    for old, new in subs:
        if old in text:
            text = text.replace(old, new, 1)
            ok += 1
        else:
            print(f"[warn] v11 autoflush 锚点没匹配上: {old.strip()[:60]}")

    write(path, text)
    print(f"[ok] AutoFlushCounter v11: {ok}/3 阈值（draw 6->50ms, fb 4->30ms, minDraw 40->400）")


def patch_flush_parts(root):
    """P（级别 12）：FlushCommandsImpl 分段计时（v11）——endpass/submit/tail/other 每秒总账。"""
    vk = os.path.join(root, "Ryujinx.Graphics.Vulkan")

    if not os.path.isdir(vk):
        print("[warn] 没找到 Ryujinx.Graphics.Vulkan，跳过 flush-parts")
        return

    target = os.path.join(vk, "FlushPartsProfiler.cs")
    if "class FlushPartsProfiler" not in (read(target) if os.path.isfile(target) else ""):
        write(target, FLUSHPARTS_CS)
        print("[ok] 新增 Ryujinx.Graphics.Vulkan/FlushPartsProfiler.cs（flush 分段计时）")
    else:
        print("[info] FlushPartsProfiler.cs 已存在，跳过")

    path = os.path.join(vk, "PipelineFull.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 PipelineFull.cs，跳过 flush 分段插桩")
        return

    text = read(path)
    if "MeloNX-custom: flush-parts" in text:
        print("[info] FlushCommandsImpl 已分段插桩，跳过")
        return

    if "DrawProfiler.RecordFlush" not in text:
        print("[warn] PipelineFull 还没有 draw-profiler 插桩，flush 分段插桩跳过（级别 12 应先跑级别 10）")
        return

    ok = 0

    old1 = (
        "            AutoFlush.RegisterFlush(DrawCount);\n"
        "            EndRenderPass();\n"
    )
    new1 = (
        "            // MeloNX-custom: flush-parts\n"
        "            AutoFlush.RegisterFlush(DrawCount);\n"
        "            EndRenderPass();\n"
        "            long __melFP1 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
    )
    if old1 in text:
        text = text.replace(old1, new1, 1)
        ok += 1
    else:
        print("[warn] flush-parts 锚点1（EndRenderPass）没匹配上")

    old2 = (
        "            Gd.Barriers.Flush(Cbs, false, null, null);\n"
        "            CommandBuffer = (Cbs = Gd.CommandBufferPool.ReturnAndRent(Cbs)).CommandBuffer;\n"
        "            Gd.RegisterFlush();\n"
    )
    new2 = (
        "            Gd.Barriers.Flush(Cbs, false, null, null);\n"
        "            long __melFP2 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
        "            CommandBuffer = (Cbs = Gd.CommandBufferPool.ReturnAndRent(Cbs)).CommandBuffer;\n"
        "            long __melFP3 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
        "            Gd.RegisterFlush();\n"
    )
    if old2 in text:
        text = text.replace(old2, new2, 1)
        ok += 1
    else:
        print("[warn] flush-parts 锚点2（Barriers/ReturnAndRent）没匹配上")

    old3 = (
        "            Restore();\n"
        "            }\n"
        "            finally\n"
    )
    new3 = (
        "            Restore();\n"
        "            long __melFP4 = global::System.Diagnostics.Stopwatch.GetTimestamp();\n"
        "            FlushPartsProfiler.Record(\n"
        "                __melFP4 - __melFL0, __melFP1 - __melFL0, __melFP3 - __melFP2, __melFP4 - __melFP3);\n"
        "            }\n"
        "            finally\n"
    )
    if old3 in text:
        text = text.replace(old3, new3, 1)
        ok += 1
    else:
        print("[warn] flush-parts 锚点3（Restore/finally）没匹配上")

    write(path, text)
    print(f"[ok] PipelineFull.FlushCommandsImpl: {ok}/3 段计时（endpass/submit/tail）")


def patch_command_pool_depth(root):
    """L（级别 9）：CommandBufferPool 16 -> 64，验证 rentWait 是 GPU 背压还是 fence 延迟。"""
    vk = os.path.join(root, "Ryujinx.Graphics.Vulkan")
    path = os.path.join(vk, "CommandBufferPool.cs")

    if not os.path.isfile(path):
        print("[warn] 没找到 CommandBufferPool.cs，跳过命令池扩容")
        return

    text = read(path)
    if "MeloNX-custom: pool-depth" in text:
        print("[info] CommandBufferPool 已扩容，跳过")
        return

    old = "        public const int MaxCommandBuffers = 16;"
    new = (
        "        // MeloNX-custom: pool-depth\n"
        "        public const int MaxCommandBuffers = 64;"
    )
    if old in text:
        write(path, text.replace(old, new, 1))
        print("[ok] CommandBufferPool.MaxCommandBuffers: 16 -> 64")
    else:
        print("[warn] CommandBufferPool.MaxCommandBuffers 锚点没匹配上")


def patch_probe_v13(root):
    """Q（级别 13）：v12 探针——3D 方法分项耗时、同步等待、EndCommandBuffer/fence、线程名、flush 成因。"""
    gpu = os.path.join(root, "Ryujinx.Graphics.Gpu")
    vk = os.path.join(root, "Ryujinx.Graphics.Vulkan")
    gp = os.path.join(gpu, "Engine", "GPFifo")

    if os.path.isdir(gpu):
        target = os.path.join(gpu, "GpuProbe.cs")
        if "class GpuMethodProbe" not in (read(target) if os.path.isfile(target) else ""):
            write(target, GPU_PROBE_CS)
            print("[ok] 新增 Ryujinx.Graphics.Gpu/GpuProbe.cs（v13 分方法/同步等待探针）")
        else:
            print("[info] GpuProbe.cs 已存在，跳过")
    else:
        print("[warn] 没找到 Ryujinx.Graphics.Gpu，跳过 v13 探针类")

    path = os.path.join(gp, "GPFifoProcessor.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 GPFifoProcessor.cs，跳过 v13 分方法探针")
    else:
        text = read(path)
        if "GpuMethodProbe" in text:
            print("[info] GPFifoProcessor 已有 v13 探针，跳过")
        else:
            ok = 0
            old_send = (
                "                switch (subChannel)\n"
                "                {\n"
                "                    case 0:\n"
                "                        _3dClass.Write(offset, argument);\n"
                "                        break;\n"
                "                    case 1:\n"
                "                        _computeClass.Write(offset, argument);\n"
                "                        break;\n"
                "                    case 2:\n"
                "                        _i2mClass.Write(offset, argument);\n"
                "                        break;\n"
                "                    case 3:\n"
                "                        _2dClass.Write(offset, argument);\n"
                "                        break;\n"
                "                    case 4:\n"
                "                        _dmaClass.Write(offset, argument);\n"
                "                        break;\n"
                "                }\n"
            )
            new_send = (
                "                switch (subChannel)\n"
                "                {\n"
                "                    case 0:\n"
                "                    {\n"
                "                        long __meloM0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                        _3dClass.Write(offset, argument);\n"
                "                        GpuMethodProbe.Add(0, offset, System.Diagnostics.Stopwatch.GetTimestamp() - __meloM0);\n"
                "                        break;\n"
                "                    }\n"
                "                    case 1:\n"
                "                    {\n"
                "                        long __meloM1 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                        _computeClass.Write(offset, argument);\n"
                "                        GpuMethodProbe.Add(1, offset, System.Diagnostics.Stopwatch.GetTimestamp() - __meloM1);\n"
                "                        break;\n"
                "                    }\n"
                "                    case 2:\n"
                "                    {\n"
                "                        long __meloM2 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                        _i2mClass.Write(offset, argument);\n"
                "                        GpuMethodProbe.Add(2, offset, System.Diagnostics.Stopwatch.GetTimestamp() - __meloM2);\n"
                "                        break;\n"
                "                    }\n"
                "                    case 3:\n"
                "                    {\n"
                "                        long __meloM3 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                        _2dClass.Write(offset, argument);\n"
                "                        GpuMethodProbe.Add(3, offset, System.Diagnostics.Stopwatch.GetTimestamp() - __meloM3);\n"
                "                        break;\n"
                "                    }\n"
                "                    case 4:\n"
                "                    {\n"
                "                        long __meloM4 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                        _dmaClass.Write(offset, argument);\n"
                "                        GpuMethodProbe.Add(4, offset, System.Diagnostics.Stopwatch.GetTimestamp() - __meloM4);\n"
                "                        break;\n"
                "                    }\n"
                "                }\n"
            )
            if old_send in text:
                text = text.replace(old_send, new_send, 1)
                ok += 1
            else:
                print("[warn] v13 Send 分支锚点没匹配上")

            old_i2m = (
                "                    if (TryFastI2mBufferUpdate(commandBuffer, ref index))\n"
                "                    {\n"
                "                        continue;\n"
                "                    }\n"
            )
            new_i2m = (
                "                    long __meloFI0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                    bool __meloFIok = TryFastI2mBufferUpdate(commandBuffer, ref index);\n"
                "                    GpuMethodProbe.FastI2m(System.Diagnostics.Stopwatch.GetTimestamp() - __meloFI0, __meloFIok);\n"
                "                    if (__meloFIok)\n"
                "                    {\n"
                "                        continue;\n"
                "                    }\n"
            )
            if old_i2m in text:
                text = text.replace(old_i2m, new_i2m, 1)
                ok += 1
            else:
                print("[warn] v13 I2M fast path 锚点没匹配上")

            old_ubo = (
                "                    if (TryFastUniformBufferUpdate(meth, commandBuffer, index))\n"
                "                    {\n"
                "                        index += meth.MethodCount;\n"
                "                        continue;\n"
                "                    }\n"
            )
            new_ubo = (
                "                    long __meloFU0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                    bool __meloFUok = TryFastUniformBufferUpdate(meth, commandBuffer, index);\n"
                "                    GpuMethodProbe.FastUbo(System.Diagnostics.Stopwatch.GetTimestamp() - __meloFU0, __meloFUok);\n"
                "                    if (__meloFUok)\n"
                "                    {\n"
                "                        index += meth.MethodCount;\n"
                "                        continue;\n"
                "                    }\n"
            )
            if old_ubo in text:
                text = text.replace(old_ubo, new_ubo, 1)
                ok += 1
            else:
                print("[warn] v13 UBO fast path 锚点没匹配上")

            write(path, text)
            print(f"[ok] GPFifoProcessor: v13 分方法计时 {ok}/3 处")

    path = os.path.join(gp, "GPFifoClass.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 GPFifoClass.cs，跳过 syncpoint 等待计时")
    else:
        text = read(path)
        if "GpuSyncProbe" in text:
            print("[info] GPFifoClass 已有 syncpoint 等待计时，跳过")
        else:
            ok = 0
            old_wait = (
                "                _context.Synchronization.WaitOnSyncpoint(syncpointId, threshold, Timeout.InfiniteTimeSpan);\n"
            )
            new_wait = (
                "                long __meloSW0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                _context.Synchronization.WaitOnSyncpoint(syncpointId, threshold, Timeout.InfiniteTimeSpan);\n"
                "                GpuSyncProbe.Wait(System.Diagnostics.Stopwatch.GetTimestamp() - __meloSW0);\n"
            )
            if old_wait in text:
                text = text.replace(old_wait, new_wait, 1)
                ok += 1
            else:
                print("[warn] v13 WaitOnSyncpoint 锚点没匹配上")

            old_incr = (
                "                _context.CreateHostSyncIfNeeded(HostSyncFlags.StrictSyncpoint);\n"
                "                _context.Synchronization.IncrementSyncpoint(syncpointId);\n"
            )
            new_incr = (
                "                long __meloSC0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                _context.CreateHostSyncIfNeeded(HostSyncFlags.StrictSyncpoint);\n"
                "                GpuSyncProbe.Create(System.Diagnostics.Stopwatch.GetTimestamp() - __meloSC0);\n"
                "                _context.Synchronization.IncrementSyncpoint(syncpointId);\n"
            )
            if old_incr in text:
                text = text.replace(old_incr, new_incr, 1)
                ok += 1
            else:
                print("[warn] v13 StrictSyncpoint hostsync 锚点没匹配上")

            old_ref = (
                "            _context.Renderer.Pipeline.CommandBufferBarrier();\n"
                "\n"
                "            _context.CreateHostSyncIfNeeded(HostSyncFlags.Strict);\n"
            )
            new_ref = (
                "            _context.Renderer.Pipeline.CommandBufferBarrier();\n"
                "\n"
                "            long __meloSC1 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "            _context.CreateHostSyncIfNeeded(HostSyncFlags.Strict);\n"
                "            GpuSyncProbe.Create(System.Diagnostics.Stopwatch.GetTimestamp() - __meloSC1);\n"
            )
            if old_ref in text:
                text = text.replace(old_ref, new_ref, 1)
                ok += 1
            else:
                print("[warn] v13 SetReference hostsync 锚点没匹配上")

            write(path, text)
            print(f"[ok] GPFifoClass: v13 sync 等待/宿主同步计时 {ok}/3 处")

    path = os.path.join(vk, "CommandBufferPool.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 CommandBufferPool.cs，跳过 EndCommandBuffer/fence 计时")
    else:
        text = read(path)
        if "PipeProfiler.EndCmd" in text:
            print("[info] CommandBufferPool 已有 EndCommandBuffer/fence 计时，跳过")
        else:
            ok = 0
            old_end = "                _api.EndCommandBuffer(commandBuffer).ThrowOnError();\n"
            new_end = (
                "                long __meloE0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                _api.EndCommandBuffer(commandBuffer).ThrowOnError();\n"
                "                PipeProfiler.EndCmd(System.Diagnostics.Stopwatch.GetTimestamp() - __meloE0);\n"
            )
            if old_end in text:
                text = text.replace(old_end, new_end, 1)
                ok += 1
            else:
                print("[warn] v13 EndCommandBuffer 锚点没匹配上")

            old_fence = "                entry.Fence.Wait();\n"
            new_fence = (
                "                long __meloFW0 = System.Diagnostics.Stopwatch.GetTimestamp();\n"
                "                entry.Fence.Wait();\n"
                "                PipeProfiler.FenceWait(System.Diagnostics.Stopwatch.GetTimestamp() - __meloFW0);\n"
            )
            if old_fence in text:
                text = text.replace(old_fence, new_fence, 1)
                ok += 1
            else:
                print("[warn] v13 Fence.Wait 锚点没匹配上")

            write(path, text)
            print(f"[ok] CommandBufferPool: v13 EndCommandBuffer/fence 计时 {ok}/2 处")

    path = os.path.join(vk, "PipelineFull.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 PipelineFull.cs，跳过 flush 成因计数")
    else:
        text = read(path)
        if "FlushPartsProfiler.Cause" in text:
            print("[info] PipelineFull 已有 flush 成因计数，跳过")
        else:
            ok = 0
            replacements = [
                (
                    "        private void FlushPendingQuery()\n"
                    "        {\n"
                    "            if (AutoFlush.ShouldFlushQuery())\n"
                    "            {\n"
                    "                FlushCommandsImpl();\n"
                    "            }\n"
                    "        }\n",
                    "        private void FlushPendingQuery()\n"
                    "        {\n"
                    "            if (AutoFlush.ShouldFlushQuery())\n"
                    "            {\n"
                    "                FlushPartsProfiler.Cause(1);\n"
                    "                FlushCommandsImpl();\n"
                    "            }\n"
                    "        }\n",
                ),
                (
                    "                if (_byteWeight >= MinByteWeightForFlush)\n"
                    "                {\n"
                    "                    FlushCommandsImpl();\n"
                    "                }\n",
                    "                if (_byteWeight >= MinByteWeightForFlush)\n"
                    "                {\n"
                    "                    FlushPartsProfiler.Cause(2);\n"
                    "                    FlushCommandsImpl();\n"
                    "                }\n",
                ),
                (
                    "            if (AutoFlush.RegisterPendingQuery())\n"
                    "            {\n"
                    "                FlushCommandsImpl();\n"
                    "            }\n",
                    "            if (AutoFlush.RegisterPendingQuery())\n"
                    "            {\n"
                    "                FlushPartsProfiler.Cause(3);\n"
                    "                FlushCommandsImpl();\n"
                    "            }\n",
                ),
                (
                    "            if (AutoFlush.ShouldFlushAttachmentChange(DrawCount))\n"
                    "            {\n"
                    "                FlushCommandsImpl();\n"
                    "            }\n",
                    "            if (AutoFlush.ShouldFlushAttachmentChange(DrawCount))\n"
                    "            {\n"
                    "                FlushPartsProfiler.Cause(4);\n"
                    "                FlushCommandsImpl();\n"
                    "            }\n",
                ),
            ]
            for old, new in replacements:
                if old in text:
                    text = text.replace(old, new, 1)
                    ok += 1
                else:
                    print(f"[warn] v13 flush 成因锚点没匹配上: {old.splitlines()[0].strip()[:60]}")
            write(path, text)
            print(f"[ok] PipelineFull: v13 flush 成因计数 {ok}/4 处")

    path = os.path.join(vk, "VulkanRenderer.cs")
    if not os.path.isfile(path):
        print("[warn] 没找到 VulkanRenderer.cs，跳过 draw 阈值 flush 计数")
    else:
        text = read(path)
        if "FlushPartsProfiler.Cause" in text:
            print("[info] VulkanRenderer 已有 flush 成因计数，跳过")
        else:
            old = (
                "        internal void FlushAllCommands()\n"
                "        {\n"
                "            _pipeline?.FlushCommandsImpl();\n"
                "        }\n"
            )
            new = (
                "        internal void FlushAllCommands()\n"
                "        {\n"
                "            FlushPartsProfiler.Cause(5);\n"
                "            _pipeline?.FlushCommandsImpl();\n"
                "        }\n"
            )
            if old in text:
                write(path, text.replace(old, new, 1))
                print("[ok] VulkanRenderer: v13 draw 阈值 flush 成因计数")
            else:
                print("[warn] v13 FlushAllCommands 锚点没匹配上")


def patch_compute_probe(root):
    """R（级别 14）：v13 派发探针——拆 SendSignalingPcasB 11 段耗时/唯一 shader/存储缓冲数。"""
    path = os.path.join(root, "Ryujinx.Graphics.Gpu", "Engine", "Compute", "ComputeClass.cs")

    if not os.path.isfile(path):
        print("[warn] 没找到 ComputeClass.cs，跳过派发探针")
        return

    text = read(path)
    if "GpuDispatchProbe" in text:
        print("[info] ComputeClass 已有派发探针，跳过")
        return

    ok = 0
    replacements = [
        (
            "        private void SendSignalingPcasB(int argument)\n"
            "        {\n"
            "            MemoryManager memoryManager = _channel.MemoryManager;\n",
            "        private void SendSignalingPcasB(int argument)\n"
            "        {\n"
            "            MemoryManager memoryManager = _channel.MemoryManager;\n"
            "            long __meloDT = System.Diagnostics.Stopwatch.GetTimestamp();\n"
            "            int __meloSbN = 0;\n",
        ),
        (
            "            _3dEngine.FlushUboDirty();\n",
            "            _3dEngine.FlushUboDirty();\n"
            "            GpuDispatchProbe.Mark(0, ref __meloDT);\n",
        ),
        (
            "            int sharedMemorySize = Math.Min(qmd.SharedMemorySize, _context.Capabilities.MaximumComputeSharedMemorySize);\n",
            "            int sharedMemorySize = Math.Min(qmd.SharedMemorySize, _context.Capabilities.MaximumComputeSharedMemorySize);\n"
            "            GpuDispatchProbe.Mark(1, ref __meloDT);\n",
        ),
        (
            "            }\n"
            "\n"
            "            ulong samplerPoolGpuVa = ((ulong)_state.State.SetTexSamplerPoolAOffsetUpper << 32) | _state.State.SetTexSamplerPoolB;\n",
            "            }\n"
            "\n"
            "            GpuDispatchProbe.Mark(2, ref __meloDT);\n"
            "\n"
            "            ulong samplerPoolGpuVa = ((ulong)_state.State.SetTexSamplerPoolAOffsetUpper << 32) | _state.State.SetTexSamplerPoolB;\n",
        ),
        (
            "            _context.Renderer.Pipeline.SetProgram(cs.HostProgram);\n"
            "\n"
            "            _channel.TextureManager.SetComputeSamplerPool(samplerPoolGpuVa, _state.State.SetTexSamplerPoolCMaximumIndex, qmd.SamplerIndex);\n",
            "            _context.Renderer.Pipeline.SetProgram(cs.HostProgram);\n"
            "            GpuDispatchProbe.Mark(3, ref __meloDT);\n"
            "\n"
            "            _channel.TextureManager.SetComputeSamplerPool(samplerPoolGpuVa, _state.State.SetTexSamplerPoolCMaximumIndex, qmd.SamplerIndex);\n",
        ),
        (
            "            _channel.TextureManager.SetComputeTextureBufferIndex(_state.State.SetBindlessTextureConstantBufferSlotSelect);\n",
            "            _channel.TextureManager.SetComputeTextureBufferIndex(_state.State.SetBindlessTextureConstantBufferSlotSelect);\n"
            "            GpuDispatchProbe.Mark(4, ref __meloDT);\n",
        ),
        (
            "                BufferDescriptor sb = info.SBuffers[index];\n",
            "                BufferDescriptor sb = info.SBuffers[index];\n"
            "                __meloSbN++;\n",
        ),
        (
            "            }\n"
            "\n"
            "            if (_channel.BufferManager.HasUnalignedStorageBuffers != computeState.HasUnalignedStorageBuffer)\n",
            "            }\n"
            "\n"
            "            GpuDispatchProbe.Mark(5, ref __meloDT);\n"
            "\n"
            "            if (_channel.BufferManager.HasUnalignedStorageBuffers != computeState.HasUnalignedStorageBuffer)\n",
        ),
        (
            "            _channel.BufferManager.SetComputeBufferBindings(cs.Bindings);\n",
            "            GpuDispatchProbe.Mark(6, ref __meloDT);\n"
            "            _channel.BufferManager.SetComputeBufferBindings(cs.Bindings);\n",
        ),
        (
            "            _channel.TextureManager.SetComputeBindings(cs.Bindings);\n",
            "            _channel.TextureManager.SetComputeBindings(cs.Bindings);\n"
            "            GpuDispatchProbe.Mark(7, ref __meloDT);\n",
        ),
        (
            "            _channel.BufferManager.CommitComputeBindings();\n",
            "            _channel.BufferManager.CommitComputeBindings();\n"
            "            GpuDispatchProbe.Mark(8, ref __meloDT);\n",
        ),
        (
            "            _context.Renderer.Pipeline.DispatchCompute(qmd.CtaRasterWidth, qmd.CtaRasterHeight, qmd.CtaRasterDepth);\n",
            "            _context.Renderer.Pipeline.DispatchCompute(qmd.CtaRasterWidth, qmd.CtaRasterHeight, qmd.CtaRasterDepth);\n"
            "            GpuDispatchProbe.Mark(9, ref __meloDT);\n",
        ),
        (
            "            _3dEngine.ForceShaderUpdate();\n",
            "            _3dEngine.ForceShaderUpdate();\n"
            "            GpuDispatchProbe.Mark(10, ref __meloDT);\n"
            "            GpuDispatchProbe.Done(shaderGpuVa, __meloSbN);\n",
        ),
    ]

    for old, new in replacements:
        if old in text:
            text = text.replace(old, new, 1)
            ok += 1
        else:
            print(f"[warn] v14 派发探针锚点没匹配上: {old.splitlines()[0].strip()[:60]}")
    write(path, text)
    print(f"[ok] ComputeClass: v14 派发分段计时 {ok}/{len(replacements)} 处")


def main():
    if len(sys.argv) < 2:
        print("用法: patch_melonx.py <src> [级别 1|2|3|4|5|6|7|8|9]")
        return 2
    root = sys.argv[1]
    level = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    if not os.path.isdir(root):
        print(f"[error] 目录不存在: {root}")
        return 1

    print(f"=== MeloNX M2 补丁 v3，级别 {level}，源码 {root} ===")
    patch_deployment_target(root)          # A：级别 1 就有（装得上是底线）
    if level >= 2:
        patch_options_defaults(root)       # B
    if level >= 3:
        patch_thread_qos(root)             # C
        patch_ilc_speed(root)              # D
    if level >= 4:
        if level == 4:
            # E：翻译层大改——Hypervisor 虚拟化直通（仅级别 4 保留。
            # 级别 5 起跳过：iOS 16.6 实测没有 Hypervisor.framework，这套补丁是死代码）
            patch_hv_ios_unlock(root)          # E1
            patch_factory_ios(root)            # E2
            patch_library_hv(root)             # E3
            patch_options_hv_default(root)     # E4
            patch_entitlements_hv(root)        # E5
        # F：shader 翻译层——ClipDistance/VAC 输出访问修复（闪屏根刀，所有级别保留）
        patch_clipdistance(root)
    if level >= 5:
        # G：M2 硬改——把第 4 级保守选择丢掉的性能补回来
        patch_translator_threads(root)     # G1 翻译线程 1->2
        patch_compile_workers(root)        # G2 编译 worker 3->4
        patch_texture_cache(root)          # G3 纹理缓存 768->1024 MiB
        patch_buffer_cache(root)           # G4 buffer 缓存 768->896 MiB
        patch_jit_cache(root)              # G5 JIT 缓存 256->512 MiB
        patch_mvk_tuning(root)             # G6 每队列 command buffer 32->64
        patch_m2_defaults(root)            # G7 新装默认 0.5x/MetalFX/关各向异性
    if level >= 6:
        patch_thread_monitor(root)         # H 线程 CPU/QoS 采样 + 发射线程 QoS 提升
        patch_mvk_diag(root)               # I MVK 环境变量/最终配置落盘诊断
    if level >= 7:
        patch_frame_profiler(root)         # J 主循环/呈现分阶段计时（测量版 v6）
    if level >= 8:
        patch_pipeline_profiler(root)      # K 命令管线细分计时（测量版 v7）
    if level >= 9:
        patch_command_pool_depth(root)     # L 命令池 16->64（v8 对照实验）
    if level >= 10:
        patch_draw_profiler(root)          # M draw 内部细分计时（v9）
    if level >= 11:
        patch_autoflush_tuning(root)        # N AutoFlush 阈值 4 倍（v10）
    if level >= 12:
        patch_autoflush_tuning_v11(root)    # O AutoFlush 阈值再放大（v11，flush ~50/s）
        patch_flush_parts(root)             # P flush 分段计时（v11）
    if level >= 13:
        patch_probe_v13(root)               # Q v12 探针（分方法/同步等待/fence/成因）
    if level >= 14:
        patch_compute_probe(root)           # R v13 派发分段探针（SendSignalingPcasB 11 段）
    print("\n=== 补丁脚本结束 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
