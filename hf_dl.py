# -*- coding: utf-8 -*-
"""
HuggingFace 仓库并发下载器
================================================
官方 huggingface-cli 没有多线程、卡住后断点也难续传，这个工具补上：

  1. 多文件并发：同时下 N 个文件（默认 4），适合分片 GGUF / 数据集
  2. 单文件多线程分块：单个大文件切成多段并行拉（默认 8 线程），
     适合几 GB 的 safetensors
  3. 断点续传：暂停、崩溃、断网后重开，从已下载位置继续，绝不从头再来
  4. 已完成文件自动跳过：重跑同一仓库只补没下完的
  5. 链接过期自动重解析：HF 的 resolve 链接会 302 到带签名的 CDN，
     过期后自动回源拿新地址继续下
  6. 单连接失败自动重试（最多 10 次，指数退避）
  7. 国内镜像默认开启：hf-mirror.com，官网慢时一键切换
  8. 不做磁盘预分配：避开 Windows NTFS 写大文件时的"假死"

用法：双击运行，填仓库 ID（如 Qwen/Qwen2.5-7B-Instruct）即可。
"""

import os
import re
import sys
import json
import math
import time
import fnmatch
import shutil
import threading
from urllib.parse import quote

try:
    import requests
except ImportError:
    requests = None

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except ImportError:
    tk = None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
CHUNK = 1 << 18          # 256KB
SPLIT_MIN = 8 << 20      # 小于 8MB 不分块
PART_MIN = 4 << 20       # 每块至少 4MB，避免线程数虚高

MIRRORS = {
    "hf-mirror 国内镜像（推荐）": "https://hf-mirror.com",
    "HuggingFace 官网": "https://huggingface.co",
}

BG = "#F5F4FA"
CARD = "#FFFFFF"
PRIMARY = "#6C4CF1"
PRIMARY_D = "#5739D6"
TEXT = "#1F1B2E"
SUB = "#6B6780"
LINE = "#E7E4F5"


class HFSession(requests.Session):
    """重定向到 CDN 后保留 Authorization（requests 默认会剥掉）"""

    def __init__(self, token=None, endpoint=""):
        super().__init__()
        self._auth = ("Bearer %s" % token.strip()) if token and token.strip() else None
        self.endpoint = endpoint.rstrip("/")
        self.headers.update({
            "User-Agent": UA,
            "Accept": "*/*",
        })
        if self._auth:
            self.headers["Authorization"] = self._auth

    def rebuild_auth(self, prepared_request, response):
        super().rebuild_auth(prepared_request, response)
        if self._auth:
            prepared_request.headers["Authorization"] = self._auth


class FileDownloader:
    """单个文件的多线程分块下载 + 断点续传"""

    def __init__(self, url, dest, size, threads, session, log, stop_event):
        self.orig_url = url
        self.dest = dest
        self.size = size or 0
        self.threads = max(1, int(threads))
        self.session = session
        self.log = log
        self.stop_event = stop_event

        self.final_url = None
        self.supports_range = False
        self.range_unsupported = False
        self.parts = []
        self.ranges = []
        self.error = None
        self.done_flag = False
        self.finished = False      # 该文件的任务线程是否已结束
        self.lock = threading.Lock()
        self.rlock = threading.Lock()
        self._threads = []

    # ---------- 路径 ----------
    def _meta_path(self):
        return self.dest + ".hfmeta"

    def _part_path(self, i):
        return "%s.hfpart%03d" % (self.dest, i)

    # ---------- 元信息 ----------
    def resolve(self):
        """跟随 302 拿真实 CDN 地址，并确认是否支持 Range"""
        r = self.session.get(self.orig_url, headers={"Range": "bytes=0-0"},
                             stream=True, allow_redirects=True, timeout=(15, 60))
        try:
            if r.status_code in (401, 403):
                raise RuntimeError(
                    "无权访问（%s）。若为门控/私有仓库，请在「HF Token」框填入有读取权限的 Token。"
                    % r.status_code)
            if r.status_code == 404:
                raise RuntimeError("文件不存在（404）：%s" % os.path.basename(self.dest))
            r.raise_for_status()
            self.final_url = r.url
            self.supports_range = (r.status_code == 206) or \
                (r.headers.get("Accept-Ranges", "").lower() == "bytes")
            cr = r.headers.get("Content-Range")
            if cr and "/" in cr:
                try:
                    self.size = int(cr.rsplit("/", 1)[1])
                except Exception:
                    pass
        finally:
            r.close()
        return self.final_url

    def _re_resolve(self):
        with self.rlock:
            try:
                self.resolve()
                return True
            except Exception as e:
                self.log("    重新解析失败：%s" % e)
                return False

    def save_meta(self):
        try:
            with open(self._meta_path(), "w", encoding="utf-8") as f:
                json.dump({
                    "url": self.orig_url,
                    "size": self.size,
                    "ranges": self.ranges,
                    "parts": self.parts,
                    "ts": time.time(),
                }, f)
        except Exception:
            pass

    def load_meta(self):
        try:
            with open(self._meta_path(), "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            return False
        if d.get("url") != self.orig_url or d.get("size") != self.size:
            return False
        if not d.get("ranges") or len(d.get("ranges", [])) != len(d.get("parts", [])):
            return False
        self.ranges = [tuple(x) for x in d["ranges"]]
        self.parts = list(d["parts"])
        return True

    def has_meta(self):
        return os.path.exists(self._meta_path())

    def clear_meta(self):
        for p in (self._meta_path(),):
            try:
                os.remove(p)
            except Exception:
                pass

    def _clean_parts(self):
        pre = os.path.basename(self.dest) + ".hfpart"
        d = os.path.dirname(self.dest)
        if not os.path.isdir(d):
            return
        for fn in os.listdir(d):
            if fn.startswith(pre):
                try:
                    os.remove(os.path.join(d, fn))
                except Exception:
                    pass

    # ---------- 下载 ----------
    def prepare(self, resume=True):
        """确定分块方案；返回 True 表示需要下载，False 表示已完成/跳过"""
        if self.size and os.path.exists(self.dest) and \
                os.path.getsize(self.dest) == self.size:
            self.done_flag = True
            return False
        self.resolve()
        if resume and self.load_meta():
            self.log("    发现断点记录，续传（%s）" % os.path.basename(self.dest))
        else:
            self._clean_parts()
            self.clear_meta()
            self.parts = []
            self._plan()
        os.makedirs(os.path.dirname(self.dest), exist_ok=True)
        return True

    def _plan(self):
        n = 1
        if self.size and self.supports_range and self.threads > 1:
            n = min(self.threads, max(1, self.size // PART_MIN + 1))
        if n <= 1 or not self.size:
            self.ranges = [(0, (self.size - 1) if self.size else 0)]
        else:
            chunk = int(math.ceil(self.size / float(n)))
            self.ranges = []
            for i in range(n):
                s = i * chunk
                e = min(self.size - 1, (i + 1) * chunk - 1)
                if s > e:
                    break
                self.ranges.append((s, e))
        if len(self.parts) != len(self.ranges):
            self.parts = [0] * len(self.ranges)

    def start(self):
        self._threads = []
        single = len(self.ranges) == 1
        for i, (s, e) in enumerate(self.ranges):
            t = threading.Thread(target=self._worker, args=(i, s, e, single),
                                 daemon=True)
            t.start()
            self._threads.append(t)

    def _worker(self, i, start, end, single):
        path = self.dest if single else self._part_path(i)
        need = (end - start + 1) if self.size else 0
        attempt = 0
        while not self.stop_event.is_set() and attempt < 10:
            if need and self.parts[i] >= need:
                return
            attempt += 1
            offset = start + (self.parts[i] if self.size else 0)
            headers = {}
            if self.size:
                headers["Range"] = "bytes=%d-%d" % (offset, end) if not single \
                    else "bytes=%d-" % offset
            try:
                r = self.session.get(self.final_url or self.orig_url, headers=headers,
                                     stream=True, timeout=(15, 60))
                if r.status_code in (401, 403, 404) and attempt <= 3:
                    r.close()
                    self._re_resolve()
                    time.sleep(1)
                    continue
                if r.status_code == 200 and self.size and headers.get("Range"):
                    # 服务器忽略 Range：本文件退化为顺序单线程
                    r.close()
                    with self.lock:
                        if not self.range_unsupported:
                            self.range_unsupported = True
                            self.log("    服务器不支持分片，该文件改为单线程续传。")
                        self.ranges = [(0, self.size - 1)]
                        self.parts = [0]
                        self._clean_parts()
                    if i != 0:
                        return
                    single = True
                    path = self.dest
                    self._single_stream(path)
                    return
                r.raise_for_status()
                mode = "ab" if (self.parts[i] and os.path.exists(path)) else "wb"
                if mode == "wb":
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, mode) as f:
                    for buf in r.iter_content(CHUNK):
                        if self.stop_event.is_set():
                            break
                        if buf:
                            f.write(buf)
                            with self.lock:
                                self.parts[i] += len(buf)
                r.close()
                if not need:      # 服务器未给长度，线程自然结束即完成
                    return
            except Exception as e:
                self.log("    线程%d 中断：%s（第%d次重试）" % (i + 1, e, attempt))
                time.sleep(min(10, attempt * 2))

        if need and self.parts[i] < need and not self.stop_event.is_set():
            self.error = "线程%d 反复失败，已保存进度，点「继续」可接着下" % (i + 1)
            self.stop_event.set()

    def _single_stream(self, path):
        done = self.parts[0] if self.parts else 0
        while not self.stop_event.is_set() and (not self.size or done < self.size):
            headers = {"Range": "bytes=%d-" % done} if done else {}
            try:
                r = self.session.get(self.final_url or self.orig_url, headers=headers,
                                     stream=True, timeout=(15, 120))
                r.raise_for_status()
                mode = "ab" if done else "wb"
                if mode == "wb":
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, mode) as f:
                    for buf in r.iter_content(CHUNK):
                        if self.stop_event.is_set():
                            break
                        if buf:
                            f.write(buf)
                            with self.lock:
                                done += len(buf)
                                self.parts[0] = done
                r.close()
            except Exception as e:
                self.log("    中断：%s（已保存进度）" % e)
                self.stop_event.set()
                return

    # ---------- 状态 ----------
    def progress(self):
        return sum(self.parts) if self.parts else 0

    def is_alive(self):
        return any(t.is_alive() for t in self._threads)

    def is_complete(self):
        if self.done_flag:
            return True
        if self.error or not self.ranges:
            return False
        if self.size:
            if os.path.exists(self.dest) and os.path.getsize(self.dest) == self.size:
                return True
            return all(self.parts[i] >= (e - s + 1)
                       for i, (s, e) in enumerate(self.ranges))
        return (not self.is_alive()) and self.progress() > 0

    def finalize(self):
        """分块合并为最终文件"""
        if len(self.ranges) > 1:
            with open(self.dest, "wb") as o:
                for i in range(len(self.ranges)):
                    p = self._part_path(i)
                    if os.path.exists(p):
                        with open(p, "rb") as f:
                            shutil.copyfileobj(f, o, 1 << 20)
                        os.remove(p)
        self.clear_meta()
        self.done_flag = True

    def pause(self):
        for t in self._threads:
            t.join(timeout=10)
        if not self.done_flag:
            self.save_meta()


class RepoDownloader:
    """仓库级调度：列文件 -> 过滤 -> 并发下载 -> 汇总进度"""

    def __init__(self, repo_id, outdir, repo_type="model", revision="main",
                 endpoint=None, token=None, file_workers=4, threads=8,
                 include=None, exclude=None, log=None, dest_suffix=""):
        self.repo_id = (repo_id or "").strip().strip("/")
        self.outdir = outdir
        self.repo_type = repo_type
        self.revision = (revision or "main").strip()
        self.endpoint = (endpoint or MIRRORS["hf-mirror 国内镜像（推荐）"]).rstrip("/")
        self.token = token
        self.file_workers = max(1, int(file_workers))
        self.threads = max(1, int(threads))
        self.include = include or []
        self.exclude = list(exclude or [])
        self.dest_suffix = dest_suffix or ""
        if ".git*" not in self.exclude:      # .gitattributes 等没必要下
            self.exclude.append(".git*")
        self.log = log or (lambda m, t=None: None)

        self.session = HFSession(token, self.endpoint)
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.files = []          # [(rel_path, size)]
        self.tasks = []          # FileDownloader
        self.pending = []
        self.finished_bytes = 0  # 已完成文件累计
        self.skipped = 0
        self.error = None
        self.started = False

    # ---------- 文件列表 ----------
    def _api_url(self):
        kind = "datasets" if self.repo_type == "dataset" else "models"
        return "%s/api/%s/%s/revision/%s" % (
            self.endpoint, kind, self.repo_id, quote(self.revision, safe=""))

    def fetch_list(self):
        url = self._api_url()
        self.log("正在获取文件列表：%s" % url)
        r = self.session.get(url, params={"blobs": "true"}, timeout=(15, 60))
        if r.status_code == 401 or r.status_code == 403:
            raise RuntimeError("无权访问该仓库（%s），请检查仓库名或填写 HF Token。"
                               % r.status_code)
        if r.status_code == 404:
            raise RuntimeError("仓库不存在或无权访问（404）：%s" % self.repo_id)
        r.raise_for_status()
        data = r.json()
        sibs = data.get("siblings") or []
        out = []
        for s in sibs:
            name = s.get("rfilename")
            if not name:
                continue
            size = s.get("size") or 0
            try:
                size = int(size)
            except Exception:
                size = 0
            out.append((name, size))
        if not out:
            raise RuntimeError("没拿到文件列表，可能是仓库为空或接口返回异常。")
        # 过滤
        kept = []
        for name, size in out:
            if self.exclude and any(fnmatch.fnmatch(name, p) for p in self.exclude):
                continue
            if self.include and not any(fnmatch.fnmatch(name, p) for p in self.include):
                continue
            kept.append((name, size))
        if not kept:
            raise RuntimeError(
                "过滤后没有匹配到任何文件（仓库共 %d 个文件）。\n"
                "   当前「只下载」：%s\n   当前「排除」：%s\n"
                "请清空或修改这两个输入框后重新开始。" % (
                    len(out), " ".join(self.include) or "(空=全部)",
                    " ".join(self.exclude) or "(无)"))
        self.files = kept
        total = sum(s for _, s in kept)
        self.log("仓库共 %d 个文件，过滤后 %d 个，总大小 %s" % (
            len(out), len(kept), fmt(total)))
        return self.files

    def _file_url(self, rel):
        kind = "datasets" if self.repo_type == "dataset" else ""
        base = self.endpoint + ("/datasets" if kind else "")
        return "%s/%s/resolve/%s/%s" % (
            base, self.repo_id, quote(self.revision, safe=""), quote(rel, safe="/"))

    # ---------- 调度 ----------
    def start(self):
        self.stop_event.clear()
        self.started = True
        self.skipped = 0
        self.finished_bytes = 0
        self.tasks = []
        todo = []
        for rel, size in self.files:
            dest = os.path.join(self.outdir, *rel.split("/"))
            if self.dest_suffix:
                # 写到一个带后缀的新文件名，源文件路径不变。用于「保留损坏的旧文件、
                # 另外下载一份正确的」这种场景。命名如 xxx（新）.safetensors
                base, ext = os.path.splitext(dest)
                dest = base + self.dest_suffix + ext
            if size and os.path.exists(dest) and os.path.getsize(dest) == size:
                self.finished_bytes += size
                self.skipped += 1
                continue
            todo.append((rel, size, dest))
        if self.skipped:
            self.log("跳过已完成的 %d 个文件" % self.skipped)
        self.pending = todo
        self._pump()

    def _pump(self):
        """按并发上限启动文件任务"""
        while self.pending and not self.stop_event.is_set():
            active = len([t for t in self.tasks if not t.finished])
            if active >= self.file_workers:
                break
            rel, size, dest = self.pending.pop(0)
            fd = FileDownloader(self._file_url(rel), dest, size,
                                self.threads, self.session, self.log, self.stop_event)
            self.tasks.append(fd)
            threading.Thread(target=self._run_one, args=(fd, rel, size),
                             daemon=True).start()

    def _run_one(self, fd, rel, size):
        try:
            need = fd.prepare(resume=True)
            if not need:
                with self.lock:
                    self.finished_bytes += size
                return
            self.log("下载 %s（%s）" % (rel, fmt(size) if size else "大小未知"))
            fd.start()
            for t in fd._threads:
                t.join()
            if fd.is_complete():
                fd.finalize()
                with self.lock:
                    self.finished_bytes += (size or fd.progress())
                self.log("完成 %s" % rel, "ok")
            elif not self.stop_event.is_set():
                fd.save_meta()
                if fd.error:
                    self.log("未完成：%s -> %s" % (rel, fd.error), "err")
        except Exception as e:
            fd.save_meta()
            self.log("失败 %s：%s" % (rel, e), "err")
        finally:
            fd.finished = True
            if not self.stop_event.is_set():
                self._pump()

    # ---------- 状态 ----------
    def progress(self):
        done = self.finished_bytes
        for t in self.tasks:
            if not t.done_flag:
                done += t.progress()
        return done, sum(s for _, s in self.files)

    def is_alive(self):
        return any(not t.finished for t in self.tasks) or bool(self.pending)

    def is_complete(self):
        if not self.files:
            return False
        return (not self.is_alive()) and all(
            (os.path.exists(os.path.join(self.outdir, *r.split("/"))) and
             (not s or os.path.getsize(os.path.join(self.outdir, *r.split("/"))) == s))
            for r, s in self.files)

    def stop(self):
        self.stop_event.set()
        for t in self.tasks:
            t.pause()


def fmt(b):
    if not b:
        return "0 B"
    b = float(b)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024:
            return "%.1f %s" % (b, unit)
        b /= 1024.0
    return "%.1f PB" % b


def split_patterns(s):
    """按空格/中英文逗号/分号/顿号拆分通配符，避免中文标点导致匹配不到"""
    return [x for x in re.split(r"[\s,，;；、]+", (s or "").strip()) if x]


try:
    CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "hf_dl_config.json")
except Exception:
    CONFIG = "hf_dl_config.json"


def load_config():
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(d):
    try:
        with open(CONFIG, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------------- GUI ----------------
class App:
    def __init__(self, root):
        self.root = root
        self.rd = None
        self.last = (0, time.time())
        self.speed = 0
        self.running = False
        self.t0 = 0

        root.title("HuggingFace 并发下载器")
        root.geometry("780x720")
        root.configure(bg=BG)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("purple.Horizontal.TProgressbar",
                        troughcolor=LINE, background=PRIMARY,
                        bordercolor=LINE, lightcolor=PRIMARY, darkcolor=PRIMARY)

        tk.Label(root, text="HuggingFace 下载器", font=("Microsoft YaHei UI", 16, "bold"),
                 bg=BG, fg=TEXT).pack(anchor="w", padx=22, pady=(16, 2))
        tk.Label(root, text="多文件并发 + 单文件分块 + 断点续传 + 国内镜像",
                 font=("Microsoft YaHei UI", 9), bg=BG, fg=SUB).pack(anchor="w", padx=22)

        card = tk.Frame(root, bg=CARD, highlightthickness=1, highlightbackground=LINE)
        card.pack(fill="x", padx=22, pady=12)

        # 仓库 ID + 类型 + 分支
        tk.Label(card, text="仓库 ID", font=("Microsoft YaHei UI", 9),
                 bg=CARD, fg=SUB).grid(row=0, column=0, sticky="w", padx=14, pady=(12, 2))
        self.repo_var = tk.StringVar()
        tk.Entry(card, textvariable=self.repo_var, font=("Consolas", 10), relief="solid",
                 bd=1, highlightthickness=1, highlightcolor=PRIMARY,
                 highlightbackground="#DDD9EE").grid(row=1, column=0, columnspan=4,
                                                     sticky="ew", padx=14, ipady=5)
        card.columnconfigure(0, weight=1)

        tk.Label(card, text="类型", font=("Microsoft YaHei UI", 9), bg=CARD,
                 fg=SUB).grid(row=2, column=0, sticky="w", padx=14, pady=(10, 2))
        self.type_var = tk.StringVar(value="模型")
        cb1 = ttk.Combobox(card, textvariable=self.type_var, width=8, state="readonly",
                           values=["模型", "数据集"], font=("Microsoft YaHei UI", 9))
        cb1.grid(row=3, column=0, sticky="w", padx=(14, 6))

        tk.Label(card, text="分支/版本", font=("Microsoft YaHei UI", 9), bg=CARD,
                 fg=SUB).grid(row=2, column=1, sticky="w", padx=(10, 2))
        self.rev_var = tk.StringVar(value="main")
        tk.Entry(card, textvariable=self.rev_var, font=("Microsoft YaHei UI", 9),
                 relief="solid", bd=1).grid(row=3, column=1, sticky="ew", padx=(0, 6), ipady=3)

        tk.Label(card, text="镜像", font=("Microsoft YaHei UI", 9), bg=CARD,
                 fg=SUB).grid(row=2, column=2, sticky="w", padx=(10, 2))
        self.mirror_var = tk.StringVar(value=list(MIRRORS)[0])
        cb2 = ttk.Combobox(card, textvariable=self.mirror_var, width=22, state="readonly",
                           values=list(MIRRORS), font=("Microsoft YaHei UI", 9))
        cb2.grid(row=3, column=2, columnspan=2, sticky="ew", padx=(0, 14))

        # Token
        tk.Label(card, text="HF Token（私有/门控仓库必填，hf.co/settings/tokens 获取）",
                 font=("Microsoft YaHei UI", 9), bg=CARD,
                 fg=SUB).grid(row=4, column=0, columnspan=4, sticky="w",
                              padx=14, pady=(10, 2))
        self.token_var = tk.StringVar()
        tk.Entry(card, textvariable=self.token_var, font=("Consolas", 9), relief="solid",
                 bd=1).grid(row=5, column=0, columnspan=4, sticky="ew", padx=14, ipady=4)

        # 目录
        tk.Label(card, text="保存到", font=("Microsoft YaHei UI", 9), bg=CARD,
                 fg=SUB).grid(row=6, column=0, sticky="w", padx=14, pady=(10, 2))
        self.dir_var = tk.StringVar(value=os.path.join(os.path.expanduser("~"),
                                                       "Downloads", "HuggingFace"))
        tk.Entry(card, textvariable=self.dir_var, font=("Microsoft YaHei UI", 9),
                 relief="solid", bd=1).grid(row=7, column=0, columnspan=2,
                                            sticky="ew", padx=(14, 6), ipady=4)
        tk.Button(card, text="浏览", command=self.pick_dir, bg="#EFEDFA", fg=TEXT,
                  relief="flat", bd=0, padx=14, pady=4, cursor="hand2",
                  font=("Microsoft YaHei UI", 9)).grid(row=7, column=2, padx=(0, 6))

        # 过滤
        tk.Label(card, text="只下载（通配符，空格分隔，如 *.gguf；留空=全部）",
                 font=("Microsoft YaHei UI", 9), bg=CARD,
                 fg=SUB).grid(row=8, column=0, columnspan=2, sticky="w",
                              padx=14, pady=(10, 2))
        tk.Label(card, text="排除（如 *.bin *.msgpack）", font=("Microsoft YaHei UI", 9),
                 bg=CARD, fg=SUB).grid(row=8, column=2, columnspan=2, sticky="w",
                                       padx=(10, 2))
        self.inc_var = tk.StringVar()
        self.exc_var = tk.StringVar()
        tk.Entry(card, textvariable=self.inc_var, font=("Microsoft YaHei UI", 9),
                 relief="solid", bd=1).grid(row=9, column=0, columnspan=2,
                                            sticky="ew", padx=(14, 6), ipady=4)
        tk.Entry(card, textvariable=self.exc_var, font=("Microsoft YaHei UI", 9),
                 relief="solid", bd=1).grid(row=9, column=2, columnspan=2,
                                            sticky="ew", padx=(10, 14), ipady=4)

        # 并发
        tk.Label(card, text="并发文件", font=("Microsoft YaHei UI", 9), bg=CARD,
                 fg=SUB).grid(row=10, column=0, sticky="w", padx=14, pady=(10, 0))
        tk.Label(card, text="单文件线程", font=("Microsoft YaHei UI", 9), bg=CARD,
                 fg=SUB).grid(row=10, column=2, sticky="w", padx=(10, 2))
        self.fw_var = tk.StringVar(value="4")
        tk.Spinbox(card, from_=1, to=16, width=4, textvariable=self.fw_var,
                   font=("Microsoft YaHei UI", 9), relief="solid",
                   bd=1).grid(row=10, column=1, sticky="w")
        self.th_var = tk.StringVar(value="8")
        tk.Spinbox(card, from_=1, to=32, width=4, textvariable=self.th_var,
                   font=("Microsoft YaHei UI", 9), relief="solid",
                   bd=1).grid(row=10, column=3, sticky="w")

        btns = tk.Frame(card, bg=CARD)
        btns.grid(row=11, column=0, columnspan=4, sticky="w", padx=14, pady=14)
        self.btn_start = tk.Button(btns, text="开始下载", command=self.on_start,
                                   bg=PRIMARY, fg="white", relief="flat", bd=0,
                                   padx=26, pady=7, cursor="hand2",
                                   font=("Microsoft YaHei UI", 10, "bold"),
                                   activebackground=PRIMARY_D, activeforeground="white")
        self.btn_start.pack(side="left")
        self.btn_pause = tk.Button(btns, text="暂停", command=self.on_pause,
                                   bg="#EFEDFA", fg=TEXT, relief="flat", bd=0,
                                   padx=22, pady=7, cursor="hand2", state="disabled",
                                   font=("Microsoft YaHei UI", 10))
        self.btn_pause.pack(side="left", padx=10)

        self.pb = ttk.Progressbar(root, style="purple.Horizontal.TProgressbar",
                                  orient="horizontal", mode="determinate", length=100)
        self.pb.pack(fill="x", padx=22, pady=(6, 4))
        self.info = tk.Label(root, text="等待中", font=("Microsoft YaHei UI", 9),
                             bg=BG, fg=SUB, anchor="w", justify="left")
        self.info.pack(fill="x", padx=22)

        logf = tk.Frame(root, bg=CARD, highlightthickness=1, highlightbackground=LINE)
        logf.pack(fill="both", expand=True, padx=22, pady=12)
        self.logbox = tk.Text(logf, height=8, font=("Consolas", 9), relief="flat",
                              bg=CARD, fg="#4A4560", wrap="word", bd=6)
        self.logbox.pack(fill="both", expand=True)
        self.logbox.tag_config("ok", foreground="#1E9E63")
        self.logbox.tag_config("err", foreground="#D64545")

        self.say("提示：填仓库 ID 即可，默认走 hf-mirror.com 国内镜像。")
        self.say("只想要某种格式就填「只下载」，例如 *.gguf、*.safetensors，能省掉一半体积。")
        self.say("中断后重开会自动跳过已完成的文件，未完成的从断点继续。")
        self._load_cfg()

    # ---------- 配置记忆 ----------
    def _load_cfg(self):
        c = load_config()
        if not c:
            return
        try:
            if c.get("repo"):
                self.repo_var.set(c["repo"])
            if c.get("repo_type") in ("模型", "数据集"):
                self.type_var.set(c["repo_type"])
            if c.get("revision"):
                self.rev_var.set(c["revision"])
            if c.get("mirror") in MIRRORS:
                self.mirror_var.set(c["mirror"])
            if c.get("dir"):
                self.dir_var.set(c["dir"])
            if c.get("file_workers"):
                self.fw_var.set(c["file_workers"])
            if c.get("threads"):
                self.th_var.set(c["threads"])
            if c.get("include") is not None:
                self.inc_var.set(c["include"])
            if c.get("exclude") is not None:
                self.exc_var.set(c["exclude"])
            if c.get("token"):
                self.token_var.set(c["token"])
            if c.get("repo"):
                self.say("已载入上次的配置：%s，确认后点「开始下载」即可续传。" % c["repo"])
        except Exception:
            pass

    def _save_cfg(self):
        save_config({
            "repo": self.repo_var.get().strip(),
            "repo_type": self.type_var.get(),
            "revision": self.rev_var.get().strip(),
            "mirror": self.mirror_var.get(),
            "dir": self.dir_var.get().strip(),
            "file_workers": self.fw_var.get(),
            "threads": self.th_var.get(),
            "include": self.inc_var.get().strip(),
            "exclude": self.exc_var.get().strip(),
            "token": self.token_var.get().strip(),
        })

    def on_close(self):
        if self.running:
            if not messagebox.askyesno(
                    "确认", "正在下载，关闭会暂停（进度已保存，下次打开可续传）。\n确定关闭吗？"):
                return
            self.running = False
            self._save_cfg()
            if self.rd:
                threading.Thread(target=self.rd.stop, daemon=True).start()
            self.root.after(900, self.root.destroy)
            return
        self._save_cfg()
        self.root.destroy()

    # ---------- 交互 ----------
    def say(self, msg, tag=None):
        ts = time.strftime("%H:%M:%S")

        def _ins():
            self.logbox.insert("end", "[%s] %s\n" % (ts, msg), tag)
            self.logbox.see("end")
        try:
            self.root.after(0, _ins)
        except Exception:
            print("[%s] %s" % (ts, msg))

    def pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.dir_var.get())
        if d:
            self.dir_var.set(d)

    def _build(self):
        repo = self.repo_var.get().strip().strip("/")
        outdir = os.path.join(self.dir_var.get().strip() or ".",
                              repo.split("/")[-1] or "model")
        return RepoDownloader(
            repo_id=repo,
            outdir=outdir,
            repo_type="dataset" if self.type_var.get() == "数据集" else "model",
            revision=self.rev_var.get().strip() or "main",
            endpoint=MIRRORS.get(self.mirror_var.get()),
            token=self.token_var.get().strip(),
            file_workers=int(self.fw_var.get() or 4),
            threads=int(self.th_var.get() or 8),
            include=split_patterns(self.inc_var.get()),
            exclude=split_patterns(self.exc_var.get()),
            log=self.say,
        )

    def on_start(self):
        if not self.repo_var.get().strip():
            messagebox.showwarning("提示", "请先填写仓库 ID，例如 Qwen/Qwen2.5-7B-Instruct")
            return
        self.btn_start.config(state="disabled")
        self.btn_pause.config(state="normal", text="暂停")
        self.running = True
        self.pb["value"] = 0
        self.speed = 0
        self.t0 = time.time()
        self.rd = self._build()
        try:
            os.makedirs(self.rd.outdir, exist_ok=True)
        except Exception as e:
            self.say("无法创建目录：%s" % e, "err")
            self._reset_buttons()
            return
        self.say("保存目录：%s" % self.rd.outdir)
        self._save_cfg()
        threading.Thread(target=self._start_bg, daemon=True).start()

    def _start_bg(self):
        try:
            self.rd.fetch_list()
        except Exception as e:
            self.say("获取文件列表失败：%s" % e, "err")
            self.root.after(0, self._reset_buttons)
            return

        def go():
            self.rd.start()
            self.last = (0, time.time())
            self.tick()
        self.root.after(0, go)

    def on_pause(self):
        if not self.rd:
            return
        if self.running:
            self.running = False
            self.btn_pause.config(text="继续", state="disabled")
            self.say("正在暂停并保存进度...")
            threading.Thread(target=self._do_pause, daemon=True).start()
        else:
            self.running = True
            self.btn_pause.config(text="暂停", state="normal")
            self.btn_start.config(state="disabled")
            self.say("继续下载...")
            self.rd = self._build()
            threading.Thread(target=self._resume_bg, daemon=True).start()

    def _resume_bg(self):
        try:
            self.rd.fetch_list()
        except Exception as e:
            self.say("获取文件列表失败：%s" % e, "err")
            self.root.after(0, self._reset_buttons)
            return

        def go():
            self.rd.start()
            self.last = (self.rd.progress()[0], time.time())
            self.tick()
        self.root.after(0, go)

    def _do_pause(self):
        self.rd.stop()
        self.root.after(0, self._after_pause)

    def _after_pause(self):
        self.btn_pause.config(text="继续", state="normal")
        self.say("已暂停，进度已保存。点「继续」可从断点接着下。")

    def _reset_buttons(self):
        self.btn_start.config(state="normal")
        self.btn_pause.config(state="disabled", text="暂停")
        self.running = False

    def tick(self):
        if not self.rd:
            return
        done, total = self.rd.progress()
        now = time.time()
        dt = now - self.last[1]
        if dt > 0.4:
            inst = (done - self.last[0]) / dt
            self.speed = self.speed * 0.6 + inst * 0.4 if self.speed else inst
            self.last = (done, now)

        pct = (done / float(total) * 100) if total else 0
        self.pb["value"] = min(100, pct)
        eta = ""
        if total and self.speed > 0:
            left = (total - done) / self.speed
            m, s = divmod(int(left), 60)
            eta = "  剩余约 %d分%02d秒" % (m, s) if m else "  剩余约 %d秒" % s
        self.info.config(text="%s / %s   (%.1f%%)   %s/s%s" % (
            fmt(done), fmt(total) or "未知", pct, fmt(int(self.speed)), eta))

        if self.rd.is_complete() and not self.rd.is_alive():
            self.finish()
            return
        if not self.rd.is_alive():
            if not self.running:
                return
            self.say("下载已停止（进度已保存），点「继续」可续传。")
            self._reset_buttons()
            return
        self.root.after(300, self.tick)

    def finish(self):
        cost = time.time() - self.t0 if self.t0 else 0
        self.say("全部完成！耗时 %.1f 秒，目录：%s" % (cost, self.rd.outdir), "ok")
        messagebox.showinfo("完成", "下载完成！\n\n%s" % self.rd.outdir)
        self.pb["value"] = 100
        self.rd = None
        self._reset_buttons()


def main():
    if requests is None:
        sys.stderr.write("缺少 requests 库，请先安装：pip install requests\n")
        sys.exit(1)
    if tk is None:
        sys.stderr.write(
            "当前 Python 没有 tkinter，无法打开图形界面。\n"
            "请改用带 tkinter 的解释器运行，例如：\n"
            "  D:\\AI3D\\miniconda3\\python.exe hf_dl.py\n")
        sys.exit(1)
    root = tk.Tk()
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
