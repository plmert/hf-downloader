# -*- coding: utf-8 -*-
"""
查看 hfd/aria2 的真实下载进度
Windows 上 aria2 会先把文件预占到完整大小，所以资源管理器/hfd 的进度条
看起来是"卡在 90% 不动"，实际还在写数据。这里按磁盘实际分配大小算真实进度。

用法：双击运行；或  python download_progress.py <下载目录>
"""
import ctypes
import os
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DEFAULT = os.path.join(os.path.expanduser("~"), "Downloads", "HuggingFace")


def pick_dir(d):
    """没给目录时：若默认目录下有唯一一个含清单的子仓库，自动用它"""
    if read_manifest(d):
        return d
    subs = [
        os.path.join(d, n)
        for n in sorted(os.listdir(d))
        if os.path.isdir(os.path.join(d, n)) and read_manifest(os.path.join(d, n))
    ] if os.path.isdir(d) else []
    if len(subs) == 1:
        return subs[0]
    if len(subs) > 1:
        print("默认目录下有多个仓库，请指定其中一个：")
        for s in subs:
            print("  " + s)
        return None
    return d


def alloc(p):
    """文件真实占用的磁盘字节数（sparse 文件也准）"""
    try:
        high = ctypes.c_ulong(0)
        low = ctypes.windll.kernel32.GetCompressedFileSizeW(
            ctypes.c_wchar_p(p), ctypes.byref(high))
        v = (high.value << 32) + low
        return v if 0 <= v <= 1 << 45 else 0
    except Exception:
        return 0


def read_manifest(d):
    """hfd 清单：size<TAB>path"""
    out = []
    for name in ("manifest", "manifest.partial"):
        p = os.path.join(d, ".hfd", name)
        if not os.path.exists(p):
            continue
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.rstrip("\n")
                if "\t" not in line:
                    continue
                s, path = line.split("\t", 1)
                try:
                    out.append((path, int(s)))
                except Exception:
                    pass
        if out:
            break
    return out


def fmt(b):
    b = float(b)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(b) < 1024:
            return "%.2f %s" % (b, u)
        b /= 1024.0
    return "%.2f PB" % b


def main():
    d = sys.argv[1] if len(sys.argv) > 1 else pick_dir(DEFAULT)
    if not d:
        return
    if not os.path.isdir(d):
        print("目录不存在：%s" % d)
        return
    files = read_manifest(d)
    if not files:
        print("没找到 .hfd/manifest 清单：%s" % d)
        return

    def snap():
        return {p: alloc(os.path.join(d, *p.split("/"))) for p, _ in files}

    a = snap()
    total_need = sum(s for _, s in files)
    done_a = sum(min(a[p], s) for p, s in files)
    print("目录：%s" % d)
    print("文件：%d 个，总计 %s" % (len(files), fmt(total_need)))
    print("正在下载中，采样 6 秒计算速度...")
    time.sleep(6)
    b = snap()
    done_b = sum(min(b[p], s) for p, s in files)
    sp = (done_b - done_a) / 6.0

    print("")
    print("%-58s %10s %10s %8s" % ("文件", "已写入", "总大小", "进度"))
    print("-" * 92)
    for p, need in sorted(files, key=lambda x: -x[1]):
        got = min(b[p], need)
        print("%-58s %10s %10s %7.1f%%" % (
            p.split("/")[-1][:56], fmt(got), fmt(need), got * 100.0 / need))
    print("-" * 92)
    pct = done_b * 100.0 / total_need if total_need else 0
    print("合计 %s / %s   (%.1f%%)   速度 %.2f MB/s" % (
        fmt(done_b), fmt(total_need), pct, sp / 1048576.0))
    if sp > 1024:
        left = (total_need - done_b) / sp
        print("剩余约 %d 分 %02d 秒" % (left // 60, left % 60))
    done_n = sum(1 for p, s in files if b[p] >= s)
    print("已完成文件：%d / %d" % (done_n, len(files)))
    if done_n == len(files):
        print("全部完成！")


if __name__ == "__main__":
    main()
    if len(sys.argv) == 1:
        try:
            input("\n按回车退出...")
        except (EOFError, KeyboardInterrupt):
            # 管道/脚本调用时没有可读的 stdin，不该因此抛异常
            pass
