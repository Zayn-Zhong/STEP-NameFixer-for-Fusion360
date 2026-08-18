#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
STEP GBK 中文名称自动修复工具
=============================

功能：
    扫描 STEP / STP 文件中的**所有字符串**（PRODUCT 零部件名称、
    描述、文件名、实体/特征名称等），检测其编码
    （ASCII / UTF-8 / STEP Unicode(\\X2\\ \\X4\\) / GBK），
    将明确判断为 GBK 的字符串转换为 STEP Part 21 的 \\X2\\ 表示，
    输出到 *_UTF8_fixed.step / *_UTF8_fixed.stp。

用法：
    python STEP_NameFixer.py                  # 处理脚本所在目录
    python STEP_NameFixer.py a.step b.stp     # 处理指定文件（支持拖拽）
    python STEP_NameFixer.py folder/ -r       # 递归处理目录
    python STEP_NameFixer.py --dry-run        # 只分析，不写入
    python STEP_NameFixer.py --policy convert-gbk-only

安全策略：
    strict          （默认）只要存在无法可靠判断编码的字符串，
                    整文件不修改，避免破坏文件；
                    UTF-8 / STEP Unicode 本身是正确表示，保留原样。
    convert-gbk-only        即使存在无法判断的字符串，也只转换明确
                    判断为 GBK 的字符串，其余原样保留。

退出码：
    0  全部成功（含"无需修改 / 安全跳过"）
    1  存在失败文件，或未找到任何 STEP 文件
    2  命令行参数错误

注意事项：
    GBK 与 Latin-1(cp1252) 之间存在字节级歧义，理论上无法 100% 区分。
    本工具通过"往返编码一致 + 必须含基本区汉字"大幅降低误判概率；
    对重要文件请先用 --dry-run 预览，输出文件总是新建，不会覆盖源文件。
"""

import argparse
import mmap
import multiprocessing as mp
import os
import re
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path


# ============================================================
# 配置
# ============================================================

__version__ = "1.0.0"

CURRENT_DIR = Path(__file__).resolve().parent

# 是否处理 .stp 文件
STEP_EXTENSIONS = {".step", ".stp"}

# 输出文件后缀
OUTPUT_SUFFIX = "_UTF8_fixed"

# 超过该大小（字节）的文件，在顺序模式下显示扫描进度
PROGRESS_THRESHOLD = 4 * 1024 * 1024

# 判定 GBK 时要求的中文（CJK）字符占全部字符的比例下限。
# 取值要低：真实名称常带长 ASCII 前后缀（如 "RoboMaster 主控模块 MC02 2019 (1).step"
# 汉字占比仅约 12%），过高会误伤这类合法 GBK 名称。
GBK_MIN_CJK_RATIO = 0.05


# ============================================================
# STEP 字符串处理
# ============================================================

# \X2\...\X0\ 或 \X4\...\X0\ 转义序列
STEP_ESCAPE = re.compile(rb"\\X[24]\\[0-9A-Fa-f]*\\X0\\", re.IGNORECASE)
STEP_ESCAPE_OPEN = re.compile(rb"\\X[24]\\", re.IGNORECASE)
STEP_ESCAPE_CLOSE = re.compile(rb"\\X0\\", re.IGNORECASE)

# 保护区间扫描令牌：字符串引号 或 注释开始。
# 用单个正则做单遍扫描，避免对 "/*" 反复 find 造成 O(n²)（无注释文件里
# 每次 find 都会扫到文件末尾）。
_PROTECTED_TOKEN = re.compile(rb"'|/\*")


def _is_cjk(ch: str) -> bool:
    """判断字符是否属于 CJK 常用区（含扩展 A、兼容区、CJK 标点、全角形式）。"""
    cp = ord(ch)
    return (
        0x3400 <= cp <= 0x4DBF      # 扩展 A
        or 0x4E00 <= cp <= 0x9FFF   # 基本区
        or 0xF900 <= cp <= 0xFAFF   # 兼容区
        or 0x3000 <= cp <= 0x303F   # CJK 标点
        or 0xFF00 <= cp <= 0xFFEF   # 全角形式
    )


def _is_valid_step_unicode(content: bytes) -> bool:
    """
    判断内容是否为结构完整的 STEP Unicode（\\X2\\ / \\X4\\）字符串：
    1) 每个 \\X2\\ / \\X4\\ 都有对应的 \\X0\\ 闭合；
    2) 除转义序列外，其余字节全部为 ASCII。

    结构不完整的（如缺少 \\X0\\、含非十六进制、混入非 ASCII 字节）
    一律返回 False，交由上层判为 unknown，保证"宁可不改，不可改错"。
    """
    if not STEP_ESCAPE_OPEN.search(content):
        return False
    opens = len(STEP_ESCAPE_OPEN.findall(content))
    closes = len(STEP_ESCAPE_CLOSE.findall(content))
    if opens != closes:
        return False
    stripped = STEP_ESCAPE.sub(b"", content)
    return all(b < 128 for b in stripped)


def decode_step_string(content: bytes):
    """
    判断 STEP 字符串的编码类型。

    返回：
        ("ascii", text)
        ("utf8", text)
        ("step_unicode", None)
        ("gbk", text)
        ("unknown", None)
    """

    # --------------------------------------------------------
    # 1. ASCII
    # --------------------------------------------------------

    if all(b < 128 for b in content):
        return "ascii", content.decode("ascii")

    # --------------------------------------------------------
    # 2. STEP Unicode（\X2\ / \X4\，含小写变体，并做结构校验）
    # --------------------------------------------------------

    if b"\\X" in content or b"\\x" in content:
        if _is_valid_step_unicode(content):
            return "step_unicode", None
        # 含转义标记但结构不完整 → 编码不可靠，判 unknown（安全方向）
        return "unknown", None

    # --------------------------------------------------------
    # 3. UTF-8（要求解码结果含基本区汉字）
    #
    # 为什么要求基本区汉字？
    # SolidWorks 的 GBK 字节串经常"碰巧"也是合法 UTF-8（例：GBK"未知"
    # = CE B4 D6 AA，按 UTF-8 解码为 δ + 希伯来字母），若仅凭"能解码且
    # 含非 ASCII"就判 UTF-8 会误判漏修。要求解码结果出现基本区汉字
    # （U+4E00–U+9FFF）后，这类巧合（解码为希腊/希伯来等非汉字）被排除。
    #
    # 反过来，真 UTF-8 中文的字节串经常"恰好"也是合法 GBK 序列
    # （例：UTF-8"螺栓" = E8 9E BA E4 B8 9D 能按 GBK 往返一致），
    # 所以 UTF-8 判定必须在 GBK 之前，且以"解出汉字"为强信号。
    # --------------------------------------------------------

    try:
        text = content.decode("utf-8")
        if any(0x4E00 <= ord(c) <= 0x9FFF for c in text):
            return "utf8", text
    except UnicodeDecodeError:
        pass

    # --------------------------------------------------------
    # 4. GBK（强校验）
    #
    # 仅解码成功还不够，还需要：
    #   a) 解码结果里必须出现基本区汉字（U+4E00–U+9FFF）；
    #   b) CJK 字符占比不低于阈值（很低的占比下限，仅过滤"几乎全是 ASCII
    #      却混入个别 GBK 字节"的异常情况；阈值过高会误伤
    #      带长 ASCII 前后缀的合法中文名称）；
    #   c) 重新编码后与原始字节完全一致（往返一致性）。
    # --------------------------------------------------------

    try:
        text = content.decode("gbk")
    except UnicodeDecodeError:
        return "unknown", None

    if not any(0x4E00 <= ord(c) <= 0x9FFF for c in text):
        return "unknown", None

    cjk_count = sum(1 for c in text if _is_cjk(c))
    if cjk_count / max(1, len(text)) < GBK_MIN_CJK_RATIO:
        return "unknown", None

    try:
        if text.encode("gbk") == content:
            return "gbk", text
    except UnicodeEncodeError:
        pass

    return "unknown", None


def unicode_to_step_x2(text: str):
    """
    将 Unicode 字符串转换成 STEP Part 21 的 X2 表示。

    规则：
        ASCII 保持原样；单引号写成两个单引号（''）；
        反斜杠是 STEP 的转义前缀，必须编码为 \\X2\\005C\\X0\\；
        其余非 ASCII 使用 \\X2\\XXXXXXXX...\\X0\\；
        非 BMP 字符（emoji 等）按 UTF-16 代理对输出 4 位十六进制码元。
    """

    output = []
    unicode_buffer = []

    def flush_unicode():
        if not unicode_buffer:
            return
        output.append("\\X2\\")
        for ch in unicode_buffer:
            cp = ord(ch)
            if cp <= 0xFFFF:
                output.append(f"{cp:04X}")
            else:
                # 非 BMP 字符 → UTF-16 代理对（如 U+1F600 → D83DDE00）
                cp -= 0x10000
                output.append(f"{0xD800 + (cp >> 10):04X}")
                output.append(f"{0xDC00 + (cp & 0x3FF):04X}")
        output.append("\\X0\\")
        unicode_buffer.clear()

    for ch in text:

        if ch == "'":
            # STEP 字符串里的单引号需要写成两个单引号
            flush_unicode()
            output.append("''")

        elif ch == "\\":
            # STEP Part 21 没有反斜杠转义；
            # 直接输出会与 \X2\ / \X0\ 等转义序列混淆，必须编码进 X2 块
            flush_unicode()
            output.append("\\X2\\005C\\X0\\")

        elif ord(ch) < 128:
            flush_unicode()
            output.append(ch)

        else:
            unicode_buffer.append(ch)

    flush_unicode()

    return "".join(output).encode("ascii")


# ============================================================
# 定位字符串 / 注释区间（保护区间）
# ============================================================

def _scan_protected(data, progress_cb=None):
    """
    单遍扫描，返回 (字符串区间列表, 注释区间列表)。

    区间均为 [start, end) 的字节位置，互不重叠、各自已排序，
    字符串区间**包含两侧单引号**。

    字符串与注释互斥处理：
        - 注释内部的单引号不视为字符串边界；
        - 字符串内部的 /* 不视为注释边界；
        - 未闭合的字符串 / 注释延伸到文件末尾。
    """
    strings = []
    comments = []
    n = len(data)
    i = 0
    last_pct = -1

    while True:

        tok = _PROTECTED_TOKEN.search(data, i)

        if tok is None:
            break

        if progress_cb is not None:
            pct = int(i * 100 / n) if n else 100
            if pct != last_pct:
                last_pct = pct
                progress_cb(pct, len(strings))

        if tok.group() == b"/*":
            # --------------------------------------------------
            # 注释：整体跳过，注释内部的引号不作为字符串边界
            # --------------------------------------------------
            start = tok.start()
            e = data.find(b"*/", start + 2)
            if e < 0:
                comments.append((start, n))
                break
            comments.append((start, e + 2))
            i = e + 2

        else:
            # --------------------------------------------------
            # 字符串：从引号开始，处理 '' 双写转义后找到结束引号
            # --------------------------------------------------
            start = tok.start()
            pos = start + 1
            while True:
                q2 = data.find(b"'", pos)
                if q2 < 0:
                    # 未闭合字符串：保护到文件末尾
                    strings.append((start, n))
                    i = n
                    break
                if q2 + 1 < n and data[q2 + 1] == 0x27:
                    # STEP 中 '' 表示字符串内的单引号，继续向后找
                    pos = q2 + 2
                    continue
                strings.append((start, q2 + 1))
                i = q2 + 1
                break

    return strings, comments


# ============================================================
# 分析 STEP（范围：文件中所有字符串）
# ============================================================

def _empty_counts():
    return {"ascii": 0, "utf8": 0, "step_unicode": 0, "gbk": 0, "unknown": 0}


def analyze_step(data, progress_cb=None):
    """
    分析整个 STEP 数据：对文件中**所有**字符串做编码检测
    （PRODUCT 名称、描述、文件名、实体/特征名称等全部覆盖）。

    返回：
        {"counts":      {"ascii", "utf8", "step_unicode", "gbk", "unknown"},
         "gbk_strings": [{"start", "end", "text"}, ...]}

    其中 gbk_strings 仅包含明确判定为 GBK 的字符串，
    start/end 为该字符串内容（不含两侧单引号）的字节区间。
    """

    strings, comments = _scan_protected(data, progress_cb)

    counts = _empty_counts()
    gbk_strings = []

    for start, end in strings:
        # 去掉两侧单引号
        content = data[start + 1:end - 1]

        # 纯 ASCII 字符串无需解码（数量巨大，快速跳过）
        if all(b < 128 for b in content):
            counts["ascii"] += 1
            continue

        encoding, text = decode_step_string(content)
        counts[encoding] += 1

        if encoding == "gbk":
            gbk_strings.append({
                "start": start + 1,
                "end": end - 1,
                "text": text,
            })

    return {
        "counts": counts,
        "gbk_strings": gbk_strings,
    }


# ============================================================
# 修复 STEP
# ============================================================

def fix_step(data, analysis):
    """
    把分析结果中明确为 GBK 的字符串替换成 \\X2\\ 表示。

    返回修复后的 bytes；如果没有需要修改的内容则返回 None。

    注意：采用"分段 + 一次拼接"实现，避免对 bytearray 做大量 slice 赋值
    （每次赋值都会移动其后所有字节，替换数量大时退化为 O(n²)）。
    """

    replacements = []

    for item in analysis["gbk_strings"]:
        new_content = unicode_to_step_x2(item["text"])
        replacements.append((item["start"], item["end"], new_content))

    if not replacements:
        return None

    # 按位置升序排列，把原数据切成段，段间插入替换内容，一次性拼接
    replacements.sort()

    parts = []
    prev = 0

    for start, end, replacement in replacements:
        parts.append(data[prev:start])
        parts.append(replacement)
        prev = end

    parts.append(data[prev:])

    return b"".join(parts)


def _write_atomic(data: bytes, out_path: Path):
    """
    先写临时文件再原子替换，避免写出半截文件；
    若替换失败，清理临时文件并重新抛出异常。
    """
    tmp = out_path.with_name(out_path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, out_path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# ============================================================
# 文件读取（大文件用 mmap，避免把整个文件再复制进内存）
# ============================================================

def _open_source(path: Path):
    """
    返回 (data, closer)。

    data 是 mmap 对象（大文件）或 bytes（小文件 / mmap 失败时回退）。
    closer 是 (mmap对象, 文件对象) 或 None，用于释放资源。
    """
    size = path.stat().st_size

    if size <= 0:
        return b"", None

    f = None
    try:
        f = open(path, "rb")
        m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        return m, (m, f)
    except (OSError, ValueError):
        if f is not None:
            f.close()
        return path.read_bytes(), None


# ============================================================
# 单文件处理（供顺序模式与并行模式共用）
# ============================================================

def analyze_and_fix(path, policy, dry_run=False, progress_cb=None, verbose=False):
    """
    分析并（可选）修复单个文件。永不抛出异常，总是返回报告 dict。

    报告字段：
        name / size / status / reason / counts / strings_total /
        output / overwritten / elapsed / error / traceback
    """

    path = Path(path)
    t0 = time.perf_counter()

    report = {
        "name": path.name,
        "size": -1,
        "status": "failed",
        "reason": "",
        "counts": _empty_counts(),
        "strings_total": 0,
        "output": None,
        "overwritten": False,
        "elapsed": 0.0,
        "error": "",
        "traceback": "",
    }

    try:

        size = path.stat().st_size
        report["size"] = size

        data, closer = _open_source(path)

        try:

            analysis = analyze_step(data, progress_cb)

            counts = analysis["counts"]
            report["counts"] = counts
            report["strings_total"] = sum(counts.values())

            n_gbk = counts["gbk"]
            n_unknown = counts["unknown"]

            # ----------------------------------------------------
            # 安全策略
            #
            # strict：只要存在无法可靠判断编码的字符串就跳过整个文件
            # （避免破坏）；UTF-8 / STEP Unicode 字符串本身就是正确
            # 的表示，保留原样即可，不构成跳过理由。
            # convert-gbk-only：即使存在无法判断的字符串，也只转换
            # 明确为 GBK 的字符串，其余原样保留。
            # ----------------------------------------------------
            if policy == "strict" and n_unknown > 0:
                report["status"] = "skipped"
                report["reason"] = "unknown"
                report["elapsed"] = time.perf_counter() - t0
                return report

            if n_gbk == 0:
                report["status"] = "skipped"
                report["reason"] = "no_gbk"
                report["elapsed"] = time.perf_counter() - t0
                return report

            # ----------------------------------------------------
            # 执行修复
            # ----------------------------------------------------
            fixed_data = fix_step(data, analysis)

            if fixed_data is None:
                report["status"] = "skipped"
                report["reason"] = "no_gbk"
                report["elapsed"] = time.perf_counter() - t0
                return report

            # ----------------------------------------------------
            # 自检：转换后重新分析，确认不再残留 GBK 字符串
            # ----------------------------------------------------
            recheck = analyze_step(fixed_data)

            if recheck["counts"]["gbk"] > 0:
                raise RuntimeError("转换后自检失败：仍存在 GBK 字符串，已中止写入")

            # ----------------------------------------------------
            # 输出
            # ----------------------------------------------------
            if dry_run:
                report["status"] = "dry_run"
                report["elapsed"] = time.perf_counter() - t0
                return report

            output_path = (
                path.parent /
                f"{path.stem}{OUTPUT_SUFFIX}{path.suffix}"
            )

            report["overwritten"] = output_path.exists()
            _write_atomic(fixed_data, output_path)

            report["output"] = output_path.name
            report["status"] = "ok"
            report["elapsed"] = time.perf_counter() - t0
            return report

        finally:
            if closer is not None:
                closer[0].close()
                closer[1].close()

    except Exception as e:
        report["status"] = "failed"
        report["error"] = f"{type(e).__name__}: {e}"
        report["elapsed"] = time.perf_counter() - t0
        if verbose:
            report["traceback"] = traceback.format_exc()
        return report


# ============================================================
# 控制台辅助
# ============================================================

# 是否拥有控制台（pythonw 等无控制台环境下为 False）
_HAS_CONSOLE = True


def _setup_console():
    """
    控制台加固：
    - 无控制台（如 pythonw 双击运行）时，stdout/stderr 为 None，
      先重定向到 devnull，避免 print 直接崩溃；
    - 有控制台时强制 UTF-8 输出，避免非中文控制台 / 重定向输出时崩溃。
    """
    global _HAS_CONSOLE
    _HAS_CONSOLE = sys.stdout is not None and sys.stderr is not None

    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            try:
                setattr(
                    sys, name,
                    open(os.devnull, "w", encoding="utf-8", errors="replace"),
                )
            except Exception:
                setattr(sys, name, open(os.devnull, "w"))
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


def _gui_alert(message: str):
    """
    无控制台环境下用消息框提示（如 pythonw 双击运行），
    让用户能看到结果；任何失败都静默忽略。
    """
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("STEP NameFixer", message)
        root.destroy()
    except Exception:
        pass


def wait_exit(no_prompt: bool, message: str = ""):
    """
    处理结束后等待用户确认，避免双击运行时窗口一闪而过。

    规则：
        --no-prompt              直接返回（脚本 / CI 调用）；
        Windows 控制台           用 msvcrt 等待真实按键（最可靠，
                                 不受 stdin 被重定向/EOF 影响）；
        交互终端（其它平台）      等待按 Enter；
        无控制台（pythonw 双击）  弹出提示框，点击确定后退出；
        管道 / 重定向（stdin EOF）不阻塞，直接返回。
    """
    if no_prompt:
        return

    # 1) Windows 控制台：msvcrt 等待真实按键
    if os.name == "nt" and _HAS_CONSOLE:
        try:
            import msvcrt
            print("按 Enter 退出...", flush=True)
            while msvcrt.getwch() not in ("\r", "\n", "\x1b"):
                pass
            return
        except (ImportError, OSError, ValueError):
            pass  # 非真实控制台，退化到 input()

    # 2) 常规终端 / 退化路径：input() 等待；
    #    stdin 为 EOF（管道/CI）时立即返回，不阻塞
    stdin = getattr(sys, "stdin", None)
    if stdin is not None:
        try:
            input("按 Enter 退出...")
            return
        except EOFError:
            pass

    # 3) 无控制台（pythonw 双击）：弹窗提示
    if not _HAS_CONSOLE:
        _gui_alert(message or "处理完成，点击确定退出。")


def _make_progress(size: int):
    """构造大文件扫描进度回调（\r 刷新同一行）。"""
    state = {"last": -1}

    def cb(pct, found):
        if pct != state["last"]:
            state["last"] = pct
            print(
                f"\r  扫描中… {pct:3d}%  (已处理 {found} 个字符串)",
                end="",
                flush=True,
            )

    return cb


def _print_file_report(rep: dict, verbose: bool = False):
    """打印单个文件的处理报告。"""

    size_txt = f"{rep['size'] / 1024 / 1024:.1f} MB" if rep["size"] >= 0 else "?"
    print(f"  大小：{size_txt}  耗时：{rep['elapsed']:.1f}s")

    if rep["strings_total"] > 0:
        c = rep["counts"]
        print(
            f"  字符串：{rep['strings_total']} 个  "
            f"ASCII={c['ascii']}  UTF-8={c['utf8']}  "
            f"STEP Unicode={c['step_unicode']}  GBK={c['gbk']}  "
            f"Unknown={c['unknown']}"
        )

    status = rep["status"]

    if status == "ok":
        extra = "（覆盖已存在的输出文件）" if rep["overwritten"] else ""
        print(f"  ✓ 已修复 → {rep['output']}{extra}")

    elif status == "dry_run":
        print(
            f"  🔍 模拟运行：将转换 {rep['counts']['gbk']} 个 GBK 字符串（未写入文件）"
        )

    elif status == "skipped":
        reason_txt = {
            "no_gbk": "未检测到 GBK 编码字符串，无需修改。",
            "unknown": "存在无法可靠判断编码的字符串，为避免破坏文件，跳过。",
        }.get(rep["reason"], rep["reason"] or "跳过。")
        print(f"  ⏭ 跳过：{reason_txt}")

    else:
        print(f"  ✗ 失败：{rep['error']}")
        if verbose and rep.get("traceback"):
            print(rep["traceback"])


def _print_summary(results: list, total_time: float):
    n_ok = sum(1 for r in results if r["status"] == "ok")
    n_dry = sum(1 for r in results if r["status"] == "dry_run")
    n_skip = sum(1 for r in results if r["status"] == "skipped")
    n_fail = sum(1 for r in results if r["status"] == "failed")

    print()
    print("=" * 70)
    print(f"处理汇总：共 {len(results)} 个文件")
    print(f"  修复成功 : {n_ok}")
    if n_dry:
        print(f"  模拟转换 : {n_dry}")
    print(f"  无需修改 : {n_skip}")
    print(f"  处理失败 : {n_fail}")
    print(f"总耗时：{total_time:.1f} 秒")
    print("=" * 70)


def _print_banner(args):
    print("=" * 70)
    print("STEP GBK 中文名称自动修复工具")
    print("=" * 70)
    print(f"安全策略：{args.policy}")
    if args.dry_run:
        print("运行模式：模拟（只分析，不写入）")


# ============================================================
# 命令行
# ============================================================

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="STEP_NameFixer",
        description="STEP GBK 中文名称自动修复工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python STEP_NameFixer.py\n"
            "  python STEP_NameFixer.py a.step b.stp\n"
            "  python STEP_NameFixer.py folder/ -r --dry-run\n"
            "  python STEP_NameFixer.py --policy convert-gbk-only *.stp\n"
        ),
    )

    parser.add_argument(
        "--version", action="version",
        version=f"%(prog)s {__version__}",
        help="显示版本号并退出",
    )

    parser.add_argument(
        "paths", nargs="*", metavar="文件或目录",
        help="要处理的 STEP/STP 文件或目录；缺省时处理脚本所在目录",
    )
    parser.add_argument(
        "-r", "--recursive", action="store_true",
        help="递归处理目录下的子目录",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只分析并报告，不写入任何文件",
    )
    parser.add_argument(
        "--policy", choices=("strict", "convert-gbk-only"), default="strict",
        help=(
            "安全策略：strict=任一名称编码无法确认或已含 UTF-8/STEP Unicode "
            "则整文件跳过（默认）；convert-gbk-only=只转换明确为 GBK 的名称，"
            "其余名称原样保留"
        ),
    )
    parser.add_argument(
        "--jobs", type=int, default=1, metavar="N",
        help="并行处理进程数（默认 1；顺序模式可显示大文件扫描进度）",
    )
    parser.add_argument(
        "--no-prompt", action="store_true",
        help="处理结束后不等待按键",
    )
    parser.add_argument(
        "--no-progress", action="store_true",
        help="不显示大文件扫描进度",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="出错时输出完整堆栈",
    )

    args = parser.parse_args(argv)

    if args.jobs < 1:
        parser.error("--jobs 必须 >= 1")

    return args


def collect_files(paths, recursive):
    """收集待处理的 STEP 文件；缺省路径时使用脚本所在目录。"""

    if not paths:
        paths = [str(CURRENT_DIR)]

    found = []
    seen = set()

    for raw in paths:

        try:
            p = Path(raw)
            exists = p.exists()
        except OSError:
            print(f"⚠ 路径访问失败，已忽略：{raw}", file=sys.stderr)
            continue

        if not exists:
            print(f"⚠ 路径不存在，已忽略：{raw}", file=sys.stderr)
            continue

        if p.is_file():
            candidates = [p]
        else:
            try:
                candidates = list(p.rglob("*") if recursive else p.iterdir())
            except OSError as e:
                print(f"⚠ 目录读取失败，已忽略：{p}（{e}）", file=sys.stderr)
                continue

        for f in candidates:
            try:
                if not f.is_file():
                    continue
                if f.suffix.lower() not in STEP_EXTENSIONS:
                    continue
                # 跳过已生成的输出文件（避免二次处理）
                if f.stem.endswith(OUTPUT_SUFFIX):
                    continue
                key = str(f.resolve())
                if key in seen:
                    continue
                seen.add(key)
                found.append(f)
            except OSError:
                continue

    found.sort(key=lambda f: str(f))
    return found


def _process_one(f, args, idx, total):
    """顺序处理单个文件（含进度显示与报告打印），返回报告 dict。"""
    print()
    print(f"[{idx}/{total}] {f.name}")

    progress_cb = None

    if not args.no_progress and sys.stdout.isatty():
        try:
            size = f.stat().st_size
        except OSError:
            size = 0
        if size > PROGRESS_THRESHOLD:
            progress_cb = _make_progress(size)

    rep = analyze_and_fix(f, args.policy, args.dry_run, progress_cb, args.verbose)

    if progress_cb is not None:
        print()  # 结束进度行

    _print_file_report(rep, args.verbose)
    return rep


def _run_sequential(files, args):
    results = []
    total = len(files)

    for idx, f in enumerate(files, 1):
        results.append(_process_one(f, args, idx, total))

    return results


def _run_parallel(files, args):
    """
    并行处理；一旦并行框架无法启动（如受限环境禁止进程间管道），
    自动回退到顺序模式处理剩余文件，保证程序不崩溃。
    """
    results = []
    total = len(files)
    done_paths = set()
    executor = None

    try:

        executor = ProcessPoolExecutor(max_workers=args.jobs)

        futures = {
            executor.submit(
                analyze_and_fix, str(f), args.policy, args.dry_run, None, args.verbose
            ): f
            for f in files
        }

        for fut in as_completed(futures):

            f = futures[fut]
            done_paths.add(str(f))
            done = len(done_paths)

            try:
                rep = fut.result()
            except Exception as e:
                rep = {
                    "name": f.name,
                    "size": -1,
                    "status": "failed",
                    "reason": "",
                    "counts": _empty_counts(),
                    "strings_total": 0,
                    "output": None,
                    "overwritten": False,
                    "elapsed": 0.0,
                    "error": f"工作进程异常：{e}",
                    "traceback": "",
                }

            print()
            print(f"[{done}/{total}] {f.name}")
            _print_file_report(rep, args.verbose)
            results.append(rep)

    except Exception as e:
        print()
        print(f"⚠ 并行模式启动/运行失败（{e}），改用顺序模式处理剩余文件。",
              file=sys.stderr)

    finally:
        if executor is not None:
            try:
                shutdown_kw = {"wait": True}
                if sys.version_info >= (3, 9):
                    shutdown_kw["cancel_futures"] = True
                executor.shutdown(**shutdown_kw)
            except Exception:
                pass

    # 回退：处理并行阶段未完成/未报告的文件
    remaining = [f for f in files if str(f) not in done_paths]
    start_idx = len(done_paths) + 1

    for idx, f in enumerate(remaining, start_idx):
        results.append(_process_one(f, args, idx, total))

    return results


# ============================================================
# 程序入口
# ============================================================

def main(argv=None):

    _setup_console()
    args = parse_args(argv)
    _print_banner(args)

    files = collect_files(args.paths, args.recursive)

    if not files:
        print()
        print("未找到 STEP / STP 文件。")
        print("提示：可以把 STEP / STP 文件或文件夹直接拖到本脚本图标上处理，无需移动文件。")
        wait_exit(
            args.no_prompt,
            message="未找到 STEP / STP 文件。\n可把 STEP / STP 文件或文件夹拖到本脚本图标上处理。",
        )
        return 1

    print()
    print(f"发现 {len(files)} 个 STEP 文件。")

    t_start = time.perf_counter()

    if args.jobs > 1 and len(files) > 1:
        results = _run_parallel(files, args)
    else:
        results = _run_sequential(files, args)

    total_time = time.perf_counter() - t_start

    _print_summary(results, total_time)
    wait_exit(args.no_prompt)

    failed = sum(1 for r in results if r["status"] == "failed")
    return 1 if failed else 0


if __name__ == "__main__":
    mp.freeze_support()
    sys.exit(main())
