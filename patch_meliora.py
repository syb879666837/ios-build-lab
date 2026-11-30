#!/usr/bin/env python3
"""Meliora 定制补丁脚本（在云端 runner 上执行，只改克隆下来的副本）。

用法：python3 patch_meliora.py <上游源码目录> [级别]
  级别 1 = 只降部署目标到 16.0（求"能编出来"的基线）
  级别 2 = 再额外做一次"关键配置点定位"报告（不改代码，只输出 file:line 供下一轮精确打补丁）

设计原则：任何一处没找到都不许让构建失败，只 warning。先拿到产物，再谈优化。
"""
import os
import re
import sys

TARGET_IOS = "16.0"

def walk(root, exts):
    for dirpath, dirnames, filenames in os.walk(root):
        # 跳过体积大且无关的目录
        dirnames[:] = [d for d in dirnames if d not in (".git", "build", "bin", "obj", "node_modules")]
        for fn in filenames:
            if fn.endswith(exts):
                yield os.path.join(dirpath, fn)

def patch_deployment_target(root):
    total = 0
    files = 0
    for path in walk(root, (".pbxproj", ".xcconfig")):
        try:
            text = open(path, "r", encoding="utf-8", errors="replace").read()
        except OSError as e:
            print(f"[warn] 读不了 {path}: {e}")
            continue
        new, n = re.subn(r"(IPHONEOS_DEPLOYMENT_TARGET\s*=\s*)[0-9]+\.[0-9]+", r"\g<1>" + TARGET_IOS, text)
        if n:
            open(path, "w", encoding="utf-8").write(new)
            total += n
            files += 1
            print(f"[ok] {os.path.relpath(path, root)}: {n} 处部署目标 -> {TARGET_IOS}")
    print(f"[summary] 部署目标共改 {total} 处，涉及 {files} 个文件")
    if total == 0:
        print("[warn] 一处都没改到，检查上游结构是否变了")

DISCOVERY = [
    ("缺服务忽略", r"ignoreMissingServices|IgnoreMissingServices|ignore_missing_services"),
    ("联网开关", r"enableInternet|EnableInternetAccess|enable_internet|EnableInternet"),
    ("内存扩展", r"expandRam|ExpandRam|expandDRAM|ExpandDRAM|expand_ram"),
    ("PTC 开关", r"disablePTC|DisablePTC|disable_ptc"),
    ("内存模式", r"HostMappedUnsafe|MemoryManagerMode|memoryManagerMode"),
    ("内存预算", r"meliora_memory_configure"),
    ("遥测刷新", r"meliora_telemetry_request_flush"),
    ("JIT", r"TxmRequired|jit|JIT"),
]

def discover(root):
    for label, pattern in DISCOVERY:
        rx = re.compile(pattern)
        hits = []
        for path in walk(root, (".cs", ".m", ".mm", ".h", ".swift", ".cpp")):
            try:
                lines = open(path, "r", encoding="utf-8", errors="replace").read().splitlines()
            except OSError:
                continue
            for i, line in enumerate(lines, 1):
                if rx.search(line):
                    hits.append(f"{os.path.relpath(path, root)}:{i}: {line.strip()[:160]}")
                    if len(hits) >= 6:
                        break
            if len(hits) >= 6:
                break
        print(f"\n===== [{label}] 关键词 {pattern} =====")
        if hits:
            for h in hits:
                print("  " + h)
        else:
            print("  （没找到）")

def main():
    if len(sys.argv) < 2:
        print("用法: patch_meliora.py <src> [级别]")
        return 2
    root = sys.argv[1]
    level = int(sys.argv[2]) if len(sys.argv) > 2 else "2"
    if not os.path.isdir(root):
        print(f"[error] 目录不存在: {root}")
        return 1

    print(f"=== 补丁级别 {level}，源码目录 {root} ===")
    patch_deployment_target(root)
    if level >= 2:
        discover(root)
    print("\n=== 补丁脚本结束 ===")
    return 0

if __name__ == "__main__":
    sys.exit(main())
