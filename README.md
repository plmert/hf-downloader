# HuggingFace 并发下载器

一个带界面的 HF 仓库下载器：**多文件并发 + 单文件多线程 + 真断点续传**，国内默认走 hf-mirror 镜像。

专治 `huggingface-cli download` 的几个老毛病——单线程慢、断了要重下、进度条看着不动、私有仓库还要配一堆环境变量。

```
多文件并发 4 路 × 单文件 8 线程  →  实测 35–53 MB/s（国内，走镜像）
```

---

## 为什么不用官方脚本

| 痛点 | 官方 `huggingface-cli` | 本项目 |
|---|---|---|
| 下载速度 | 单线程 | 多文件并发 + 单文件分块多线程 |
| 断点续传 | 有，但中断后容易从头来 | 按字节偏移续传，暂停/崩溃/断网后接着下 |
| 重跑同一仓库 | 重新校验一遍 | 已完成文件直接跳过，只补没下完的 |
| 国内网络 | 需要自己配 `HF_ENDPOINT` | 界面里一键切 hf-mirror |
| 进度显示 | 看着卡住不动 | 独立进度查看器，按磁盘真实占用算 |
| 私有/门控仓库 | 环境变量 | 界面填 token |

---

## 特性

1. **多文件并发**——同时下 N 个文件（默认 4），适合分片 GGUF、数据集这种一堆小文件的仓库
2. **单文件多线程分块**——单个大文件切成多段并行拉（默认 8 线程），适合几 GB 的 `safetensors`
3. **真断点续传**——暂停、崩溃、断网后重开，从已下载位置继续，不从头再来
4. **已完成文件自动跳过**——重跑同一仓库只补没下完的
5. **链接过期自动重解析**——HF 的 `resolve` 链接会 302 到带签名的 CDN，过期后自动回源拿新地址
6. **单连接失败自动重试**——最多 10 次，指数退避
7. **国内镜像默认开启**——`hf-mirror.com`，官网慢时一键切换
8. **不做磁盘预分配**——避开 Windows NTFS 写大文件时的"假死"

---

## 快速开始

### 1. 装依赖

只需要 `requests`：

```bash
python -m pip install requests
```

> 界面是 tkinter，Windows 官方 Python 安装包默认自带，不用另装。

### 2. 运行

**方式一：双击** `start-downloader.bat`

**方式二：命令行**

```bash
python hf_dl.py
```

填仓库 ID（如 `Qwen/Qwen2.5-7B-Instruct`），选镜像，点开始。

### 3. 只想下部分文件

在「只下载」里填通配符，空格分隔：

```
*.gguf                              # 只要 GGUF
diffusion_models/*.safetensors      # 只要某子目录下的
```

「排除」同理。两者可以配合用：先 `*` 全下，再排除掉不用的分片。

---

## 中文网络环境怎么配

### 镜像（默认已开）

```py
MIRRORS = {
    "hf-mirror 国内镜像（推荐）": "https://hf-mirror.com",
    "HuggingFace 官网": "https://huggingface.co",
}
```

`hf-mirror.com` 是社区维护的镜像站。它能解决**下载**，但解决不了**认证**——gated 仓库仍然需要 token（见下）。

### 需要走代理时

程序用的是 `requests`，会读系统环境变量。开跑前设置：

```bash
# Windows cmd
set HTTPS_PROXY=http://127.0.0.1:7890

# PowerShell
$env:HTTPS_PROXY="http://127.0.0.1:7890"
```

**镜像和代理通常只需要一个。** 两个都开反而容易因为 CDN 域名解析绕圈而变慢——先只用镜像，慢了再换代理。

---

## 私有 / 门控仓库

在界面「HF Token」里填，或者在 [hf.co/settings/tokens](https://hf.co/settings/tokens) 生成一个 read 权限的 token。

> ⚠️ **填完点保存，token 会明文存进 `hf_dl_config.json`。** 这个文件已在 `.gitignore` 里，**别提交、别打包、别截图**。要分享配置就把 `token` 字段清空。

**遇到 403 / gated repo**，通常不是 token 的问题，而是你**还没在网页上同意该仓库的许可协议**。先去模型页面点一下 "Agree and access repository"，再重试。

**遇到 401**，是 token 无效或已撤销——重新生成一个。

---

## 为什么进度看起来"卡在 90%"

Windows 下下载大文件时，写入会先占据空间，资源管理器显示的大小会提前跳到接近完整大小，看起来像卡住了，其实还在写。

`download_progress.py` 用 `GetCompressedFileSizeW` 读**磁盘真实分配字节数**（sparse 文件也准），并采样 6 秒算出真实速度与剩余时间：

```bash
python download_progress.py "D:\下载目录\某仓库"
```

不带参数时，默认看 `~/Downloads/HuggingFace` 下的仓库（只有一个会自动选中，多个会列出来让你挑）。

它读的是 `.hfd/manifest` 清单——所以同时兼容 `hfd` 这类基于 aria2 的下载器。

---

## 线程数怎么调

界面里两个数：**文件并发**（同时下几个文件）和**单文件线程**（一个文件切几段）。

经验值：

| 情况 | 文件并发 | 单文件线程 |
|---|---|---|
| 一堆小文件（数据集、分片 GGUF） | 4–8 | 2–4 |
| 单个大文件（几 GB safetensors） | 1 | 8–16 |
| 磁盘是机械盘 | 2–3 | 4–8 |

**默认的 4 × 8 不是最优，是安全值。** 线程开太高的瓶颈通常在磁盘而不是带宽——机械盘尤其明显，会听到硬盘狂响但速度不涨。往上调之前先看一眼任务管理器的磁盘占用。

---

## 文件结构

```
hf_dl.py                       主程序（GUI + 下载引擎）
download_progress.py           真实进度查看器
start-downloader.bat           双击启动
check-progress.bat             双击看进度
hf_dl_config.example.json      配置模板（无 token）
```

首次运行会生成 `hf_dl_config.json` 记住上次填的内容（已在 `.gitignore` 里）。

> **为什么文件名和 bat 提示都是英文？** 因为 `.bat` 由 Windows 按本机代码页（中文系统是 GBK）解释，一旦文件被转成 UTF-8，双击就是乱码。所以启动脚本刻意保持纯 ASCII——中文说明全在 README 里，不放进 bat。

---

## 不包含什么

- **不打包 `aria2c.exe`**。本项目用自己的多线程引擎，不需要 aria2。如果你另外想用 `hfd` 之类的脚本，请自行从其官方渠道获取 aria2（GPL 授权，本仓库不代为分发）。
- 不做模型转换、不做格式校验、不碰 ComfyUI —— 它只负责**把文件完整地拉下来**。

---

## License

MIT
