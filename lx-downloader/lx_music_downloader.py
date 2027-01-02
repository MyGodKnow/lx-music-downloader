#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lx_music_downloader.py - 落雪音乐歌单一键下载器

功能：
  1. 读取落雪音乐本地数据库（lx.data.db）或导出歌单（.lxmc/.json）
  2. 通过 Node 桥接服务（lx_url_server.js）+ 音源脚本实时获取播放链接
  3. 并发下载所有歌曲到指定目录，每首都过四重校验

单首歌的下载管线（process_song，由外到内逐级兜底）：
  1. 已存在检查   下载目录里已有“歌手 - 歌名”文件则直接跳过
  2. 原源直查     用数据库记录的平台 ID 请求音源取链接；
                  开启降级时按 高→低 音质逐档尝试（底线 320k，绝不降其下）
  3. 替代源直查   数据库里同名歌曲的其他平台版本（tx/wy/kw/kg 顺序，
                  模糊匹配“歌名（版本后缀）”这类条目）逐个尝试
  4. 按名搜索兜底 不带平台 ID，用“歌手+歌名”跨平台搜索，
                  返回多个候选链接逐个下载实测
  5. 四重校验     每个候选下载后必须全部通过才算成功：
                    时长校验（±15s，防下错歌）
                    版本拦截（伴奏/翻唱/卡拉ok/remix 等关键词）
                    歌手校验（artist 标签与预期一致，防翻唱冒充原唱）
                    音质校验（按文件内容探测：真无损或码率≥320k）
  6. 全部失败的歌曲进入二次重试（倒序音源再来一遍），仍失败写入 failed.txt

用法：
  python lx_music_downloader.py                      # 交互式选择
  python lx_music_downloader.py --list               # 列出歌单
  python lx_music_downloader.py --playlist <id>      # 下载指定歌单
  python lx_music_downloader.py --playlist <id> --quality flac --dir D:/Music --workers 4
  python lx_music_downloader.py --retry-failed D:/Music   # 只补下该目录 failed.txt 里的歌
"""
import argparse
import atexit
import contextlib
import hashlib
import http.client
import ipaddress
import json
import io
import itertools
import os
import re
import shutil
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import queue
import traceback
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from pathlib import Path
import urllib.request
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

# 强制 stdout/stderr 以 UTF-8 输出（errors='replace'）：中文 Windows 下默认用 GBK，
# 打印含 GBK 外字符（如日文「・」U+30FB）会抛 UnicodeEncodeError 使整个程序崩溃。
# 输出由 Tauri 前端优先按 UTF-8 解码（decode_line），强制 UTF-8 不会产生乱码。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, ValueError):
        pass

# ============ 配置 ============
DEFAULT_DB = os.path.join(os.environ.get('APPDATA', ''), 'lx-music-desktop', 'LxDatas', 'lx.data.db')
# 冻结后的 EXE：资源从临时目录读取，用户数据仍写在 EXE 所在目录。
RESOURCE_DIR = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))
URL_SERVER = os.path.join(RESOURCE_DIR, 'lx_url_server.js')
# 冻结版默认下载到用户「音乐」文件夹（引擎 EXE 藏在 AppData，下载不该去那里）；
# 开发模式仍下载到脚本目录下的 downloads/。
if getattr(sys, 'frozen', False):
    DOWNLOAD_DIR = os.path.join(os.path.expanduser('~'), 'Music', '落雪音乐下载')
else:
    DOWNLOAD_DIR = os.path.join(APP_DIR, 'downloads')
BUNDLED_NODE = os.path.join(RESOURCE_DIR, 'node', 'node.exe')

# 模拟包仅隔离下载器自己的设置和音源。落雪桌面版的数据始终按系统目录探测。
DOWNLOADER_DIR = os.environ.get('LX_DOWNLOADER_PREVIEW_DIR') or os.environ.get('APPDATA', APP_DIR)
USER_SOURCES_DIR = os.path.join(DOWNLOADER_DIR, 'lx-downloader-sources')

# Node 权限模型（--permission）可用性缓存。
# None = 尚未探测；True = 可用；False = 该环境不支持，已回退到无隔离模式。
# 音源脚本是第三方代码且 vm 可被逃逸，--permission 是进程级的兜底防线。
_NODE_PERMISSION_SUPPORTED = None

# 传给 Node 音源进程的环境变量白名单（**必须大写**：Windows 环境变量名不区分大小写，
# 用原样大小写比较会漏掉 SYSTEMROOT 这类以全大写存在的变量，导致 Node 起不来）。
#
# 背景：音源脚本可通过 vm 逃逸读到 process.env。若继承全部环境变量，
# 用户的各类 API key / 许可证路径 / 会话信息会直接暴露给第三方脚本。
# 这份白名单只保留：Node 运行必需的系统变量 + 音源可能用到的代理/时区设置。
# 带用户名或密码的代理地址会在 build_sandbox_env 中整项丢弃，避免代理凭据被
# 音源脚本通过 process.env 读走；NODE_TLS_REJECT_UNAUTHORIZED 也不传递，
# 防止子进程借环境变量关闭证书校验。
# 实测（71 项 → 35 项）音源取链功能完全正常。
_SANDBOX_ENV_KEYS = frozenset(s.upper() for s in (
    # —— Node / Windows 运行必需 ——
    'PATH', 'PATHEXT', 'COMSPEC', 'OS', 'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE',
    'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'USERPROFILE',
    'HOMEDRIVE', 'HOMEPATH', 'USERNAME', 'USERDOMAIN', 'COMPUTERNAME',
    'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'PROCESSOR_IDENTIFIER',
    'PROCESSOR_LEVEL', 'PROCESSOR_REVISION',
    'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMW6432',
    'COMMONPROGRAMFILES', 'COMMONPROGRAMFILES(X86)', 'COMMONPROGRAMW6432',
    'ALLUSERSPROFILE', 'PUBLIC', 'SESSIONNAME', 'LOGONSERVER',
    # —— 音源可能依赖的网络/区域设置 ——
    'TZ', 'LANG', 'NO_COLOR',
    'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY',
    'http_proxy', 'https_proxy', 'no_proxy',
))

_PROXY_ENV_KEYS = frozenset((
    'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY',
))


def _proxy_env_value_is_safe(value):
    """代理地址不含用户信息时才允许传给音源子进程。

    代理凭据（user:pass@host）不能进入不受信任的音源脚本可读的环境：
    音源脚本可以通过 vm 逃逸读取 process.env。带凭据的整项丢弃，
    而不是只删掉密码，避免留下半截地址造成误导。
    """
    text = str(value or '').strip()
    if not text:
        return True
    if '://' in text:
        try:
            parts = urlsplit(text)
        except ValueError:
            return False
        if parts.username is not None or parts.password is not None:
            return False
        return '@' not in parts.netloc
    # 少数代理工具接受 user:pass@host:port 这种不带协议头的写法。
    return '@' not in text


def build_sandbox_env():
    """构造传给 Node 音源进程的最小环境变量集合。

    只保留白名单内的变量，其余（API key、许可证路径、会话 ID 等）一律不传。
    带凭据的代理变量整项丢弃；关闭 TLS 校验的变量不在白名单内。
    保留变量名原有大小写，避免 Windows 上某些程序对大小写敏感。
    """
    env = {}
    for k, v in os.environ.items():
        upper = k.upper()
        if upper not in _SANDBOX_ENV_KEYS:
            continue
        if upper in _PROXY_ENV_KEYS and not _proxy_env_value_is_safe(v):
            continue
        env[k] = v
    return env

# 落雪音乐数据库候选路径：官方版 / 便携版 / 不同 fork / 历史版本，
# 保证不同安装方式的用户都能自动识别到歌单。
DB_PATH_CANDIDATES = [
    DEFAULT_DB,
    os.path.join(os.environ.get('APPDATA', ''), 'lx-music-desktop', 'LxDatas', 'lx.data.db.0'),
    os.path.join(os.environ.get('APPDATA', ''), 'lx-music-desktop', 'lx.data.db'),
    os.path.join(os.environ.get('APPDATA', ''), 'lx-music-desktop', 'LxDatas', 'user_api.json'),
    os.path.join(os.environ.get('APPDATA', ''), '洛雪音乐', 'LxDatas', 'lx.data.db'),
    os.path.join(os.environ.get('LOCALAPPDATA', ''), 'lx-music-desktop', 'LxDatas', 'lx.data.db'),
    os.path.join(os.environ.get('LOCALAPPDATA', ''), 'lx-music-desktop', 'lx.data.db'),
    r'C:\lx-music\LxDatas\lx.data.db',
    r'D:\lx-music\LxDatas\lx.data.db',
    r'D:\落雪音乐\LxDatas\lx.data.db',
]


def probe_db_readable(path, *, require_playlists=False):
    """实测一个数据库是否真的能只读打开：返回 (可用, 原因)。

    为什么不能只判断 os.path.exists：文件存在但打不开的情况很常见——
      * 安全软件拦截本进程读该目录（本项目实测过引擎被单独拦截）；
      * OneDrive 等同步工具的「仅云端占位」文件，本地没有内容；
      * 文件是 0 字节或已损坏，SQLite 打开后查询失败；
      * 被其它进程以独占方式占用。
    这些在 exists 看来都是「存在」，用户却会收到一句莫名其妙的
    「未能解析到歌单」。这里真的打开一次并查一句，把真实原因带出来。
    """
    try:
        if not os.path.exists(path):
            return False, '文件不存在'
    except OSError as exc:
        return False, f'无法访问: {exc}'
    try:
        if os.path.getsize(path) == 0:
            return False, '文件是 0 字节（可能是未下载完的占位文件）'
    except OSError as exc:
        return False, f'无法读取文件大小: {exc}'
    try:
        conn = _connect_db_ro(path)
    except Exception as exc:
        return False, f'打不开（{exc}）'
    try:
        if require_playlists:
            # 检查列歌单实际依赖的表和字段，避免遍历数据或把其他 SQLite 文件当成歌单。
            conn.execute('SELECT id, name, position FROM my_list LIMIT 0')
            conn.execute('SELECT listId FROM my_list_music_info_order LIMIT 0')
        else:
            conn.execute('SELECT 1').fetchone()
        return True, ''
    except Exception as exc:
        return False, f'能打开但查询失败（{exc}）'
    finally:
        try:
            conn.close()
        except Exception:
            pass


def detect_database_with_report(explicit=None):
    """探测数据库，同时给出每个候选的可用性报告。

    返回 (可用路径或 None, 报告列表)；报告项为
    {'path': 路径, 'exists': 是否存在, 'ok': 是否可用, 'reason': 原因, 'explicit': 是否用户指定}。
    上层用它把「为什么一个都用不了」印成可读清单，而不是一句「未能解析」。
    """
    report = []
    if explicit:
        p = str(explicit).strip()
        if p.lower().endswith(('.lxmc', '.json', '.txt', '.csv')):
            # 导入文件不探测可读性：交给 load_lxmc_playlists 处理
            return p, [{'path': p, 'exists': True, 'ok': True, 'reason': '导入文件', 'explicit': True}]
        ok, reason = probe_db_readable(p, require_playlists=True)
        report.append({'path': p, 'exists': os.path.exists(p), 'ok': ok,
                       'reason': reason, 'explicit': True})
        if ok:
            return p, report
    for cand in DB_PATH_CANDIDATES:
        if not cand:
            continue
        if any(r['path'] == cand for r in report):
            continue
        ok, reason = probe_db_readable(cand, require_playlists=True)
        if not os.path.exists(cand):
            # 不存在的候选不必全列出来（列表里本来就有十几个），
            # 只有「存在但用不了」才值得占一行说明。
            continue
        report.append({'path': cand, 'exists': True, 'ok': ok,
                       'reason': reason, 'explicit': False})
        if ok:
            return cand, report
    return None, report


def format_db_report(report):
    """把探测报告拼成给用户看的清单（多行字符串）。"""
    if not report:
        return '没有找到任何候选数据库文件。'
    lines = []
    for item in report:
        tag = '可用' if item.get('ok') else '不可用'
        # 措辞要准：explicit 既可能是命令行 --db，也可能是上次保存的配置，
        # 写成「你指定的」会让用户以为是自己填错了路径。
        mark = '（当前配置）' if item.get('explicit') else ''
        reason = item.get('reason') or ''
        lines.append(f'  [{tag}] {item.get("path")}{mark}' + (f' — {reason}' if reason else ''))
    return '\n'.join(lines)


def detect_database(explicit=None):
    """自动探测落雪音乐数据库路径。
    优先使用显式指定；否则依次探测候选路径（含便携版、fork、扩展名 .db.0 等）。
    返回存在的数据库路径；找不到时返回 None 并给出候选位置提示。"""
    path, _report = detect_database_with_report(explicit)
    return path

QUALITY_OPTIONS = {
    '1': ('128k', '标准'),
    '2': ('192k', '较高'),
    '3': ('320k', '高品质'),
    '4': ('flac', '无损'),
    '5': ('flac24bit', 'Hi-Res'),
}
QUALITY_LABELS = {value[0]: value[1] for value in QUALITY_OPTIONS.values()}

# 单首歌的总时间预算（秒）。超预算就放弃这首歌并记入 failed.txt。
#
# 依据：正常歌曲从取链到落盘约 10-60s；而失败歌曲会走
# 「多个候选源 × 多个音质档 × 每源 20s 超时」+「按名搜索 30s 预算」，
# 实测累积到 200-400s。这段时间足够其它 5-8 首正常歌曲完成，
# 让一首失败歌独占并发位是纯浪费。
SONG_TIME_BUDGET = 90
SEARCH_TIME_BUDGET = 20

DOWNLOAD_STOP_EVENT = threading.Event()

# 本次任务累计下载字节数（多线程写）。进度事件用它算「实时速率」：
# 用「已完成首数 / 已用时间」只能得到平均速度，看不出当前是否卡住。
_BYTES_DOWNLOADED = 0
_BYTES_LOCK = threading.Lock()


def add_downloaded_bytes(n):
    """累加已下载字节（线程安全）。"""
    global _BYTES_DOWNLOADED
    if n <= 0:
        return
    with _BYTES_LOCK:
        _BYTES_DOWNLOADED += int(n)


def get_downloaded_bytes():
    with _BYTES_LOCK:
        return _BYTES_DOWNLOADED


def reset_downloaded_bytes():
    global _BYTES_DOWNLOADED
    with _BYTES_LOCK:
        _BYTES_DOWNLOADED = 0
# 下载目录不可写时的说明（非空表示整批必须中止）。
# 用模块级变量而不是异常冒泡，是因为任务在线程池里跑，需要让调度层
# 在任意 worker 命中后立刻停止派发新歌。
_dir_unwritable_reason = ''
# GUI 优雅停止：Rust 侧写入该信号文件，本进程轮询到后走与 Ctrl+C 相同的收尾流程
# （停止派发新任务 → 在途任务落盘 → 写 failed.txt），避免被直接强杀而留下 .part。
STOP_FILE = None


class PauseGate:
    """暂停时保留工作线程和文件句柄，停止请求仍可随时唤醒线程。"""

    def __init__(self):
        self.paused = threading.Event()
        self._lock = threading.Lock()
        self._start = None
        self._elapsed = 0.0

    def set_paused(self, paused):
        with self._lock:
            if paused and self._start is None:
                self._start = time.monotonic()
                self.paused.set()
            elif not paused and self._start is not None:
                self._elapsed += time.monotonic() - self._start
                self._start = None
                self.paused.clear()

    def elapsed(self):
        with self._lock:
            return self._elapsed + (time.monotonic() - self._start if self._start is not None else 0)

    def wait(self, cancel=None):
        while self.paused.is_set():
            if (cancel and cancel.is_set()) or DOWNLOAD_STOP_EVENT.wait(0.05):
                break


DOWNLOAD_GATE = PauseGate()


def watch_stop_file(path, interval=0.15, on_stop=None):
    """后台线程：轮询停止信号文件，出现即置位 DOWNLOAD_STOP_EVENT 并删除该文件。"""
    global STOP_FILE
    STOP_FILE = str(path)
    stop_path = Path(STOP_FILE)
    pause = stop_path.with_name('pause.flag')
    ack = stop_path.with_name('paused.ack')

    def _loop():
        while not DOWNLOAD_STOP_EVENT.is_set():
            try:
                if stop_path.exists():
                    safe_unlink(stop_path)
                    (on_stop or request_stop)()
                    break
                paused = pause.exists()
                if paused != DOWNLOAD_GATE.paused.is_set():
                    if paused:
                        DOWNLOAD_GATE.set_paused(True)
                        try:
                            ack.touch()
                        except OSError:
                            DOWNLOAD_GATE.set_paused(False)
                            raise
                    else:
                        ack.unlink(missing_ok=True)
                        DOWNLOAD_GATE.set_paused(False)
            except OSError:
                pass
            DOWNLOAD_STOP_EVENT.wait(interval)
        DOWNLOAD_GATE.set_paused(False)
        safe_unlink(ack)

    t = threading.Thread(target=_loop, name='stop-file-watcher', daemon=True)
    t.start()
    return t


# ============ 歌单导入（.lxmc / JSON） ============
# 洛雪音乐导出的歌单文件 .lxmc 本质是 gzip 压缩的 JSON：
#   {"type":"playList_v2","data":[{"id","name","list":[{id,name,singer,source,interval,meta}]}]}
# 也兼容未压缩的 JSON 备份（数组或 {playlist:[...]} 对象）。


def load_lxmc_playlists(path):
    """读取落雪导出的歌单文件（.lxmc 或 .json），返回 [{'id','name','cnt'}]。"""
    path = str(path)
    raw = None
    with open(path, 'rb') as f:
        head = f.read(4)
        f.seek(0)
        if head[:2] == b'\x1f\x8b':  # gzip magic
            import gzip
            raw = gzip.decompress(f.read())
        else:
            raw = f.read()
    text = raw.decode('utf-8', errors='replace')
    data = json.loads(text)
    # 兼容几种常见结构
    items = []
    if isinstance(data, dict):
        items = data.get('data') or data.get('playList') or data.get('playlist') or data.get('list')
    elif isinstance(data, list):
        items = data
    if not isinstance(items, list):
        raise RuntimeError(f'无法解析歌单文件: {path}')
    result = []
    for pl in items:
        if not isinstance(pl, dict):
            continue
        song_list = pl.get('list') if isinstance(pl.get('list'), list) else []
        result.append({'id': str(pl.get('id', '')), 'name': pl.get('name') or '未命名歌单', 'cnt': len(song_list)})
    return result


def load_lxmc_songs(path, playlist_id):
    """从落雪导出歌单文件中取指定歌单的全部歌曲，格式与 get_songs 返回一致。"""
    path = str(path)
    with open(path, 'rb') as f:
        head = f.read(4)
        f.seek(0)
        import gzip
        raw = gzip.decompress(f.read()) if head[:2] == b'\x1f\x8b' else f.read()
    data = json.loads(raw.decode('utf-8', errors='replace'))
    items = data.get('data') if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise RuntimeError('无法解析歌单文件')
    for pl in items:
        if not isinstance(pl, dict):
            continue
        if str(pl.get('id', '')) == str(playlist_id):
            songs = []
            for s in pl.get('list', []):
                if not isinstance(s, dict):
                    continue
                songs.append({
                    'id': str(s.get('id', '')),
                    'name': s.get('name', ''),
                    'singer': s.get('singer', ''),
                    'source': s.get('source', ''),
                    'interval': s.get('interval', ''),
                    'meta': json.dumps(s.get('meta') or {}, ensure_ascii=False),
                })
            return songs
    return []


def is_lxmc_file(path):
    """判断路径是否为落雪导出的歌单文件（.lxmc/.json）"""
    return str(path).lower().endswith(('.lxmc', '.json'))


def find_node():
    """查找 node 可执行文件"""
    candidates = [
        BUNDLED_NODE,
        r'C:\Program Files\nodejs\node.exe',
        'node',  # PATH
    ]
    for c in candidates:
        try:
            r = subprocess.run([c, '--version'], capture_output=True, timeout=10)
            if r.returncode == 0:
                return c
        except Exception:
            continue
    return None


# ============ Node 音源桥接客户端 ============
# 与 lx_url_server.js 的 JSON-RPC 管道封装：每个下载线程一个独立实例，
# 避免全局锁把取链接请求串行化（见 run() 里的 thread-local 池）。

# 取链接时「重试也没用」的错误特征（确定性失败）。
#
# 背景：get_urls 原先对所有错误都重试 3 次并退避（3s + 8s），而桥接内部
# 本身已有 ~40s 预算。两者叠加后，一首歌光「取链接」就能耗掉近两分钟——
# 用户日志里 `取链接 109.8s` / `112.7s` 正是这么来的，还会拖住同批其它歌。
# 这些错误（音源不支持该曲、格式加密、缺 ID、被 block）重试多少次结果
# 都一样，必须立即失败，让上层尽快换源/换档。
NON_RETRYABLE_URL_ERRORS = (
    '加密格式不可用',
    '未返回有效链接',
    '链接校验失败',
    '低码率',
    '缺少 songId',
    '缺失歌曲标识',
    '无法获取歌曲ID',
    'block ip',
    '不支持的平台',
    '所有音源均未返回可用链接',
)


class _FirstCandidates(list):
    """首个候选，附当前音源服务的一次性续取编号或后台备选结果。"""

    def __init__(self, candidates, cursor, backups=None):
        super().__init__(candidates)
        self.cursor = cursor
        self.backups = backups


def _permission_flags_unsupported(message):
    """Node 是否明确报错不认识 --permission 或 --allow-fs-* 参数。

    只有这种环境不支持的证据才允许回退到无隔离模式；
    音源目录不可用、握手未通过等普通启动失败必须照常报错。
    """
    text = str(message or '').lower()
    if not re.search(r'--(?:permission|allow-fs-(?:read|write))\b', text):
        return False
    return bool(re.search(
        r'bad option|unknown option|unrecognized option|not supported|unsupported',
        text))


def _managed_sources(api_file, api_dir):
    return (not api_file and bool(api_dir) and
            os.path.normcase(os.path.abspath(api_dir)) == os.path.normcase(os.path.abspath(USER_SOURCES_DIR)))


def _disabled_file(api_file, api_dir):
    if not _managed_sources(api_file, api_dir):
        return None
    try:
        path = Path.cwd().resolve(strict=True) / 'source-state' / 'disabled.json'
        for target, expected in ((path.parent, stat.S_ISDIR), (path, stat.S_ISREG)):
            try:
                meta = target.lstat()
            except FileNotFoundError:
                return None
            if (not expected(meta.st_mode) or stat.S_ISLNK(meta.st_mode) or
                    getattr(meta, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise RuntimeError('停用名单路径不是普通目录或文件')
        if path.resolve(strict=True) != path:
            raise RuntimeError('停用名单不能使用链接')
        return str(path)
    except OSError as exc:
        raise RuntimeError(f'读取停用名单属性失败：{exc}') from exc


def _read_disabled_sources(path, api_dir):
    try:
        saved = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'读取停用名单失败：{exc}') from exc
    if (not isinstance(saved, dict) or type(saved.get('version')) is not int or saved['version'] != 1 or
            not isinstance(saved.get('directory'), str) or not os.path.isabs(saved['directory']) or
            os.path.normcase(os.path.abspath(saved['directory'])) != os.path.normcase(os.path.abspath(api_dir))):
        raise RuntimeError('停用名单版本或绑定的音源目录不匹配')
    disabled = saved.get('disabled')
    if not isinstance(disabled, dict) or any(
            not _is_source_name(name) or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)
            for name, digest in disabled.items()):
        raise RuntimeError('停用名单包含无效文件名或内容哈希')
    return disabled


def _is_source_name(name):
    lower = name.lower()
    return (lower.endswith(('.js', '.json')) and lower not in ('.order.json', '.health.json', '.probe.json')
            and not re.search(r'[\\/:\x00]', name))


class UrlServer:
    """与 Node 音源桥接服务通信（常驻子进程）"""

    def __init__(self, node_exe, api_file=None, api_dir=None):
        self.proc = None
        self.lock = threading.Lock()
        self.counter = 0
        self.node_exe = node_exe
        self.api_file = api_file
        self.api_dir = api_dir

    def start(self):
        global _NODE_PERMISSION_SUPPORTED
        cmd = [self.node_exe]
        # 仅界面管理的目录使用备用排序。单文件和自定义目录沿用各自的配置。
        order_file = None
        disabled_file = _disabled_file(self.api_file, self.api_dir)
        if _managed_sources(self.api_file, self.api_dir):
            try:
                candidate = Path.cwd().resolve() / 'source-order' / '.order.json'
                if candidate.is_file() and candidate.resolve(strict=True) == candidate:
                    order_file = str(candidate)
            except OSError:
                pass  # 备用位置不可读时仍可加载音源目录的排序。

        # ===== 安全隔离：Node 权限模型 =====
        #
        # 音源脚本是用户从网络下载的第三方 JS，由 vm.runInContext 执行。
        # 但 vm **不是安全边界**：脚本可用 `this.constructor.constructor(...)`
        # 这类方式逃逸拿到宿主 process（实测 4/5 种逃逸方式有效），
        # 随后就能读环境变量、读写任意文件、启动子进程。
        #
        # Node 22 的 --permission 能从进程层面兜住这个逃逸：
        # 实测开启后，即使 vm 已逃逸，写文件与 spawn 仍被拒绝（ERR_ACCESS_DENIED）。
        # 这里只授予「读音源目录 + 读本脚本所在目录（node 需要读 lx_url_server.js）」，
        # 写权限**只开一个文件**：音源健康度 .health.json（见下方说明）。
        #
        # 若运行环境不支持该参数（Node < 20 或某些打包环境），自动回退到
        # 无隔离模式并打印警告，绝不因为加固而导致功能不可用。
        if _NODE_PERMISSION_SUPPORTED is not False:
            read_paths = []
            if self.api_file:
                read_paths.append(os.path.dirname(os.path.abspath(self.api_file)))
            if self.api_dir:
                read_paths.append(os.path.abspath(self.api_dir))
            read_paths.append(os.path.dirname(os.path.abspath(URL_SERVER)))
            perm_args = []
            for p in dict.fromkeys(read_paths):  # 去重且保序
                if p and os.path.isdir(p):
                    perm_args.append(f'--allow-fs-read={p}')
            if order_file:
                # 只读这一份元数据，不开放数据目录或额外写权限。
                perm_args.append(f'--allow-fs-read={order_file}')
            if disabled_file:
                perm_args.append(f'--allow-fs-read={disabled_file}')

            # 音源健康度需要跨进程持久化，必须能写 .health.json。
            # 关键：只授权这一个**文件**，而不是整个目录 ——
            # 实测 `--allow-fs-write=<目录>/.health.json` 时，
            # 写 .health.json 成功，写同目录下的其它文件仍被 ERR_ACCESS_DENIED 拒绝，
            # 因此不会给音源脚本留下「往音源目录丢恶意 .js」的能力。
            health_dir = os.path.abspath(self.api_dir) if self.api_dir else (
                os.path.dirname(os.path.abspath(self.api_file)) if self.api_file else None
            )
            if health_dir and os.path.isdir(health_dir):
                perm_args.append(f'--allow-fs-write={os.path.join(health_dir, ".health.json")}')

            if perm_args:
                cmd += ['--permission'] + perm_args

        cmd.append(URL_SERVER)
        if self.api_file:
            cmd += ['--api', self.api_file]
        elif self.api_dir:
            cmd += ['--api-dir', self.api_dir]
            if order_file:
                cmd += ['--order-fallback', order_file]
            if disabled_file:
                cmd += ['--disabled-file', disabled_file]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            # 只传白名单环境变量：音源脚本可逃逸 vm 拿到 process.env，
            # 继承全部 71 项会把用户的各类 API key / 许可证路径直接暴露给第三方脚本。
            # 白名单保留 Node 运行必需 + 音源可能用到的代理/时区设置（实测功能不受影响）；
            # 带凭据的代理会被丢弃，关闭 TLS 校验的变量也不再传递。
            env=build_sandbox_env(),
        )
        self.proc = proc
        # 等待 ready 行之前就必须排空 stderr：
        # 导入很多音源时（180+ 个），加载日志足以写满 Windows 的管道缓冲；
        # Node 写 stderr 是同步的，会卡在写 stderr 而永远到不了 ready 行。
        # 以前把 drain 放在 ready 之后，源一多就互相等死（实测卡住 >180s）。
        err_lines = []
        drain_done = threading.Event()

        def _drain():
            try:
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    if len(err_lines) < 200:
                        err_lines.append(line.rstrip())
            except Exception:
                pass
            finally:
                drain_done.set()

        threading.Thread(target=_drain, daemon=True).start()
        # 等待 ready 行
        ready = proc.stdout.readline()
        try:
            ready_obj = json.loads(ready)
        except (TypeError, ValueError):
            ready_obj = None
        if not isinstance(ready_obj, dict) or ready_obj.get('ready') is not True:
            # 先给退出中的进程一点时间，让排空线程收齐 stderr 再判断原因。
            try:
                proc.wait(timeout=0.2)
            except Exception:
                pass
            drain_done.wait(0.2)
            err = '\n'.join(err_lines[-20:])
            detail = f'{ready} {err}'
            # 不支持 --permission 的环境：去掉该参数重试一次，保证功能可用
            has_permission_args = any(
                    str(a).startswith('--permission')
                    or str(a).startswith('--allow-fs-read')
                    or str(a).startswith('--allow-fs-write')
                    for a in cmd)
            # 只有 Node 明确表示不认识权限参数时才允许降级。
            # 音源目录不可用、握手失败等普通错误不能触发无权限重试。
            permission_unsupported = (
                _NODE_PERMISSION_SUPPORTED is not False
                and has_permission_args
                and _permission_flags_unsupported(detail)
            )
            self.proc = None
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
            if permission_unsupported:
                _NODE_PERMISSION_SUPPORTED = False
                # 必须写 stderr：stdout 是 JSON 协议通道（--search/--list-songs），
                # 往 stdout 打警告会污染上层解析，正是之前「返回了非 JSON 内容」的成因之一。
                print('[警告] 当前 Node 不支持 --permission，已回退到无隔离模式；'
                      '音源脚本将以完全权限运行，请只导入可信来源。',
                      file=sys.stderr, flush=True)
                return self.start()
            raise RuntimeError(f'音源服务启动失败: {detail}')
        if any(str(a).startswith('--permission') for a in cmd):
            _NODE_PERMISSION_SUPPORTED = True
        return self

    def request(self, cmd, on_event=None, **kwargs):
        """发一条指令并等待对应 id 的响应。

        on_event：可选的进度回调。Node 侧在执行长任务（如音源体检）时，
        会先输出若干行 `{"event":"probeProgress", ...}` 再输出最终响应。
        这些中间行不属于响应，交给 on_event 处理（用于实时打印进度），
        不会污染最终返回值。
        """
        with self.lock:
            self.counter += 1
            my_id = self.counter
            msg = {'id': my_id, 'cmd': cmd, **kwargs}
            self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + '\n')
            self.proc.stdin.flush()
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    raise RuntimeError('音源服务已退出')
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    # 非 JSON 行（如音源脚本的 console 输出）直接忽略
                    continue
                # 进度事件：交给回调，继续等真正的响应
                if 'event' in obj and 'id' not in obj:
                    if on_event:
                        try:
                            on_event(line)
                        except InterruptedError:
                            # 停止请求必须能穿透：否则体检会一直跑完才响应 stop，
                            # 只能等 20 秒后被 taskkill 强杀。
                            raise
                        except Exception:
                            pass
                    continue
                # 只接受本次请求 id 的响应，避免串号
                if obj.get('id') != my_id:
                    continue
                return obj

    # 这类错误是**确定性**的：重试多少次结果都一样，只会白等。
    # 实测用户日志里「取链接 109.8s」「取链接 112.7s」就是它们造成的——
    # 桥接内部已有 40s 预算，外层再重试 3 次并退避（3s+8s），
    # 一首歌光取链接就能烧掉近两分钟，还会拖住其它歌。
    def get_urls(self, source, music_info, quality, exclude_urls=None, deadline=None,
                 progressive=False):
        """获取播放链接候选列表（多音质）。

        只对**瞬时性**错误（限流、网络抖动、超时）退避重试；
        确定性错误（音源根本不支持/拿不到这首歌、格式加密、缺 ID）
        立即失败，让上层快速换源换档——否则每首歌都要白等两分钟。

        exclude_urls：调用方已经试过并失败的 URL 集合。
        音源脚本内部有**随机性**（同一首歌多次请求，可能这次只给 128k、
        下次才给 flac），因此「这一轮候选都不达标」时值得再问一次，
        但要排除已经试过的链接，避免反复下同一个坏文件。
        progressive 允许首个可用候选先返回，复用相同服务前可续取备选。
        """
        last_error = None
        exclude = set(exclude_urls or ())
        for attempt in range(3):
            req_kwargs = {
                'source': source, 'musicInfo': music_info, 'quality': quality,
                'excludeUrls': sorted(exclude) if exclude else None,
                'progressive': progressive,
            }
            if deadline is not None:
                # 把歌曲剩余预算传给 Node：否则一次 40s 的 getMusicUrls 会无视
                # 预算，连续 3 次重试把一首歌拖到 120s+（实测 89–126s 的取链）。
                remaining = deadline - time.time()
                if remaining <= 0.5:
                    raise RuntimeError('单曲时间预算耗尽')
                req_kwargs['timeoutMs'] = int(max(1000, min(40000, remaining * 1000)))
            try:
                resp = self.request('url', **req_kwargs)
                if resp.get('ok'):
                    cands = resp.get('candidates', []) or []
                    if exclude:
                        cands = [c for c in cands if c.get('url') not in exclude]
                    if progressive and resp.get('cursor') is not None:
                        return _FirstCandidates(cands, resp['cursor'])
                    return cands
                last_error = RuntimeError(resp.get('error', '未知错误'))
            except Exception as exc:
                last_error = exc
            msg = str(last_error or '')
            if any(tag in msg for tag in NON_RETRYABLE_URL_ERRORS):
                raise RuntimeError(msg)
            # 稳定错误码的 retryable=false（鉴权/格式/质量/无候选等当前能力边界）
            # 同源重试多少次都一样，立刻失败让上层换源，别空烧 3 次退避。
            if not is_retryable_failure(msg):
                raise RuntimeError(msg)
            if deadline is not None and deadline - time.time() <= 0.8:
                # 剩余预算不够下一次尝试+退避，别白白越过 deadline 再报超时。
                raise RuntimeError(msg)
            if attempt < 2:
                # 原来这里睡 3s / 8s。实测（2026-11-29，233 首歌单）：
                # 每首「取链接 40–99s」，其中相当一部分是这种**纯等待**，
                # 而 worker 在等待期间完全不下载。
                # 改成极短退避（0.15s / 0.4s）：限流类错误本来就多半是
                # 音源侧持续不可用，睡更久也不会变好；真有抖动时
                # 0.4s 的时间尺度也够（还有 3 次尝试与上游 3 轮取链兜着）。
                time.sleep(0.15 if attempt == 0 else 0.4)
        raise RuntimeError(str(last_error or '未知错误'))

    def search_by_name_list(self, name, singer, interval=None, timeout=SEARCH_TIME_BUDGET):
        """按歌手+歌名搜索获取候选链接列表（兜底）。返回 [{url, quality, via}]。
        候选按 URL 特征排序，但 URL 特征可能被代理型链接误导（标无损却返回 48k），
        因此调用方必须逐个下载并校验真实内容后再采纳。"""
        resp = self.request('searchByName', name=name, singer=singer,
                            interval=interval_to_seconds(interval), timeoutMs=max(1, int(timeout * 1000)))
        if resp.get('ok'):
            return resp.get('candidates', []) or []
        raise RuntimeError(resp.get('error', '未知错误'))

    def search_songs(self, keyword, limit=30):
        """单曲搜索：返回歌曲元数据列表（不含直链）。
        GUI「搜索」页用它列出候选，用户点某首时再走 get_urls 取链。"""
        resp = self.request('searchSongs', keyword=keyword, limit=limit)
        if resp.get('ok'):
            return resp.get('songs', []) or []
        raise RuntimeError(resp.get('error', '未知错误'))

    def close(self):
        if self.proc:
            try:
                self.proc.terminate()
            except Exception:
                pass
            # terminate 只是发信号，不等待就可能留下僵尸进程；
            # 大批量下载会起很多 Node 实例（每线程一个），必须真正回收。
            try:
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
                except Exception:
                    pass
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            self.proc = None


# ============ 文件名归一化与模糊匹配 ============


def sanitize_filename(name):
    """清理文件名非法字符，并防止 `..` 造成目录穿越。

    歌名/歌手来自第三方音源脚本，完全不可信。虽然已把路径分隔符替换成 `_`，
    但若结果恰好是 `..`（或含 `..` 段），`download_dir / name` 仍可能跳出目录。
    这里额外做：折叠连续点、去掉纯点段、限制长度（Windows 上限 255，留余量）。
    """
    # 除 Windows 显式非法字符外，还要清掉所有控制字符（\x00-\x1f）。
    # 歌名来自第三方音源脚本，实测能带出控制字符：写入时报
    # [Errno 22] Invalid argument（不是 errno 13，容易被误判成音源问题）。
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', name)
    name = re.sub(r'[\x00-\x1f\x7f]', '', name)
    # 把「两个及以上的连续点」压成一个点，避免 ".." 与 "..." 之类的目录语义
    name = re.sub(r'\.{2,}', '.', name)
    name = name.strip(' .')
    if not name or name in ('.', '..'):
        return 'untitled'
    # 长度限制：按字符数截断（不同文件系统按字节，但 120 字符对 UTF-8 也安全）
    if len(name) > 120:
        name = name[:120].rstrip(' .')
    return name or 'untitled'


def safe_join(base_dir, filename):
    """把 filename 安全地拼到 base_dir 下，确保结果不越界。

    双重保险：即使 sanitize_filename 有疏漏，这里也会拒绝解析后跑到外面的路径。
    """
    base = Path(base_dir).resolve()
    candidate = (base / filename).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise RuntimeError(f'文件名越界，已拒绝: {filename!r}')
    return candidate


def strict_song_key(s):
    """严格匹配键：只做「首尾空白 + 连续空白折叠 + 大小写 + 全半角」归一化。

    **绝不删除括号内容、标点或任何字符**。原因（真实库 773 首里有 35 组同键冲突）：
      - 「出山」 vs 「出山 (DJ版)」
      - 「高阶萌妹成长指南」 vs 「高阶萌妹成长指南 (消音伴奏)」
      - 「萌妹进行曲」 vs 「萌妹进行曲（高阶萌妹成长指南）」
    若按「去掉括号再比」，这些会被判成同一首，正是下错歌的根源。
    """
    if not s:
        return ''
    s = str(s)
    # 全角 ASCII（！ 到 ～）→ 半角，避免「（」与「(」被判成不同
    s = ''.join(
        chr(ord(ch) - 0xFEE0) if 0xFF01 <= ord(ch) <= 0xFF5E else ch
        for ch in s
    )
    s = s.replace('\u3000', ' ')          # 全角空格 → 半角
    s = re.sub(r'\s+', ' ', s).strip()    # 折叠空白
    return s.casefold()


def strict_song_key_match(a, b):
    """严格比较：归一化后必须**完全相等**。空值一律视为不匹配。

    旧实现「空即放行」会让没有标题的候选直接通过校验，这里一并收紧。
    """
    ka = strict_song_key(a)
    kb = strict_song_key(b)
    if not ka or not kb:
        return False
    return ka == kb


def norm_song_key(s):
    """宽松归一化（**已无调用方，仅保留给外部脚本/测试参考**）。

    会去掉括号内容与标点，是「不可逆的多对一映射」——「出山」与「出山 (DJ版)」
    会塌缩成同一个键。判断「是不是同一首歌」一律用 strict_song_key。
    """
    if not s:
        return ''
    s = re.sub(r'\([^)]*\)', '', str(s))   # 半角括号内容
    s = re.sub(r'（[^）]*）', '', str(s))  # 全角括号内容
    s = re.sub(r'\s+', '', s)
    s = re.sub(r'[!-/:-@\[-`{-~]', '', s)
    return s.lower()


def norm_song_key_match(a, b):
    """宽松比较（**已无调用方**）。

    保留它只是为了让 `analyze_quality.py` 等辅助脚本仍可导入；
    主流程已全部改用 `strict_song_key_match`。
    """
    na = norm_song_key(a)
    nb = norm_song_key(b)
    if not na or not nb:
        return True
    if na == nb:
        return True
    short, long = (na, nb) if len(na) <= len(nb) else (nb, na)
    return long.startswith(short)


# ============ 失败清单 failed.txt（v2 格式：人类可读 + 可解析） ============
#
# 旧格式（v1）是给人看的：
#     --- 2026-10-18 15:30 ---
#     周杰伦 - 晴天: 音质不达标(低于 320k)
# 问题是**不可逆地有歧义**：歌名里可能有 `:`，错误原因里也有 `:`，
# 「歌手 - 歌名」里还可能有 ` - `。无论怎么切都无法可靠还原字段，
# 导致「只重试上次失败的歌」这件事做不了。
#
# v2 改为「注释行 + 每首一行 JSON（JSONL）」：
#     # lx-downloader failed list v2
#     # 2026-10-18 15:30
#     {"name":"晴天","singer":"周杰伦","source":"kw","interval":"04:29","error":"音质不达标"}
# 为什么选 JSONL 而不是 TSV：
#   1. JSON 有转义，歌名/错误原因里的 `\t`、换行、引号都不会破坏结构；
#   2. 单行即完整记录，用户用记事本打开仍是一行一首，可读性不输 TSV；
#   3. 引擎已有 json 依赖，解析失败时可逐行跳过，坏一行不影响其它行。
# 注释行（`#` 开头）记录版本与批次时间，既保留「这批是什么时候失败的」信息，
# 又不会干扰解析。
FAILED_FILE_NAME = 'failed.txt'
FAILED_HEADER_V2 = '# lx-downloader failed list v2'
# v1 的时间戳分隔行，例如 `--- 2026-10-18 15:30 ---`
_V1_BATCH_RE = re.compile(r'^-{3,}\s*(.*?)\s*-{3,}$')


def _failed_key(song):
    """失败清单的去重键：歌名 + 歌手（严格归一化）。

    不含 source/interval：同一首歌在不同批次里可能来自不同平台，
    去重时应视为同一首，否则清单里会留下重复项。
    """
    return (strict_song_key(song.get('name')), strict_song_key(song.get('singer')))


# 引擎写 failed.txt 时，错误原因的开头几乎总是这些前缀之一
# （来自 `f'{source}: {异常}'`、`按名搜索: ...`，或直接是校验失败文案）。
# 用它来定位「歌名与错误原因」的分界点，比单纯取第一个 `: ` 更准。
_V1_ERROR_PREFIXES = (
    'kw:', 'wy:', 'tx:', 'kg:', 'mg:', 'local:',
    '按名搜索:', '单曲时间预算耗尽', '无可用来源', '所有音质均失败',
    '下载失败', '音质不达标', '时长校验失败', '歌手不符', '版本不符',
    '获取链接失败', '链接无效',
)


def _parse_v1_line(line):
    """尽力解析 v1 的 `歌手 - 歌名: 错误原因` 行；无法解析时返回 None。

    v1 本身有歧义：歌名里可能有 `: `（如 `AC/DC: Live`），错误原因里也一定有 `: `。
    做法是**从左往右找第一个「右侧像错误原因」的 `: `**：
      - 引擎写的错误来自 `f'{source}: {异常}'` 再用 `; ` 拼接，开头是已知前缀；
      - 因此逐個候选切点检查右半是否以已知错误前缀开头，第一个命中的就是真分界。
      - 全都不是已知前缀时，退回「第一个 `: `」——这样最多截断带冒号的歌名，
        而不会把整段错误文本吃进歌名（那会导致重试时按名搜索必然找不到）。
    左半部分再在**第一个** ` - ` 处切开（歌手极少含 ` - `，歌名可能含）。
    解析不出来的行直接跳过——宁可少重试一首，也不要把错误的歌塞进下载队列。
    """
    text = line.strip()
    if not text:
        return None

    head, error = None, ''
    start = 0
    while True:
        pos = text.find(': ', start)
        if pos <= 0:
            break
        right = text[pos + 2:]
        # 只在「右半部分确实像错误原因」时才认这个切点，
        # 且要求左半部分已经含有 ` - `（即 `歌手 - 歌名` 结构完整）。
        # 否则像 `AC/DC: Live - 某歌手: 音质不达标` 这种「歌手名自带冒号」的行
        # 会在歌手名中间被切开，把歌手和歌名对调——比截断更难排查。
        if right.startswith(_V1_ERROR_PREFIXES) and ' - ' in text[:pos]:
            head, error = text[:pos], right
            break
        start = pos + 1

    if head is None:
        # 没有已知前缀：退回第一个 `: `（见 docstring 的取舍说明）
        pos = text.find(': ')
        if pos > 0:
            head, error = text[:pos], text[pos + 2:]
        elif text.endswith(':'):
            head, error = text[:-1], ''
        else:
            head, error = text, ''

    if ' - ' in head:
        singer, name = head.split(' - ', 1)
    else:
        # 没有歌手时 v1 只写歌名
        singer, name = '', head
    name = name.strip()
    if not name:
        return None
    return {
        'name': name,
        'singer': singer.strip(),
        'source': '',
        'interval': '',
        'error': error.strip(),
    }


def parse_failed_txt(text):
    """解析 failed.txt 内容，返回歌曲字典列表（按出现顺序去重）。

    同时兼容 v2（JSONL）与 v1（`歌手 - 歌名: 原因`）：
      - `#` 开头 → 注释，跳过
      - `{` 开头 → 尝试按 JSON 解析；成功即采纳，失败则退回 v1 解析
        （v1 的歌名理论上可能以 `{` 开头，不能因为首字符就丢弃）
      - `--- ... ---` → v1 批次分隔，跳过
      - 其它 → 按 v1 尽力解析
    任何单行解析失败都只跳过该行，绝不让整份清单报废。
    """
    songs = []
    seen = set()
    for raw in str(text or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith('#'):
            continue
        if _V1_BATCH_RE.match(line):
            continue
        item = None
        if line.startswith('{'):
            try:
                obj = json.loads(line)
            except Exception:
                obj = None
            if isinstance(obj, dict):
                name = str(obj.get('name') or '').strip()
                if name:
                    item = {
                        'name': name,
                        'singer': str(obj.get('singer') or '').strip(),
                        'source': str(obj.get('source') or '').strip(),
                        'interval': str(obj.get('interval') or '').strip(),
                        'error': str(obj.get('error') or '').strip(),
                    }
                    # 可选字段：老清单没有，新清单会带，用于重试时直查原平台
                    if obj.get('id'):
                        item['id'] = str(obj['id'])
                    meta = obj.get('meta')
                    if isinstance(meta, dict):
                        item['meta'] = json.dumps(meta, ensure_ascii=False)
                    elif meta:
                        item['meta'] = str(meta)
        if item is None:
            item = _parse_v1_line(line)
        if not item:
            continue
        key = _failed_key(item)
        if not key[0] or key in seen:
            continue
        seen.add(key)
        songs.append(item)
    return songs


def load_failed_songs(directory):
    """读取 <目录>/failed.txt 并解析成歌曲列表；文件不存在返回空列表。"""
    path = Path(directory) / FAILED_FILE_NAME
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except FileNotFoundError:
        return []
    except OSError as exc:
        print(f'[错误] 读取失败清单失败: {exc}', file=sys.stderr, flush=True)
        return []
    return parse_failed_txt(text)


def failed_to_song(item):
    """把失败清单条目转换成 run_download 认识的歌曲结构。

    id/meta 是「有则用、无则退」的可选字段（v2 早期记录没有）：
      - 有 id/meta → 重试时直接命中原平台记录，不必重新搜索，命中率最高；
      - 没有 → source 只用于决定先问哪个平台，真正的 ID 由 searchByName 现场搜。
    因此这里原样透传，缺失时保持旧行为。
    """
    return {
        'id': str(item.get('id') or ''),
        'name': item['name'],
        'singer': item.get('singer', ''),
        'source': item.get('source', ''),
        'interval': item.get('interval', ''),
        'meta': item.get('meta') or '{}',
    }


# ============ 失败原因归类 ============
#
# 目的：作者看到「失败 22 首」时无法判断该做什么。实测（2026-11-29，233 首）
# 失败原因分三大类，处理方式完全不同：
#   · 音源全超时  → 瞬时过载，重试或降并发即可（多数重试后成功）
#   · 网关超时    → CDN/代理侧问题，重试或换源
#   · 内容校验    → 时长/歌手/音质不符，重试无效，需要换源或人工确认
# 归到同一句「失败」里，用户只能全量重试，浪费大量时间。
FAIL_REASON_LABELS = {
    'source_timeout': '音源侧不可用或超时（排队/取链超时/加密/block）',
    'gateway_timeout': '网关超时（502/504/SSL 中断）',
    'content_mismatch': '内容校验不符（时长/歌手/版本）',
    'quality_low': '音质不达标',
    'no_candidate': '跨源无合格候选',
    'budget': '单曲时间预算耗尽',
    'other': '其他',
}

# ---------- 稳定失败错误码（结构化诊断用） ----------
#
# 旧键（FAIL_REASON_LABELS / classify_failure_reason）仍保留，供历史汇总与
# 既有单测兼容；新链路用下面的稳定错误码，Rust/前端不必再解析自由文本。
FAILURE_CATEGORY_LABELS = {
    'source_timeout': '音源响应超时',
    'gateway_or_transport': '网关或传输中断',
    'auth_or_access_denied': '鉴权或访问限制',
    'unsupported_format_or_client_only': '格式或客户端能力限制',
    'no_candidate': '跨源无合格候选',
    'candidate_rejected': '候选校验未通过',
    'quality_unavailable': '音质不足',
    'expired_url': '直链过期',
    'local_io': '本地读写失败',
    'budget_exhausted': '时间预算耗尽',
    'unknown': '未知错误',
}

# 值：(是否值得稍后重试, 用户可照做的建议动作)
FAILURE_CATEGORY_META = {
    'source_timeout': (True, '稍后重试或换一个音源；连续超时可降低并发再试。'),
    'gateway_or_transport': (True, '稍后重试；若持续出现请检查网络或代理（音频下载已走直连）。'),
    'auth_or_access_denied': (
        False,
        '当前音源接口无权下载这首歌（可能需要登录/地区/IP/客户端权限）；可换合法音源，'
        '或确认该平台是否允许此下载接口取得文件。'),
    'unsupported_format_or_client_only': (
        False,
        '音源只返回加密/专用格式或仅客户端可用的流；当前下载接口拿不到普通音频文件，'
        '请换一个音源或改用官方客户端。'),
    'no_candidate': (False, '跨源搜索没有通过筛选的候选；可核对歌名/歌手，稍后重试搜索。'),
    'candidate_rejected': (
        False,
        '找到了候选但歌手/版本/时长不符，已拒绝保存错歌；请核对歌名版本或换一个音源。'),
    'quality_unavailable': (False, '该音源只有更低音质；可降低最低音质再试，或换无损音源。'),
    'expired_url': (True, '直链已过期（签名有时效），稍后重试会重新取链。'),
    'local_io': (False, '检查下载目录是否可写、磁盘空间与安全软件拦截，换目录后重试。'),
    'budget_exhausted': (True, '单曲时间预算耗尽；可稍后重试或降低并发，让单首拿到更多时间。'),
    'unknown': (True, '稍后重试；若反复出现请复制诊断信息反馈。'),
}

PLAYBACK_VS_DOWNLOAD_NOTE = (
    '说明：播放器能播放不等于下载接口能取得文件——播放可能使用客户端登录态、'
    '临时流媒体地址或平台专用解密，而下载需要音源脚本返回可访问的普通音频文件直链。'
)

# 顺序有意义：越具体、越能给出明确处置的越先判。
#   · 本地 IO 与直链过期是本地/时效问题，先于泛化的网络错误；
#   · 加密/仅客户端 要先于「鉴权/授权」泛化词（仅授权客户端 = 能力限制）；
#   · 网关/SSL 先于「超时」判，否则 504 会被超时两个字吃掉；
#   · 音源超时先于「无候选」判：外层套话「所有音源均未返回可用链接
#     （…平台排队超时…）」括号里才是真因（2026-11-29 实测 22 首里 14 首如此）。
_FAILURE_PATTERNS_V2 = [
    ('local_io', ('下载目录不可写', 'permission denied', 'errno 13', 'winerror 5',
                  '拒绝访问', 'no space left', '磁盘已满', 'errno 28', 'winerror 112',
                  '写入失败', '文件被占用', 'used by another process')),
    ('expired_url', ('直链过期', '链接过期', '链接已过期', '签名过期', 'url expired',
                     'expired', '过期')),
    ('unsupported_format_or_client_only', (
        '加密格式', '加密音频', '加密容器', '加密文件', '仅授权客户端',
        '仅支持当前已授权', '客户端限制', '仅客户端', '仅限客户端', '客户端版本',
        '不支持的格式', '格式不支持', 'unsupported format', 'client only',
        '无普通文件直链', '没有普通文件直链')),
    ('auth_or_access_denied', (
        '401', '403', 'unauthorized', 'forbidden', '鉴权', '未授权', '无权',
        '没有权限', 'block ip', 'ip 限制', 'ip限制', '地区限制', 'access denied',
        '请登录', '需要登录', '登录后', 'region',
        # 不能用裸 substring 'vip'：音源名「SVIP音源」「SVIP直链」会把
        # 整个聚合错误文本误判成鉴权限制（真实测试里导致 320k 档被错误跳过）。
        '需要vip', '需要 vip', 'vip专享', 'vip 专享', 'vip歌曲', 'vip 歌曲',
        '付费歌曲', '付费专辑', '付费内容', '付费收听')),
    ('gateway_or_transport', (
        '502', '504', 'bad gateway', 'gateway time-out', 'gateway timeout',
        'unexpected_eof', 'ssl', 'econnreset', 'connection reset', 'connection aborted',
        'connection refused', 'connectionerror', 'remote end closed', 'incompleteread',
        'incomplete read', 'broken pipe', 'network is unreachable', 'getaddrinfo',
        '分片不完整', '合并后大小不符', '返回错误页', '响应非 206', '非 206',
        '传输中断', '连接中断', 'http error 500', 'http error 503')),
    ('source_timeout', ('超时', 'timeout', 'timed out', '排队', 'temporarily unavailable',
                        'rate limit', '限流', 'too many requests', '429', '繁忙')),
    ('candidate_rejected', ('时长校验失败', '歌手不符', '版本不符', '歌名不符',
                            '时长差', '候选缺歌名', '歌手不匹配', '不是原唱',
                            '所有候选均未通过校验')),
    ('quality_unavailable', ('音质不达标', '低于 flac', '低于 320k', '低码率',
                             '超低码率', '码率不足')),
    ('no_candidate', ('跨源无合格候选', '无可用链接', '未返回可用链接',
                      '未返回任何链接', '无合格候选', 'no candidate', '无可用来源')),
    ('budget_exhausted', ('预算耗尽', '耗时超限', '时间预算')),
]


def classify_failure_category(error_text):
    """把自由文本错误归类成 FAILURE_CATEGORY_LABELS 里的稳定错误码。"""
    text = (error_text or '').casefold()
    if not text:
        return 'unknown'
    # 传输/下载上下文里的超时是连接问题（网关/传输），不是音源 API 排队超时。
    transfer_context = any(t in text for t in ('下载失败', '分片', '传输', 'download'))
    if transfer_context and any(t in text for t in ('超时', 'timeout', 'timed out')):
        return 'gateway_or_transport'
    # TLS 证书过期是传输层问题，不是「下载直链过期」。真实测试里音源报错
    # 「certificate has expired」曾被 'expired' 抢先判成 expired_url，会
    # 误导用户以为稍后重试取链即可；这里先按网关/传输错误处理。
    if any(t in text for t in ('certificate has expired', 'certificate verify failed',
                               'certificate is not yet valid', 'certificate_expired')):
        return 'gateway_or_transport'
    for key, needles in _FAILURE_PATTERNS_V2:
        for needle in needles:
            if needle in text:
                return key
    return 'unknown'


def classify_failure_detail(error_text):
    """返回结构化失败详情：稳定错误码、是否可重试、建议动作与脱敏证据。"""
    category = classify_failure_category(error_text)
    retryable, suggestion = FAILURE_CATEGORY_META.get(category, (True, ''))
    diagnostic = redact_sensitive(error_text)
    return {
        'category': category,
        'label': FAILURE_CATEGORY_LABELS.get(category, category),
        'retryable': bool(retryable),
        'suggestion': suggestion,
        'evidence': diagnostic[:300],
        'diagnostic': diagnostic,
    }


def is_retryable_failure(error_text):
    """该错误是否值得同源重试（稳定错误码的 retryable 标记）。"""
    return bool(classify_failure_detail(error_text)['retryable'])


# 旧键兼容层：旧汇总与既有单测都按这些键断言。
_LEGACY_FAILURE_KEYS = {
    'source_timeout': 'source_timeout',
    'gateway_or_transport': 'gateway_timeout',
    'auth_or_access_denied': 'source_timeout',
    'unsupported_format_or_client_only': 'source_timeout',
    'candidate_rejected': 'content_mismatch',
    'quality_unavailable': 'quality_low',
    'no_candidate': 'no_candidate',
    'expired_url': 'gateway_timeout',
    'local_io': 'other',
    'budget_exhausted': 'budget',
    'unknown': 'other',
}


def classify_failure_reason(error_text):
    """把一条失败原因归类成 FAIL_REASON_LABELS 的键（旧汇总的兼容层）。

    判序由 classify_failure_category 保证：网关超时先于「音源超时」，
    音源超时先于「无候选」。旧键名保留，避免历史失败清单和既有单测失效。
    """
    return _LEGACY_FAILURE_KEYS.get(classify_failure_category(error_text), 'other')


def summarize_failures(items):
    """items: [(name, singer, error), ...] → {原因键: [歌名, ...]}（按数量降序）。"""
    buckets = {}
    for item in items or []:
        try:
            name, _singer, error = item[0], item[1], item[2]
        except Exception:
            continue
        key = classify_failure_reason(error)
        buckets.setdefault(key, []).append(name)
    return dict(sorted(buckets.items(), key=lambda kv: -len(kv[1])))


def format_failure_summary(items):
    """把失败清单渲染成给人看的几行（数量 + 原因 + 例子）。"""
    buckets = summarize_failures(items)
    if not buckets:
        return []
    lines = [f'失败原因归类（共 {sum(len(v) for v in buckets.values())} 首）：']
    for key, names in buckets.items():
        label = FAIL_REASON_LABELS.get(key, key)
        sample = '、'.join(names[:3])
        more = f' 等 {len(names)} 首' if len(names) > 3 else ''
        lines.append(f'  · {label}：{len(names)} 首 — {sample}{more}')
    return lines


def format_failure_diagnostics(items):
    """按新的稳定错误码分组，附「是否值得稍后重试」与建议动作。

    这是给用户看的最终诊断：比旧的 7 类汇总更细（鉴权、格式/客户端限制、
    直链过期、本地 IO 分开），并明确写出播放器能播 != 下载接口能取得文件。
    """
    buckets = {}
    for item in items or []:
        try:
            name, _singer, error = item[0], item[1], item[2]
        except Exception:
            continue
        detail = classify_failure_detail(error)
        buckets.setdefault(detail['category'], []).append(name)
    if not buckets:
        return []
    lines = [f'失败诊断（共 {sum(len(v) for v in buckets.values())} 首，按错误类型）：']
    for key, names in sorted(buckets.items(), key=lambda kv: -len(kv[1])):
        retryable, suggestion = FAILURE_CATEGORY_META.get(key, (True, ''))
        retry_text = '可稍后重试' if retryable else '当前条件受限，重试前先按建议处理'
        sample = '、'.join(names[:3])
        more = f' 等 {len(names)} 首' if len(names) > 3 else ''
        lines.append(
            f'  · {FAILURE_CATEGORY_LABELS.get(key, key)}：{len(names)} 首 — '
            f'{retry_text}；建议：{suggestion} — {sample}{more}')
    lines.append('  ' + PLAYBACK_VS_DOWNLOAD_NOTE)
    return lines


# ============ 日志脱敏 ============
# 音源返回的直链带签名（query 里常有 token/sign/expires），报错文本里也可能
# 带 Cookie/Authorization。日志与结构化诊断都只能留「可公开的证据」。
# 这里只做展示层打码，绝不改动真正用于下载的 URL。
_URL_IN_TEXT_RE = re.compile(r'https?://[^\s<>]+', re.IGNORECASE)
_SECRET_HEADER_RE = re.compile(
    r'(?i)\b(cookie|set-cookie|authorization|proxy-authorization)\s*[:=]\s*[^\r\n]+')
_SECRET_PARAM_RE = re.compile(
    r'(?i)\b(access_token|refresh_token|token|signature|sign|auth|authorization|'
    r'expires|deadline|nonce|ticket|key)\s*=\s*[^&\s,;]+')
_BEARER_RE = re.compile(r'(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}')
_JWT_RE = re.compile(r'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}')


def _redact_url_text(raw):
    """把单个 URL 变成可公开的形态：保留 scheme/host/path，去掉签名参数。"""
    try:
        parts = urlsplit(raw)
    except Exception:
        return '<url>'
    host = parts.hostname or ''
    try:
        port = parts.port
    except Exception:
        port = None
    if port:
        host = f'{host}:{port}'
    segs = []
    for seg in (parts.path or '').split('/'):
        # 很长的随机路径段也当作签名 token 打码（保留 host 便于定位 CDN）
        if len(seg) >= 48 and re.fullmatch(r'[A-Za-z0-9_\-%.~]+', seg):
            segs.append('<redacted>')
        else:
            segs.append(seg)
    path = '/'.join(segs)
    suffix = '?<redacted>' if (parts.query or parts.fragment) else ''
    return f'{parts.scheme}://{host}{path}{suffix}'


def redact_sensitive(text, limit=None):
    """把日志/诊断文本里的完整签名 URL、Cookie、token 与授权头打码。

    规则：
      · http(s) URL 去掉 userinfo / query / fragment，过长的随机路径段也打码；
      · Cookie / Authorization 等头整行打码；
      · 常见 token 查询参数、Bearer/Basic 与 JWT 打码。
    不修改用于下载的原始 URL，只处理要展示/落盘的文字。
    """
    if text is None:
        return ''
    s = str(text)
    try:
        s = _URL_IN_TEXT_RE.sub(lambda m: _redact_url_text(m.group(0)), s)
        s = _SECRET_HEADER_RE.sub(lambda m: f'{m.group(1)}: <redacted>', s)
        s = _SECRET_PARAM_RE.sub(lambda m: f'{m.group(1)}=<redacted>', s)
        s = _BEARER_RE.sub('<redacted-auth>', s)
        s = _JWT_RE.sub('<redacted-jwt>', s)
    except Exception:
        return '<diagnostic redacted>'
    if limit is not None and len(s) > int(limit):
        return s[:int(limit)] + '…'
    return s


# ============ 结构化阶段记录（##TASK## / ##STAGE## / ##SUMMARY##） ============
#
# 每首歌任务一条 TaskTrace：阶段耗时（秒→毫秒）、候选数、预取命中、
# 重试次数、最终音质、失败错误码与可读建议。task_id = 序号+阶段，用于把
# 并发线程的输出对上同一首歌。
STAGE_LABELS = {
    'sourceWait': '等待音源恢复',
    'linkFetch': '等待音源响应',
    'crossSourceSearch': '搜索替代来源',
    'probe': '探测下载地址',
    'transfer': '传输中',
    'validate': '校验音质与身份',
    'downgrade': '降低音质重试',
    'retry': '二次重试',
}

_ACTIVE_TRACE = threading.local()
_TASK_TRACES = []
_TASK_TRACES_LOCK = threading.Lock()


def current_task_trace():
    """当前线程正在处理的任务的 TaskTrace；没有则返回 None。"""
    return getattr(_ACTIVE_TRACE, 'trace', None)


def trace_add_stage(name, seconds):
    trace = current_task_trace()
    if trace is not None:
        trace.add_stage(name, seconds)


def trace_bump(name, n=1):
    trace = current_task_trace()
    if trace is not None:
        trace.bump(name, n)


class TaskTrace:
    """单首歌一次任务的阶段计时与结果记录。"""

    def __init__(self, task_id, song, requested_quality, phase='primary'):
        self.task_id = str(task_id)
        self.input_index = song.get('_input_index')
        self.name = str(song.get('name') or '')
        self.singer = str(song.get('singer') or '')
        self.source = str(song.get('source') or '')
        self.song_key = f'{self.singer}|{self.name}'
        self.requested_quality = str(requested_quality or '')
        self.phase = phase
        self.stages = {}
        self.counts = {}
        self.prefetch_hit = False
        self.candidate_count = 0
        self.final_quality = ''
        self.failure_category = ''
        self.failure_label = ''
        self.evidence = ''
        self.diagnostic = ''
        self.retryable = False
        self.suggestion = ''
        self.started_at = time.perf_counter()

    def add_stage(self, name, seconds):
        try:
            self.stages[name] = self.stages.get(name, 0.0) + max(0.0, float(seconds))
        except Exception:
            pass

    def bump(self, name, n=1):
        self.counts[name] = self.counts.get(name, 0) + int(n)

    def add_candidates(self, n):
        try:
            self.candidate_count += max(0, int(n))
        except Exception:
            pass

    def set_failure(self, error_text):
        detail = classify_failure_detail(error_text)
        self.failure_category = detail['category']
        self.failure_label = detail['label']
        self.retryable = detail['retryable']
        self.suggestion = detail['suggestion']
        self.evidence = detail['evidence']
        self.diagnostic = detail['diagnostic']

    def snapshot(self, outcome, final_quality=''):
        total_ms = round((time.perf_counter() - self.started_at) * 1000.0, 1)
        stages = {k: round(v * 1000.0, 1) for k, v in self.stages.items()}
        stages['total'] = total_ms
        return {
            'taskId': self.task_id,
            'inputIndex': self.input_index,
            'name': self.name,
            'singer': self.singer,
            'songKey': self.song_key,
            'source': self.source,
            'requestedQuality': self.requested_quality,
            'finalQuality': final_quality or self.final_quality,
            'phase': self.phase,
            'outcome': outcome,
            'prefetchHit': bool(self.prefetch_hit),
            'candidateCount': self.candidate_count,
            'counts': dict(self.counts),
            'stagesMs': stages,
            'failureCategory': self.failure_category,
            'failureLabel': self.failure_label,
            'retryable': bool(self.retryable),
            'suggestion': self.suggestion,
            'evidence': self.evidence,
            'diagnostic': self.diagnostic,
        }


def emit_stage_event(trace, stage):
    """发一条「当前阶段」事件给 GUI（不会进入日志区）。"""
    if trace is None:
        return
    try:
        payload = {
            'taskId': trace.task_id,
            'song': f'{trace.singer} - {trace.name}' if trace.singer else trace.name,
            'stage': stage,
            'text': STAGE_LABELS.get(stage, stage),
        }
        print('##STAGE## ' + json.dumps(payload, ensure_ascii=False), flush=True)
    except Exception:
        pass


@contextlib.contextmanager
def timed_stage(stage):
    """计时一个阶段并广播「当前阶段」；当前线程没有活动 trace 时无副作用。"""
    trace = current_task_trace()
    if trace is None:
        yield
        return
    emit_stage_event(trace, stage)
    t0 = time.perf_counter()
    try:
        yield
    finally:
        trace.add_stage(stage, time.perf_counter() - t0)


@contextlib.contextmanager
def optional_timed_stage(stage, enabled):
    """enabled 为真时等价于 timed_stage，否则什么都不做。"""
    if not enabled:
        yield
        return
    with timed_stage(stage):
        yield


class SourceScheduler:
    """按音源隔离的取链并发闸门、超时退避与恢复探测。

    只有 source_timeout 才视为「这个音源当前过载」：降低该源并发并进入
    有上限的指数退避。502/SSL 等 gateway_or_transport 不惩罚音源（那更
    可能是 CDN/代理），鉴权/格式/质量等当前能力边界也不惩罚。
    cooldown 到期后只放一个请求做恢复探测，成功就恢复并发，再超时则加倍退避。
    """

    def __init__(self, max_concurrency=8, min_concurrency=1,
                 base_backoff=1.0, max_backoff=8.0, clock=None, sleep=None):
        self.max_concurrency = max(1, int(max_concurrency))
        self.min_concurrency = max(1, min(int(min_concurrency), self.max_concurrency))
        self.base_backoff = max(0.0, float(base_backoff))
        self.max_backoff = max(self.base_backoff, float(max_backoff))
        self.clock = clock or time.time
        self.sleep = sleep or time.sleep
        self._cond = threading.Condition(threading.Lock())
        self._states = {}

    def reset(self):
        with self._cond:
            self._states.clear()
            self._cond.notify_all()

    def _state(self, source):
        st = self._states.get(source)
        if st is None:
            st = {'limit': self.max_concurrency, 'in_flight': 0,
                  'timeout_streak': 0, 'cooldown_until': 0.0, 'probing': False}
            self._states[source] = st
        return st

    def acquire(self, source, deadline=None, stop_event=None):
        """等到可以发该源的下一个取链请求，返回 token。

        deadline 是绝对 monotonic 时间；若剩余预算已不够等退避，直接抛
        TimeoutError，让上层把「预算耗尽」记进失败诊断，而不是白等到超时。
        """
        source = str(source or '')
        while True:
            wait_for = None
            with self._cond:
                st = self._state(source)
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError('用户请求停止')
                    now = self.clock()
                    if deadline is not None and now >= deadline:
                        raise TimeoutError('等待音源退避时单曲时间预算耗尽')
                    if st['probing']:
                        self._cond.wait(0.05)
                        continue
                    if now < st['cooldown_until']:
                        if deadline is not None and st['cooldown_until'] >= deadline:
                            raise TimeoutError('等待音源退避时单曲时间预算耗尽')
                        wait_for = st['cooldown_until'] - now
                        break
                    if st['timeout_streak'] > 0:
                        # 退避到期：只放一个「恢复探测」请求，其它人等它的结果
                        if st['in_flight'] == 0:
                            st['probing'] = True
                            st['in_flight'] = 1
                            return {'source': source, 'probe': True}
                        self._cond.wait(0.05)
                        continue
                    if st['in_flight'] < st['limit']:
                        st['in_flight'] += 1
                        return {'source': source, 'probe': False}
                    self._cond.wait(0.05)
            # 锁外睡退避时间（可注入 sleep，测试里用假时钟推进）
            if wait_for is not None:
                if wait_for > 0:
                    self.sleep(min(wait_for, 0.25))

    def finish(self, token, error_text=None):
        """归还槽位并按错误类型更新该音源健康状态。

        error_text 为 None 表示请求成功；只有 source_timeout 触发退避，
        其它错误不会把 502/SSL/鉴权限制误判成源端过载。
        """
        if not isinstance(token, dict):
            return
        source = str(token.get('source') or '')
        with self._cond:
            st = self._state(source)
            if st['in_flight'] > 0:
                st['in_flight'] -= 1
            was_probe = bool(token.get('probe'))
            if was_probe:
                st['probing'] = False
            if error_text is None:
                st['timeout_streak'] = 0
                st['cooldown_until'] = 0.0
                if was_probe:
                    st['limit'] = self.max_concurrency
                else:
                    st['limit'] = min(self.max_concurrency, st['limit'] + 1)
            elif classify_failure_category(error_text) == 'source_timeout':
                st['timeout_streak'] += 1
                st['limit'] = max(self.min_concurrency, st['limit'] - 1)
                delay = min(self.max_backoff,
                            self.base_backoff * (2 ** (st['timeout_streak'] - 1)))
                st['cooldown_until'] = self.clock() + delay
            self._cond.notify_all()


_SOURCE_SCHEDULER = SourceScheduler()


class _AnyStopEvent:
    """把两个 Event 当成一个：任一 set 即视为要停止（预取线程同时看全局停止）。"""

    def __init__(self, first, second):
        self.first = first
        self.second = second

    def is_set(self):
        return self.first.is_set() or self.second.is_set()


@contextlib.contextmanager
def source_slot(source, deadline=None, stop_event=None):
    """占一个音源级槽位；本次请求成功或失败都会更新该音源健康状态。"""
    stop = stop_event if stop_event is not None else DOWNLOAD_STOP_EVENT
    if stop is not DOWNLOAD_STOP_EVENT:
        stop = _AnyStopEvent(stop, DOWNLOAD_STOP_EVENT)
    with timed_stage('sourceWait'):
        token = _SOURCE_SCHEDULER.acquire(source, deadline=deadline, stop_event=stop)
    try:
        yield token
    except BaseException as exc:
        _SOURCE_SCHEDULER.finish(token, str(exc) or 'unknown')
        raise
    else:
        _SOURCE_SCHEDULER.finish(token, None)


def record_task_trace(trace, outcome, final_quality=''):
    """把任务结果写入汇总并打印 ##TASK## 结构化行。"""
    data = trace.snapshot(outcome, final_quality)
    with _TASK_TRACES_LOCK:
        _TASK_TRACES.append(data)
    try:
        print('##TASK## ' + json.dumps(data, ensure_ascii=False), flush=True)
    except Exception:
        pass
    return data


def reset_task_traces():
    with _TASK_TRACES_LOCK:
        _TASK_TRACES.clear()


def task_traces_snapshot():
    with _TASK_TRACES_LOCK:
        return [dict(t) for t in _TASK_TRACES]


def _percentile(values, p):
    """最近秩百分位（p 取 0–100）；空列表返回 None。"""
    vals = sorted(float(v) for v in values or [])
    if not vals:
        return None
    if len(vals) == 1:
        return round(vals[0], 1)
    k = (len(vals) - 1) * (float(p) / 100.0)
    f = int(k)
    c = min(f + 1, len(vals) - 1)
    if f == c:
        return round(vals[f], 1)
    return round(vals[f] + (vals[c] - vals[f]) * (k - f), 1)


def build_run_summary(total_seconds, success, fail, skip):
    """汇总本次任务：阶段耗时分位、请求数、重试数（供基准对比）。"""
    traces = task_traces_snapshot()
    primary = [t for t in traces if t.get('phase') == 'primary']
    retry = [t for t in traces if t.get('phase') == 'retry']
    # 阶段分位只统计首轮（primary）：基准要求首轮与二次重试分开报告，
    # 二次重试的耗时单独放在 retryTotalMs，不跟首轮样本混在一起。
    stage_names = ('sourceWait', 'linkFetch', 'crossSourceSearch', 'probe',
                   'transfer', 'validate', 'downgrade')
    p50 = {}
    p90 = {}
    for name in stage_names:
        # 用「键是否存在」而不是 >0 判断：极快阶段四舍五入后可能是 0.0 ms，
        # 它仍然是有效样本，不能被丢掉（否则汇总在快测试里会变成 None）。
        vals = [t.get('stagesMs', {}).get(name) for t in primary
                if t.get('stagesMs', {}).get(name) is not None]
        p50[name] = _percentile(vals, 50)
        p90[name] = _percentile(vals, 90)
    totals = {}
    for field in ('linkRequests', 'linkAttempts', 'searchRequests', 'probeRequests',
                  'downloadAttempts', 'downloadRetries'):
        totals[field] = sum(int(t.get('counts', {}).get(field, 0)) for t in traces)
    attempted = [t for t in primary if t.get('outcome') not in ('skip', 'stopped')]
    # 「每首请求数」按首轮可比较样本算，不把二次重试请求混进分母。
    primary_link_requests = sum(int(t.get('counts', {}).get('linkRequests', 0))
                                for t in primary)
    avg_requests = (round(primary_link_requests / len(attempted), 2)
                    if attempted else 0)
    return {
        'totalMs': round(float(total_seconds) * 1000.0, 1),
        'success': success,
        'fail': fail,
        'skip': skip,
        'firstPassSuccess': sum(1 for t in primary if t.get('outcome') == 'success'),
        'retrySongs': len(retry),
        'retrySuccess': sum(1 for t in retry if t.get('outcome') == 'success'),
        'retryTotalMs': round(sum(float(t.get('stagesMs', {}).get('retry', 0))
                                  for t in retry), 1),
        'prefetchHits': sum(1 for t in primary if t.get('prefetchHit')),
        'stageP50Ms': p50,
        'stageP90Ms': p90,
        'counts': totals,
        'primaryLinkRequests': primary_link_requests,
        'avgLinkRequestsPerAttemptedSong': avg_requests,
        'attemptedSongs': len(attempted),
    }


def write_failed_file(directory, items):
    """用 v2 格式重写 failed.txt（items 为空则删除该文件）。

    为什么整份重写而不是追加：重试成功后必须把成功的歌**移出**清单，
    否则清单只增不减，用户点「重试」永远在重下已经下好的歌。
    写入用「临时文件 + 替换」，避免写到一半崩溃留下半份清单。
    """
    path = Path(directory) / FAILED_FILE_NAME
    if not items:
        safe_unlink(path)
        return
    lines = [FAILED_HEADER_V2, f"# {time.strftime('%Y-%m-%d %H:%M')}"]
    for item in items:
        record = {
            'name': item.get('name', ''),
            'singer': item.get('singer', ''),
            'source': item.get('source', ''),
            'interval': item.get('interval', ''),
            'error': item.get('error', ''),
        }
        # id/meta 可选：有就存，重试时能直接命中原平台记录
        if item.get('id'):
            record['id'] = item['id']
        if item.get('meta'):
            record['meta'] = item['meta']
        lines.append(json.dumps(record, ensure_ascii=False))
    content = '\n'.join(lines) + '\n'
    tmp = path.with_name(path.name + '.tmp')
    # 目录里的文件常被杀软实时扫描/索引服务短暂占用，Windows 上表现为
    # PermissionError(errno 13)。失败清单写不进去 = 用户没法「重试失败的歌」，
    # 所以这里重试几次（短退避），再不行就退回直接覆盖写（放弃原子性，
    # 但至少把清单保住；坏处仅是被强杀时可能留半份文件）。
    last_exc = None
    for attempt in range(3):
        try:
            tmp.write_text(content, encoding='utf-8')
            os.replace(tmp, path)
            return
        except OSError as exc:
            last_exc = exc
            safe_unlink(tmp)
            time.sleep(0.2 * (attempt + 1))
    try:
        path.write_text(content, encoding='utf-8')
        print(f'[警告] 失败清单已用非原子方式写入（{last_exc}）', file=sys.stderr, flush=True)
    except OSError as exc:
        print(f'[警告] 写入失败清单失败: {exc}', file=sys.stderr, flush=True)


# ============ 落雪数据库（只读访问） ============


DB_OPEN_RETRIES = 3
DB_OPEN_RETRY_DELAY = 0.3

# 同一份数据库只复制一次（值 = 临时副本路径）。
_DB_TEMP_COPIES = {}
_DB_TEMP_LOCK = threading.Lock()


def db_temp_copy(path):
    """把数据库复制到临时目录，返回副本路径；同一源路径只复制一次。

    为什么要这一招（2026-11-29 作者实测）：打包版界面报
    「lx.data.db 打不开（unable to open database file）」，而同一份库
    用系统 Python 跑同一个引擎却完全正常，几分钟后再试打包版也正常。
    这说明文件本身没问题，是**那一刻被占用**（落雪桌面版正在写、或杀软
    正在扫描这个文件），只读打开也会被拒。

    复制一份到临时目录再打开，就能绕开占用：复制只需要读权限，
    而占用往往是「独占锁」而不是「禁止读」。代价是多占一份磁盘（几十 MB），
    但换来的是「歌单能列出来」，完全值得。
    """
    key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _DB_TEMP_LOCK:
        cached = _DB_TEMP_COPIES.get(key)
        if cached and os.path.exists(cached):
            return cached
        tmpdir = tempfile.mkdtemp(prefix='lx-db-')
        dst = os.path.join(tmpdir, os.path.basename(key))
        try:
            shutil.copy2(path, dst)
            # WAL 模式下未合并的数据在 -wal 里；不一起复制会少最近改动。
            for suffix in ('-wal', '-shm'):
                src = os.fspath(path) + suffix
                if os.path.exists(src):
                    try:
                        shutil.copy2(src, dst + suffix)
                    except OSError:
                        pass
        except BaseException:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise
        # 仅回收本进程创建的独占目录，不扫描或删除其他实例的副本。
        atexit.register(shutil.rmtree, tmpdir, ignore_errors=True)
        _DB_TEMP_COPIES[key] = dst
        return dst


def _connect_db_ro(db_path, retries=None):
    """以只读方式打开落雪音乐数据库（只读绝不写入，避免生成 -wal/-shm 及损坏用户数据）。
    注意：落雪桌面版可能正在运行且把数据库置于 WAL 模式，只读打开不会创建 -wal 文件。

    为什么要重试：实测「引擎刚解压完就被调用」时会偶发
    sqlite3.OperationalError: unable to open database file，
    而同一条命令稍后再跑就正常——怀疑是 _sqlite3.pyd / sqlite3.dll 刚落地
    还在被安全软件扫描，加载瞬时失败。用户看到的是「读取歌单失败」，
    重试一两次就能自愈，比让用户自己反复点按钮好得多。
    """
    attempts = DB_OPEN_RETRIES if retries is None else max(1, int(retries))
    last = None
    for i in range(attempts):
        conn = None
        try:
            conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
            # 连接成功但文件不可读时，connect 本身不会抛；这里立刻做一次轻查询，
            # 让「打不开」在重试循环里就暴露出来，而不是等到调用方 execute 才炸。
            conn.execute('SELECT 1').fetchone()
            return conn
        except sqlite3.OperationalError as exc:
            last = exc
            # 探针失败必须关掉连接：句柄留着会让文件删不掉/被占用。
            # 注意「垃圾文件」抛的是 DatabaseError（不是 OperationalError），
            # 所以关闭动作放在下面统一的 except 里，不能只写在 OperationalError 分支。
            _safe_close(conn)
            if i + 1 < attempts:
                time.sleep(DB_OPEN_RETRY_DELAY)
        except Exception:
            # 非 OperationalError（文件内容不是数据库、参数错误等）重试无意义，直接抛；
            # 但同样要先关连接，否则调用方清理临时文件会撞 WinError 32。
            _safe_close(conn)
            raise
    # 直连重试都失败：多半是文件被独占（落雪桌面版在写 / 杀软在扫）。
    # 复制到临时目录再打开，绕开占用。
    conn = None
    try:
        copy = db_temp_copy(db_path)
        conn = sqlite3.connect(f'file:{copy}?mode=ro', uri=True)
        conn.execute('SELECT 1').fetchone()
        print(f'[警告] 数据库被占用，已改用临时副本读取：{copy}', file=sys.stderr, flush=True)
        return conn
    except Exception:
        _safe_close(conn)
    raise last if last is not None else sqlite3.OperationalError('unable to open database file')


def _safe_close(conn):
    """尽力关闭连接；None 与已关闭连接都安全跳过。"""
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


@contextlib.contextmanager
def _db_ro(db_path):
    """只读数据库连接的上下文管理器：保证异常路径也会关闭连接。

    直接用 `conn = _connect_db_ro(...)` 再 `conn.close()` 的写法，
    一旦中间的 execute/转换抛异常就会泄漏连接——每个连接持有文件句柄，
    批量下载（几百首）时可能把句柄耗尽，表现成后续查询全部失败。
    """
    conn = _connect_db_ro(db_path)
    try:
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


# 替代源查询缓存：同一进程内同一首歌只查一次库。
# 16 并发下每首歌都开一次「全表拉取 + Python 过滤」会造成明显的数据库争用，
# 缓存后既少开连接也少做重复过滤。key = (db_path, song_id)。
_ALT_SOURCE_CACHE = {}
_ALT_SOURCE_LOCK = threading.Lock()
# 缓存条目上限：超出即清空（该缓存只用于单首歌的重复查询去重，清空无副作用）
_ALT_SOURCE_CACHE_MAX = 800

# 正在下载中的歌曲键集合（歌手+歌名，严格归一化）。
#
# 用途：防止**同一首歌的多条记录被并发下载**。歌单里同一首曲子常有多条
# 平台记录（kw/wy/tx 各一份），它们会被调度器同时派发给不同 worker；
# 而每个 worker 用「磁盘上是否已存在」判重时目录里都还没有，于是同一首歌
# 被并行下载多遍，重复消耗音源配额与带宽，最后互相覆盖同一个文件名。
# 实测本机 804 条记录里有 53 组「同名同歌手、id 不同」。
_inflight_songs = set()
_inflight_lock = threading.Lock()


def get_alternative_sources(db_path, song):
    """查找同曲的其他平台记录（替代源回退）。

    **严格匹配**：歌名与歌手都必须是「归一化后完全相等」（只忽略空白/大小写/全半角）。
    不再把「出山」与「出山 (DJ版)」、「萌妹进行曲」与「萌妹进行曲（高阶萌妹成长指南）」
    当成同一首——真实库里这类同键冲突有 35 组，模糊匹配正是下错歌的主因。

    若来源是导入的 .lxmc/.json 歌单文件（非 SQLite），无数据库可查，返回空列表。
    """
    if is_lxmc_file(str(db_path)):
        return []
    # 数据库不存在/不可读时静默返回空：替代源只是「锦上添花」，
    # 不该因为它把整首歌的下载流程抛异常（单曲下载、清单重试都可能没有库）。
    if not Path(str(db_path)).is_file():
        return []

    target_name = strict_song_key(song['name'])
    target_singer = strict_song_key(song['singer'])
    if not target_name:
        return []

    cache_key = (str(db_path), str(song.get('id') or ''), target_name, target_singer)
    with _ALT_SOURCE_LOCK:
        cached = _ALT_SOURCE_CACHE.get(cache_key)
    if cached is not None:
        return [dict(r) for r in cached]

    # 取「同名的其它平台记录」当替代源。
    #
    # 这里曾经写成 `WHERE source != ? AND name != ? AND name LIKE ?`，
    # 而后面的 Python 过滤又要求 `strict_song_key(name) == target_name`：
    # 「name != 当前歌名」与「name 完全等于当前歌名」互相排斥，
    # 导致**替代源永远返回空列表**——查一次白查，多平台兜底形同不存在。
    # 正确条件是「换平台 + 同名」，由 LIKE 前缀先把候选集压小（走索引），
    # 再由 strict_song_key 做精确复核（把「晴天」与「晴天 (Live)」区分开）。
    with _db_ro(db_path) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, name, singer, source, interval, meta
            FROM my_list_music_info
            WHERE source != ? AND name LIKE ?
            ORDER BY CASE source WHEN 'tx' THEN 0 WHEN 'wy' THEN 1 WHEN 'kw' THEN 2 WHEN 'kg' THEN 3 ELSE 4 END
        """, (song['source'], target_name.replace('%', '').replace('_', '') + '%'))
        cand = [dict(r) for r in cur.fetchall()]

    rows = []
    seen = set()
    for r in cand:
        # 歌名必须完全一致（含括号内的版本后缀）
        if strict_song_key(r['name']) != target_name:
            continue
        # 歌手：目标歌手为空时不做限制，否则必须完全一致
        if target_singer and strict_song_key(r['singer']) != target_singer:
            continue
        if r['id'] in seen:
            continue
        seen.add(r['id'])
        rows.append(r)

    with _ALT_SOURCE_LOCK:
        # 上限保护：700 首的批量下载会逐首写入缓存，虽然单条很小，
        # 但配合「二次重试」会翻倍。超出上限时直接清空重来——
        # 这个缓存只用于「同一首歌查两次」的去重，清空无正确性影响。
        if len(_ALT_SOURCE_CACHE) >= _ALT_SOURCE_CACHE_MAX:
            _ALT_SOURCE_CACHE.clear()
        _ALT_SOURCE_CACHE[cache_key] = [dict(r) for r in rows]
    return rows


def _pick_quality_field(qualitys, quality, field):
    """从落雪的 `_qualitys` 表里取指定音质对应的字段（hash / size 等）。

    落雪数据结构形如：
        {"128k": {"hash": "AAA", "size": "4.47 MiB"},
         "320k": {"hash": "BBB"}, "flac": {"hash": "CCC"}}
    各平台/各版本可能用 `qualitys`（数组）而非 `_qualitys`（字典），
    数组形态里每项形如 {"type": "320k", "hash": "BBB"}，两种都支持。

    按「请求档位 → 更高档位 → 更低档位」的顺序查找：
    请求 flac 但只有 320k 时用 320k 的 hash，好过直接用 128k 的。
    """
    want = str(quality or '').lower()
    order = ['128k', '192k', '320k', 'flac', 'flac24bit']
    idx = order.index(want) if want in order else order.index('320k')
    # 先同级，再从高到低，最后从低到高
    pref = ([order[idx]]
            + list(reversed(order[idx + 1:]))
            + list(reversed(order[:idx])))
    table = {}
    if isinstance(qualitys, dict):
        table = qualitys
    elif isinstance(qualitys, list):
        for item in qualitys:
            if isinstance(item, dict):
                key = str(item.get('type') or item.get('quality') or '').lower()
                if key:
                    table[key] = item
    for q in pref:
        entry = table.get(q)
        if isinstance(entry, dict) and entry.get(field):
            return entry[field]
    return None


def get_music_info(row, quality=None):
    """从数据库行构建音源所需的 musicInfo。

    quality：请求的音质档位。传入时会从 `_qualitys` 中挑出该档位专属的
    hash/字段——酷狗等平台每个档位是不同的 hash，不区分就永远拿 128k。
    """
    meta = {}
    try:
        meta = json.loads(row['meta'] or '{}')
    except Exception:
        pass
    info = {
        'name': row['name'],
        'singer': row['singer'],
        'source': row['source'],
        'interval': row.get('interval'),
    }
    # 展开 meta 中的字段
    info.update(meta)
    # 兼容不同字段名（各音源期望不同的 ID 字段）
    sid = info.get('songId')
    if sid is not None:
        if 'id' not in info or info['id'] is None:
            info['id'] = sid
        if 'songmid' not in info or info['songmid'] is None:
            info['songmid'] = str(sid)
    elif 'songmid' in info and ('songId' not in info or info['songId'] is None):
        info['songId'] = info['songmid']
    elif info.get('id') is not None and 'songId' not in info:
        # 失败清单重试路径：meta 里只有 `id`（没有 songId/songmid）时，
        # 把它补齐成音源脚本普遍读取的字段名。缺这一步时，
        # 「重试失败的歌」永远拿不到 songId，只能靠按名搜索兜底。
        info['songId'] = info['id']
        if 'songmid' not in info:
            info['songmid'] = str(info['id'])

    # 统一剥掉平台前缀：数据库 id 形如 `wy_30070747`、`kw_55219`，
    # 而所有音源要的都是纯 ID（30070747 / 55219）。
    # 少这一步，单曲下载（--song-file 路径）会把带前缀的 id 传给音源导致取链失败。
    for key in ('id', 'songId', 'songmid'):
        val = info.get(key)
        if isinstance(val, str):
            stripped = re.sub(r'^[A-Za-z]{2}_', '', val)
            if stripped != val:
                info[key] = stripped
    # 酷狗等平台**每个音质档有各自的 hash**，并不是一首歌一个 hash。
    # 落雪在 meta 顶层也放了 `hash`，但那**固定是 128k 那个**；
    # 这里以前只在 `'hash' not in info` 时才从 `_qualitys` 里补，于是顶层
    # 那个 128k hash 一直生效——请求 flac/320k 也拿到 128k 文件，
    # 随后被「音质不达标」拒掉，表现为「这个源什么音质都下不了」。
    # 因此必须**主动覆盖**顶层 hash，按请求档位取对应值。
    # `_qualitys`（字典）与 `qualitys`（数组）两种形态并存，都要认。
    if quality:
        for key in ('_qualitys', 'qualitys'):
            qs = info.get(key)
            if not qs:
                continue
            picked = _pick_quality_field(qs, quality, 'hash')
            if picked:
                info['hash'] = picked
                break
    if not info.get('hash'):
        for key in ('_qualitys', 'qualitys'):
            qs = info.get(key)
            if isinstance(qs, dict):
                for q in ('320k', '128k', 'flac'):
                    entry = qs.get(q)
                    if isinstance(entry, dict) and entry.get('hash'):
                        info['hash'] = entry['hash']
                        break
            elif isinstance(qs, list):
                for item in qs:
                    if isinstance(item, dict) and item.get('hash'):
                        info['hash'] = item['hash']
                        break
            if info.get('hash'):
                break
    return info


def list_playlists(db_path):
    """列出所有歌单"""
    result = []
    with _db_ro(db_path) as conn:
        cur = conn.cursor()
        # 默认列表、收藏列表（内置）
        for lid, lname in (('default', '默认列表'), ('love', '我的收藏')):
            cur.execute("SELECT COUNT(*) FROM my_list_music_info_order WHERE listId=?", (lid,))
            cnt = cur.fetchone()[0]
            if cnt > 0:
                result.append({'id': lid, 'name': lname, 'cnt': cnt})
        # 自定义歌单
        cur.execute("""
            SELECT ml.id, ml.name,
                   (SELECT COUNT(*) FROM my_list_music_info_order mio WHERE mio.listId = ml.id) as cnt
            FROM my_list ml
            ORDER BY ml.position
        """)
        for r in cur.fetchall():
            result.append({'id': r[0], 'name': r[1], 'cnt': r[2]})
    return result


def get_songs(db_path, playlist_id):
    """获取歌单内所有歌曲"""
    with _db_ro(db_path) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT mi.id, mi.name, mi.singer, mi.source, mi.interval, mi.meta
            FROM my_list_music_info mi
            JOIN my_list_music_info_order mio ON mio.musicInfoId = mi.id
            WHERE mio.listId = ?
            ORDER BY mio."order"
        """, (playlist_id,))
        rows = [dict(r) for r in cur.fetchall()]
    # 去重（同一首歌可能出现多次）
    seen = set()
    songs = []
    for r in rows:
        if r['id'] in seen:
            continue
        seen.add(r['id'])
        songs.append(r)
    return songs


# ============ 取链预取：把「等链接」和「下载」拆开 ============
#
# 实测（2026-11-28，8 首 / 16 并发，真实下载）：
#   取链接 23~154 秒/首，下载只有 1.4~22 秒。
# 也就是说千兆带宽绝大部分时间是空转的，卡在「等音源给链接」上。
# 这里用后台线程提前替后面的歌取链，worker 拿到就直接下载。
#
# 两个缓存都必须有 TTL：音源给的直链带签名，几分钟后失效，
# 把过期链接当成可用，只会让下载在 URL 阶段失败、白跑一遍。
PREFETCH_TTL = 300.0          # 预取到的直链最多用 5 分钟
_SEARCH_TTL = 300.0           # 跨源搜索结果同样有有效期
_PREFETCH = {}                # (song_key, source, quality) -> (ts, cands)
_SEARCH_CACHE = {}            # (name, singer) -> (ts, cands)
_PREFETCH_FAILURES = {}       # 预取失败记录：key -> (ts, 错误文本)
_PREFETCH_RUNNING = {}        # 仅在后台真正发起请求时登记，排队中的任务让前台优先
_PREFETCH_DISPATCHED = set()  # 已交给前台的歌不再补做预取
_PREFETCH_LOCK = threading.Lock()


def prefetch_cache_key(song, source, quality):
    """预取缓存的键。用歌曲身份而不是 id：同一首歌可能在歌单里有多条记录。"""
    try:
        return (f"{song.get('singer','')}|{song.get('name','')}",
                str(source or ''), str(quality or ''))
    except Exception:
        return None


def prefetch_store(key, cands):
    if not key or not cands:
        return
    with _PREFETCH_LOCK:
        _PREFETCH[key] = (time.time(), list(cands))


def prefetch_mark_dispatched(song, quality):
    """投递给下载线程之前就登记，避免排队中的预取重复请求。"""
    key = prefetch_cache_key(song, song.get('source'), quality)
    with _PREFETCH_LOCK:
        _PREFETCH_DISPATCHED.add(key)


def _wait_for_prefetch(future, deadline):
    """等待后台同一首的结果，不持有缓存锁或音源槽位。"""
    while not future.done():
        if DOWNLOAD_STOP_EVENT.is_set():
            raise InterruptedError('用户请求停止')
        remaining = deadline - time.time()
        if remaining <= 0:
            return None
        wait([future], timeout=min(remaining, 0.1))
    return future.result()


def prefetch_take(key, deadline=None):
    """只取用一次。首个候选在途时短暂等待，超时或失败后回到实时取链。"""
    if not key:
        return None
    with _PREFETCH_LOCK:
        entry = _PREFETCH.pop(key, None)
        if entry:
            ts, cands = entry
            return cands if time.time() - ts <= PREFETCH_TTL else None
        pending = _PREFETCH_RUNNING.pop(key, None) if deadline is not None else None
    if pending is not None:
        now = time.time()
        # 给正式取链至少保留一半剩余预算，避免慢预取拖垮降档。
        with timed_stage('linkFetch'):
            return _wait_for_prefetch(pending, now + min(1.0, (deadline - now) / 2))
    return None


def _read_next_candidates(server, cursor):
    """同一轮内只等一批就绪候选，返回的游标只在原服务上有效。"""
    more = server.request('urlMore', cursor=cursor, progressive=True)
    if not more.get('ok'):
        raise RuntimeError(more.get('error') or '备选取链失败')
    candidates = more.get('candidates') or []
    if candidates and more.get('cursor') is not None:
        return _FirstCandidates(candidates, more['cursor'])
    return candidates


def remaining_candidates(batch, server, source, deadline):
    """首个候选被拒后，等待后台备选或向当前服务续取，不重发整轮请求。"""
    if batch.backups is not None:
        with timed_stage('linkFetch'):
            return _wait_for_prefetch(batch.backups, deadline) or []
    with source_slot(source, deadline=deadline):
        with timed_stage('linkFetch'):
            trace_bump('linkContinuations')
            return _read_next_candidates(server, batch.cursor)


def prefetch_note_failure(key, error):
    """记录一次预取失败（只是诊断，不影响正式流程的实时取链兜底）。"""
    if not key:
        return
    with _PREFETCH_LOCK:
        _PREFETCH_FAILURES[key] = (time.time(), str(error)[:300])


def prefetch_failure_take(key):
    """取走预取失败记录；没有则返回 None（供结构化诊断引用）。"""
    if not key:
        return None
    with _PREFETCH_LOCK:
        entry = _PREFETCH_FAILURES.pop(key, None)
    return entry[1] if entry else None


def search_cache_store(name, singer, cands):
    if not cands:
        return
    with _PREFETCH_LOCK:
        _SEARCH_CACHE[(str(name or ''), str(singer or ''))] = (time.time(), list(cands))


def search_cache_take(name, singer):
    key = (str(name or ''), str(singer or ''))
    with _PREFETCH_LOCK:
        entry = _SEARCH_CACHE.get(key)
        if not entry:
            return None
        ts, cands = entry
        if time.time() - ts > _SEARCH_TTL:
            _SEARCH_CACHE.pop(key, None)
            return None
        return list(cands)


def prefetch_clear():
    """每批开始前清空，避免上一批的过期数据混进来。"""
    with _PREFETCH_LOCK:
        _PREFETCH.clear()
        _SEARCH_CACHE.clear()
        _PREFETCH_FAILURES.clear()
        _PREFETCH_DISPATCHED.clear()
        _PREFETCH_RUNNING.clear()


def prefetch_queue_items(songs, args):
    """按预取键去重，跳过前台首批任务和没有 source 的条目。

    共享队列的入队阶段就按 prefetch_cache_key 去重，所以同一首歌在歌单里
    有多条记录（不同 id、同歌手同名同源）时只会有一个待办；worker 之间
    再通过 queue.Queue 的原子 get 领取，保证一次任务里每个键最多被一个
    worker 领取。没有 source 的条目（老 v1 失败清单等）不参与预取。
    """
    items = []
    seen = set()
    quality = getattr(args, 'quality', '')
    first_window = min(32, max(0, getattr(args, 'workers', 0)))
    for index, song in enumerate(songs or []):
        try:
            source = song.get('source')
        except Exception:
            continue
        if not source:
            continue
        key = prefetch_cache_key(song, source, quality)
        if not key or key in seen:
            continue
        seen.add(key)
        if index < first_window:
            continue
        items.append((key, song))
    return items


def start_prefetcher(songs, args, make_server, workers=3):
    """启动后台取链线程，按共享队列领取待预取歌曲。

    返回 stop_event；调度结束时 set 它让线程退出。
    线程数刻意保守（默认 3）：每个预取线程持有一个 Node 音源服务（约 100MB RSS），
    拉太多反而会因为平台限流把整体拖慢（见 C17）。

    队列是共享的（不是每个线程各扫一遍整张歌单）：queue.Queue 的 get 是
    原子领取，再配合 prefetch_queue_items 的键去重，确保一次任务里每个
    歌曲键最多只由一个 worker 领取。worker 的取链异常只记录在预取失败表，
    不会终止其它歌曲的预取，也不影响正式流程的实时取链兜底。
    """
    stop_event = threading.Event()
    if not songs or workers <= 0:
        return stop_event
    pending = queue.Queue()
    for item in prefetch_queue_items(songs, args):
        pending.put(item)
    if pending.empty():
        return stop_event
    quality = getattr(args, 'quality', '')
    thread_count = min(workers, pending.qsize())

    def publish(key, pending_first, result):
        # 前台已经接手 Future 时不再写入缓存，避免同一批链接被重复消费。
        with _PREFETCH_LOCK:
            if _PREFETCH_RUNNING.get(key) is pending_first:
                del _PREFETCH_RUNNING[key]
                if result and not stop_event.is_set():
                    _PREFETCH[key] = (time.time(), result)
        pending_first.set_result(result)

    def _loop():
        server = None
        try:
            server = make_server()
        except Exception:
            return
        try:
            while True:
                DOWNLOAD_GATE.wait(stop_event)
                if stop_event.is_set() or DOWNLOAD_STOP_EVENT.is_set():
                    break
                if _dir_unwritable_reason:
                    break
                try:
                    key, song = pending.get_nowait()
                except queue.Empty:
                    break
                try:
                    if stop_event.is_set() or DOWNLOAD_STOP_EVENT.is_set():
                        break
                    if _dir_unwritable_reason:
                        break
                    source = song.get('source')
                    if not source:
                        continue
                    with _PREFETCH_LOCK:
                        if key in _PREFETCH_DISPATCHED or key in _PREFETCH:
                            continue
                    first = Future()
                    backups = None
                    try:
                        info = get_music_info(song, quality)
                        with source_slot(source, stop_event=stop_event):
                            # 等音源额度期间前台可能已经取走任务，发请求前再原子核对。
                            with _PREFETCH_LOCK:
                                if key in _PREFETCH_DISPATCHED or key in _PREFETCH or stop_event.is_set():
                                    continue
                                _PREFETCH_RUNNING[key] = first
                            cands = server.get_urls(source, info, quality, progressive=True,
                                                    deadline=time.time() + 40)
                            if isinstance(cands, _FirstCandidates):
                                # 后台服务会继续处理下一首，游标不能交给另一个进程。
                                # 先交付首个候选，剩余结果由本线程收集，失败才需要等待。
                                backups = Future()
                                publish(key, first, _FirstCandidates(cands, None, backups))
                                while not stop_event.is_set() and not DOWNLOAD_STOP_EVENT.is_set():
                                    cands = _read_next_candidates(server, cands.cursor)
                                    if not isinstance(cands, _FirstCandidates):
                                        backups.set_result(cands)
                                        break
                                    # 逐批唤醒等待者，下一批仍由持有游标的后台服务收集。
                                    pending_backup = Future()
                                    backups.set_result(_FirstCandidates(cands, None, pending_backup))
                                    backups = pending_backup
                            else:
                                publish(key, first, cands or None)
                    except Exception as exc:
                        # 预取只是加速：失败只记下来供诊断，正式流程会实时取链。
                        if not stop_event.is_set():
                            prefetch_note_failure(key, exc)
                    finally:
                        if not first.done():
                            publish(key, first, None)
                        if backups is not None and not backups.done():
                            backups.set_result([])
                finally:
                    pending.task_done()
        finally:
            try:
                server.close()
            except Exception:
                pass

    for _ in range(thread_count):
        threading.Thread(target=_loop, name='url-prefetch', daemon=True).start()
    return stop_event


# ============ 音频直链：强制直连（不走系统代理） ============
#
# 实测（2026-11-29，用户机器开着 Clash 系统代理 7896）：
#   一次 233 首的下载里出现大量「分片下载失败: HTTP Error 502: Bad Gateway」
#   与「SSL: UNEXPECTED_EOF_WHILE_READING」。
# 这两类都是**代理侧**的典型症状（代理转发音频大流量时中断/回 502），
# 而不是 CDN 本身的问题。音频直链是普通公网 http(s)，直连更快也更稳。
#
# 因此音频下载统一走一个显式禁用代理的 opener：
# ProxyHandler({}) 会覆盖 http_proxy / https_proxy 等环境变量的自动探测。
_DIRECT_OPENER = None
_DIRECT_OPENER_LOCK = threading.Lock()


def _direct_opener():
    """返回一个忽略代理环境变量的 urllib opener（首次调用时创建）。"""
    global _DIRECT_OPENER
    with _DIRECT_OPENER_LOCK:
        if _DIRECT_OPENER is None:
            _DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return _DIRECT_OPENER


def open_audio_url(req, timeout):
    """打开音频直链（不走代理）。语义与 urlopen 一致，异常类型也一致。"""
    return _direct_opener().open(req, timeout=timeout)


# ============ 下载引擎（多线程分片 + 断点续传） ============
# 支持 Range 的文件按大小动态分片并行下载再合并；不支持 Range 时退化为
# 单线程流式下载。每次重试前清理残留 .part 分片，失败重试按指数退避。
#
# 分片策略（实测调优）：CDN 常对单连接限速，多连接能显著提速，
# 但分片过多会带来额外握手开销，因此按文件大小分档。


# 记录「哪些主机在分 6 片时会 SSL EOF」。实测某些 CDN 在 6 片以上会握手失败，
# 一旦失败就记住，后续对同一主机降回 4 片，避免每次都先失败一遍再降级。
_MULTIPART_HOST_FAILURES = {}
_MULTIPART_HOST_LOCK = threading.Lock()


def _parts_ceiling_for_host(url):
    """该主机允许的最大分片数（默认 6；曾经失败过的降为 4）。"""
    try:
        host = (urlsplit(url).hostname or '').lower()
    except Exception:
        host = ''
    with _MULTIPART_HOST_LOCK:
        return 4 if _MULTIPART_HOST_FAILURES.get(host) else 6


def _note_parts_failure(url):
    """记录某主机分片失败，后续降回 4 片。"""
    try:
        host = (urlsplit(url).hostname or '').lower()
    except Exception:
        return
    with _MULTIPART_HOST_LOCK:
        _MULTIPART_HOST_FAILURES[host] = _MULTIPART_HOST_FAILURES.get(host, 0) + 1


def _choose_parts(total_size, measured_speed=None, url=None):
    """按文件大小与实测速度选择分片数。

    实测结论（同一 CDN，30MB FLAC）：
        单连接可能 3s（9.5 MB/s），也可能 13s（0.8 MB/s）——**波动极大**，
        取决于 CDN 节点给这个连接分配多少带宽。
        4 分片稳定在 ~10 MB/s；6 片以上反而 SSL EOF 失败。
    → 策略：先测一小段速度，单连接够快就不分片；慢则切 4 片并行。
      既避免对快节点做无用分片，又能在被限速时靠多连接提速。
    """
    if not total_size or total_size < _MULTIPART_MIN_SIZE:
        return 1
    ceiling = _parts_ceiling_for_host(url) if url else 6
    if measured_speed is None:
        return min(4, ceiling)
    # 单连接 >= 3 MB/s 说明没被限速，分片只会多付握手开销。
    if measured_speed >= 3 * 1024 * 1024:
        return 1
    # 被限速：大文件（>20MB，多为无损）用 6 片把连接数拉满；
    # 小文件用 4 片——分太多每片的固定开销占比就高了。
    big = total_size >= 20 * 1024 * 1024
    want = 6 if big else 4
    return max(1, min(want, ceiling))


# 探测结果缓存：同一 URL 在重试/降档时会再探测一次（DNS+TLS+首包往返），
# 批量下载下这部分开销纯属重复。进程内记住 (total_size, speed_class) 即可。
# 只缓存几十秒内的结果：CDN 会换节点，太久的数据会误导分片决策。
_PROBE_CACHE = {}
_PROBE_CACHE_TTL = 60.0
_PROBE_CACHE_MAX = 512


def _probe_cache_get(url):
    entry = _PROBE_CACHE.get(url)
    if not entry:
        return None
    ts, total_size, speed = entry
    if time.time() - ts > _PROBE_CACHE_TTL:
        _PROBE_CACHE.pop(url, None)
        return None
    return total_size, speed


def _probe_cache_put(url, total_size, speed):
    if len(_PROBE_CACHE) > _PROBE_CACHE_MAX:
        # 简单裁剪：丢掉最旧的一半，避免无界增长
        oldest = sorted(_PROBE_CACHE.items(), key=lambda kv: kv[1][0])[: len(_PROBE_CACHE) // 2]
        for k, _ in oldest:
            _PROBE_CACHE.pop(k, None)
    _PROBE_CACHE[url] = (time.time(), total_size, speed)


def _response_range(resp):
    """解析 206 的字节区间。缺少精确起点和总长时不能安全拼接。"""
    value = resp.headers.get('Content-Range', '')
    match = re.fullmatch(r'bytes\s+(\d+)-(\d+)/(\d+)', value.strip(), re.I)
    if not match:
        raise RuntimeError('无效的 Content-Range')
    start, end, total = map(int, match.groups())
    if not start <= end < total:
        raise RuntimeError('响应字节范围越界')
    return start, end, total


def _open_probe(stack, url, headers, timeout, sample_bytes, stream):
    """探测大小、速度和前缀。自动分片时保留同一响应，生命周期由调用方管理。"""
    use_cache = sample_bytes >= 256 * 1024
    if use_cache:
        hit = _probe_cache_get(url)
        if hit is not None:
            return *hit, b'', None
    h = dict(headers)
    h['Range'] = 'bytes=0-' if stream else f'bytes=0-{sample_bytes - 1}'
    try:
        t0 = time.monotonic()
        resp = stack.enter_context(open_audio_url(Request(url, headers=h), timeout=timeout))
        total_size = None
        if resp.status == 206:
            start, _, total_size = _response_range(resp)
            if start != 0:
                raise RuntimeError('探测响应起点不是 0')
        ct = (resp.headers.get('Content-Type') or '').lower()
        if resp.status not in (200, 206) or any(x in ct for x in ('text/html', 'application/json', 'text/xml')):
            resp.close()
            return None, None, b'', None
        head = resp.read(sample_bytes)
        dt = time.monotonic() - t0
        # 极小的样本主要是建连时间，不能据此判定限速。
        speed = len(head) / dt if dt > 0 and len(head) >= 16 * 1024 else None
        if use_cache and total_size:
            _probe_cache_put(url, total_size, speed)
        return total_size, speed, head, resp
    except HTTPError as exc:
        exc.close()
    except (OSError, ValueError, RuntimeError, http.client.HTTPException):
        pass
    # 部分站点拒绝 Range，仍须尝试一次普通 GET。
    stack.close()
    return None, None, b'', None


def _probe_size_and_speed(url, headers, timeout, sample_bytes=256 * 1024):
    """只读取指定长度的探测样本，不持有后续连接。"""
    with contextlib.ExitStack() as stack:
        size, speed, head, _ = _open_probe(stack, url, headers, timeout, sample_bytes, False)
        return size, speed, head


def _is_private_host(host):
    """判断主机名是否指向本机/内网。

    音源脚本是不可信的，若允许它把候选 URL 指向 127.0.0.1 或内网段，
    就能靠「响应耗时/状态码差异」枚举本机与内网服务（SSRF-lite）。
    正常音乐 CDN 不可能落在这些地址上，因此一律拒绝。
    """
    if not host:
        return True
    h = host.strip('[]').lower()
    if h in ('localhost', 'localhost.localdomain', 'ip6-localhost', 'ip6-loopback'):
        return True
    if h.endswith('.local') or h.endswith('.internal') or h.endswith('.localhost'):
        return True
    # 纯 IPv4 / IPv6 字面量
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False  # 普通域名，交还给 DNS
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    )


def is_safe_http_url(url):
    """只接受 http/https 绝对地址，且拒绝本机/内网主机。

    候选 URL 来自第三方音源脚本（不可信）。若不校验协议，
    `file:///C:/...` 会被 urlopen 当本地文件读出来，等同于给音源脚本
    一个「任意读文件」的原语；`ftp://` 等同理。
    """
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url.strip())
    except Exception:
        return False
    if parts.scheme.lower() not in ('http', 'https'):
        return False
    if not parts.netloc:
        return False
    # 端口一并取出再判 host：netloc 可能形如 host:8080 或 user@host:8080
    try:
        host = parts.hostname
    except Exception:
        return False
    return not _is_private_host(host)


class _IncompleteTransfer(RuntimeError):
    """服务器提前断开，可以从已写入的字节处继续。"""


def download_file(url, dest_path, timeout=120, retries=3, parts=None):
    """下载文件：优先多线程分片并行，不支持 Range 时退化为单线程流式；支持断点续传。

    parts=None 时按文件大小自动决定分片数（见 `_choose_parts`）。
    """
    # 纵深防御：即使调用方漏检，这里也拒绝非 http(s) 协议。
    if not is_safe_http_url(url):
        raise RuntimeError(f'不支持的下载协议（仅允许 http/https）: {str(url)[:80]}')
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    last_error = None
    for attempt in range(retries + 1):
        DOWNLOAD_GATE.wait()
        if DOWNLOAD_STOP_EVENT.is_set():
            raise InterruptedError('用户请求停止')
        if attempt > 0:
            trace_bump('downloadRetries')
        try:
            headers = {'User-Agent': 'Mozilla/5.0', 'Accept': 'audio/*,*/*;q=0.8', 'Referer': url}
            if dest_path.exists() and dest_path.stat().st_size:
                # 已有前缀时直接续传，不用重读文件开头。
                with timed_stage('transfer'):
                    _download_sequential(url, dest_path, timeout, headers)
                return True
            with contextlib.ExitStack() as stack:
                with timed_stage('probe'):
                    trace_bump('probeRequests')
                    if parts is None:
                        total_size, speed, head, response = _open_probe(
                            stack, url, headers, timeout, 256 * 1024, True)
                        n_parts = _choose_parts(total_size, speed, url)
                    else:
                        total_size, _, _ = _probe_size_and_speed(url, headers, timeout, sample_bytes=1)
                        n_parts, head, response = parts, b'', None
                if not total_size or n_parts <= 1:
                    with timed_stage('transfer'):
                        _download_sequential(url, dest_path, timeout, headers,
                                             preloaded=head, response=response)
                    return True
            with timed_stage('transfer'):
                while n_parts > 1:
                    try:
                        _multipart_download(url, dest_path, total_size, n_parts, headers, timeout)
                        return True
                    except (ssl.SSLError, ConnectionError):
                        # 并发连接被断开：先从 6 片退到 4 片，再失败则顺序下载。
                        _note_parts_failure(url)
                        n_parts = 4 if n_parts > 4 else 1
                    except _RangeUnsatisfiable:
                        # 服务器忽略分片、响应错位或探测大小过期，改用完整 GET。
                        _PROBE_CACHE.pop(url, None)
                        n_parts = 1
                    trace_bump('multipartFallbacks')
                    if DOWNLOAD_STOP_EVENT.is_set():
                        raise InterruptedError('用户请求停止')
                _download_sequential(url, dest_path, timeout, headers)
            return True
        except Exception as e:
            last_error = e
            # 无论中断还是普通失败，都必须清理分片临时文件。
            # 原实现在「停止」分支直接 raise，跳过了下面的清理，
            # 导致中途停止后目录里残留 .part0/.part1… 这些无主文件。
            #
            # 注意：分片文件是 `<目标名>.part0`，即「目标名再拼 .partN」，
            # 因此这里要用字符串拼接而不是 with_suffix —— 后者会把 .part 当扩展名替换掉。
            base = str(dest_path)
            for i in range(16):
                safe_unlink(Path(f'{base}.part{i}'))
            if DOWNLOAD_STOP_EVENT.is_set():
                raise InterruptedError('用户请求停止')
            if isinstance(e, HTTPError):
                e.close()
                if e.code in (401, 403, 404, 410):
                    break
            if attempt < retries or (_is_permission_error(last_error) and attempt < retries + 2):
                # 权限类错误多半是「文件正被别的线程/扫描器占着」，属短暂竞争：
                # 退避短一点、并额外多给 2 次机会（真实并发下 1s 退避经常仍撞上）。
                # 上限 retries+2，避免目录真的不可写时无限重试。
                if _is_permission_error(last_error):
                    time.sleep(min(0.3 * (2 ** attempt), 2))
                else:
                    time.sleep(min(2 ** attempt, 8))
    if isinstance(last_error, (_IncompleteTransfer, http.client.IncompleteRead)):
        safe_unlink(dest_path)
    raise RuntimeError(f'下载失败: {last_error}')


# 分片并行下载门槛：小于此大小的文件用单线程，避免小文件分片开销。
# 1MB 起分片：实测 CDN 单连接常被限速，连 2-3MB 的 320k 文件分片也有收益。
_MULTIPART_MIN_SIZE = 1 * 1024 * 1024


def _download_sequential(url, dest_path, timeout, headers, preloaded=b'', response=None):
    """从首次响应继续流式写入；中断重试时从本地已有长度接着请求。"""
    existing = 0
    resp = response
    if resp is None:
        existing = dest_path.stat().st_size if dest_path.exists() else 0
        h = dict(headers)
        if existing:
            h['Range'] = f'bytes={existing}-'
        try:
            resp = open_audio_url(Request(url, headers=h), timeout=timeout)
        except HTTPError as exc:
            if not existing or exc.code not in (403, 404, 416):
                raise
            # 旧断点越界或服务器拒绝 Range，改发普通 GET。
            exc.close()
            safe_unlink(dest_path)
            existing = 0
            resp = open_audio_url(Request(url, headers=headers), timeout=timeout)
    with resp:
        content_type = (resp.headers.get('Content-Type') or '').lower()
        if any(x in content_type for x in ('text/html', 'application/json', 'text/xml')):
            safe_unlink(dest_path)
            raise RuntimeError(f'返回错误页: {content_type}')
        length = resp.headers.get('Content-Length')
        expected = int(length) if length is not None else None
        if resp.status == 206:
            try:
                start, end, size = _response_range(resp)
                if start != existing or (expected is not None and expected != end - start + 1):
                    raise RuntimeError('续传响应范围与请求不符')
            except RuntimeError:
                safe_unlink(dest_path)
                raise
            expected = size
        elif resp.status == 200:
            # 服务器忽略续传请求，响应从 0 起，应覆盖本地前缀。
            existing = 0
        else:
            safe_unlink(dest_path)
            raise RuntimeError(f'HTTP {resp.status}')
        total = existing + len(preloaded)
        with open(dest_path, 'ab' if existing else 'wb') as out:
            if preloaded:
                out.write(preloaded)
                add_downloaded_bytes(len(preloaded))
            while True:
                DOWNLOAD_GATE.wait()
                if DOWNLOAD_STOP_EVENT.is_set():
                    out.close()
                    safe_unlink(dest_path)
                    raise InterruptedError('用户请求停止')
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
                add_downloaded_bytes(len(chunk))
        if expected is not None and total != expected:
            if total > expected:
                safe_unlink(dest_path)
            raise _IncompleteTransfer(f'下载不完整: 收到 {total} 字节，应为 {expected}')
        if total < 1024:
            safe_unlink(dest_path)
            raise RuntimeError(f'文件过小({total} bytes)，可能是错误页')
    return total


def _download_part(url, start, end, part_path, headers, timeout, total_size):
    """下载 [start, end] 字节范围到独立临时分片文件。

    **必须**校验实际写入字节数：CDN 中途断流时 resp.read() 只是返回空，
    循环会正常结束，分片文件变短但不报错。若不校验，合并出来的文件
    中间会缺一段，而头部（含时长信息）往往完好，四重校验因此照常通过，
    用户拿到的是一个播放到中途就断掉的残损文件。
    """
    h = dict(headers)
    h['Range'] = f'bytes={start}-{end}'
    req = Request(url, headers=h)
    expected = end - start + 1
    try:
        resp = open_audio_url(req, timeout=timeout)
    except HTTPError as exc:
        # 416 出现在分片路径上，说明「探测到的总大小」比服务器实际内容大
        # （链接换成了更短的版本、CDN 缓存了旧长度、或探测时拿到了别的对象）。
        # 这时把错误原样抛给上层只会让整首歌失败，而实际内容是好的——
        # 交给 _multipart_download 的降级逻辑处理（改用顺序下载）。
        exc.close()
        if exc.code in (403, 404, 416):
            raise _RangeUnsatisfiable(f'分片 {start}-{end} 越界（共 {expected} 字节）')
        raise
    with resp:
        status = getattr(resp, 'status', 200)
        if status != 206:
            raise _RangeUnsatisfiable(f'分片响应非 206: {status}')
        try:
            received = _response_range(resp)
        except RuntimeError as exc:
            raise _RangeUnsatisfiable(str(exc)) from exc
        if received != (start, end, total_size):
            raise _RangeUnsatisfiable('分片响应的起止位置或总长度与探测不一致')
        written = 0
        with open(part_path, 'wb') as out:
            while True:
                DOWNLOAD_GATE.wait()
                if DOWNLOAD_STOP_EVENT.is_set():
                    raise InterruptedError('用户请求停止')
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                out.write(chunk)
                add_downloaded_bytes(len(chunk))
                written += len(chunk)
    if written != expected:
        safe_unlink(part_path)
        raise RuntimeError(f'分片不完整: 收到 {written} 字节，应为 {expected}')


def _multipart_download(url, dest_path, total_size, parts, headers, timeout):
    """多线程分片并行下载，最后按顺序合并到 dest_path。"""
    dest = Path(dest_path)          # 兼容调用方传 str
    base = str(dest)
    part_size = (total_size + parts - 1) // parts
    jobs = []
    for i in range(parts):
        start = i * part_size
        end = min(total_size - 1, start + part_size - 1)
        if start > end:
            break
        # 用字符串拼接而非 with_suffix：dest 可能是 `xxx.part`，
        # with_suffix 会把 `.part` 当成扩展名替换掉，导致分片名与清理逻辑对不上。
        pp = Path(f'{base}.part{i}')
        jobs.append((start, end, pp))
    if not jobs:
        raise RuntimeError('分片切分失败')

    def _worker(job):
        start, end, pp = job
        try:
            _download_part(url, start, end, pp, headers, timeout, total_size)
            return None
        except Exception as e:
            return e

    errors = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        for f in as_completed([pool.submit(_worker, j) for j in jobs]):
            err = f.result()
            if err:
                errors.append(err)
    if errors:
        for _, _, pp in jobs:
            safe_unlink(pp)
        # 保留能触发回退的异常类型，urllib 在建连时还可能包装一层 URLError。
        for err in errors:
            if isinstance(err, (InterruptedError, _RangeUnsatisfiable)):
                raise err
        for err in errors:
            cause = err.reason if isinstance(err, URLError) else err
            if isinstance(cause, (ssl.SSLError, ConnectionError)):
                raise cause
        raise RuntimeError(f'分片下载失败: {errors[0]}')

    # 按顺序合并各分片
    merged = 0
    with open(dest, 'wb') as out:
        for _, _, pp in jobs:
            with open(pp, 'rb') as pin:
                while True:
                    chunk = pin.read(1024 * 256)
                    if not chunk:
                        break
                    out.write(chunk)
                    merged += len(chunk)
    for _, _, pp in jobs:
        safe_unlink(pp)
    # 合并后按 Content-Range 声明的总大小复核一次。分片内部已有校验，
    # 这里是最后一道防线：避免「每片都对、拼接却少一截」这类错误落盘。
    if total_size and merged != total_size:
        safe_unlink(dest)
        raise RuntimeError(f'合并后大小不符: {merged} != {total_size}')
    return merged


# 音质档并行预取开关。默认关闭：实测在音源侧限流的环境下是负收益
# （并行请求与真正的取链抢配额，等不到结果还要再问一遍）。
QUALITY_PREFETCH_ENABLED = False

# 音质档并行取链：等待上限（秒）与全局并发闸门。
# 等待必须很短——音源单次取链可能 20–40s，等它等于把并行又拖回串行。
_QUALITY_PREFETCH_WAIT = 5.0
_QUALITY_PREFETCH_GATE = threading.Semaphore(12)


def _prefetch_quality_levels(song, source, cand, quality_levels, server, deadline):
    """并行向所有音质档要一次链接，结果写进预取缓存。

    为什么要并行：实测单档取链 20–40s，三档串行叠加正是「取链接 40–99s」的来源。
    并行后总耗时≈最慢的那一档，而不是三档之和。

    为什么写进预取缓存而不是直接返回：上层是逐档「取链→下载→校验」的串行逻辑，
    它按档位顺序消费缓存即可命中；某档被判「音质不达标」时还能继续用下一档的结果，
    不必再问一次音源。

    任何失败都只是「没预取到」，不抛异常——取链是尽力而为，正式流程会自己再问。
    """
    try:
        levels = [q for q in (quality_levels or []) if q]
        if len(levels) <= 1 or server is None:
            return
        remaining = deadline - time.time() if deadline else None
        if remaining is not None and remaining <= 1:
            return

        def _one(quality):
            key = prefetch_cache_key(song, source, quality)
            with _PREFETCH_LOCK:
                if key in _PREFETCH:
                    return
            got_gate = _QUALITY_PREFETCH_GATE.acquire(blocking=False)
            if not got_gate:
                # 闸门满了说明已经有一批并行请求在跑，这一个交给串行循环处理。
                return
            try:
                info = get_music_info(cand, quality)
                got = server.get_urls(source, info, quality)
                prefetch_store(key, got)
            except Exception:
                pass
            finally:
                _QUALITY_PREFETCH_GATE.release()

        # 档位最多 3–4 个。必须限制并发：16 个 worker 各开 4 个线程就是 64 个
        # 并发音源请求，会把平台打到限流，反而更慢。用一个全局闸门控制。
        threads = []
        for q in levels[:4]:
            t = threading.Thread(target=_one, args=(q,), daemon=True)
            t.start()
            threads.append(t)
        # 只等很短一段：等到的档位直接省掉串行等待，等不到的由串行循环自己去问
        # （那里本来就会走，功能不受影响）。
        # 教训：第一版这里按「单曲预算剩余」等，结果一首歌白等 60s——
        # 音源单次取链可能 20–40s，等它等于把并行又变回串行。
        deadline_wait = time.time() + _QUALITY_PREFETCH_WAIT
        for t in threads:
            left = deadline_wait - time.time()
            if left <= 0:
                break
            t.join(timeout=left)
    except Exception:
        pass


def _print_timing(song, url_cost, dl_cost, total):
    """输出单首歌耗时统计：取链接 / 下载 / 其他 / 合计，用于定位速度瓶颈。"""
    other = max(0.0, total - url_cost - dl_cost)
    print(f'[耗时] {song["name"]} - {song["singer"]}: '
          f'取链接 {url_cost:.1f}s / 下载 {dl_cost:.1f}s / 其他 {other:.1f}s / 合计 {total:.1f}s', flush=True)


def safe_unlink(path):
    """安全删除文件，沙箱环境失败时静默忽略"""
    try:
        if path and Path(path).exists():
            Path(path).unlink(missing_ok=True)
    except Exception:
        try:
            os.remove(path)
        except Exception:
            pass


# ============ 临时文件命名：每个下载尝试独占一个名字 ============
#
# 曾经的坑：临时文件名固定为「目标名.part」，分片是「目标名.part.partN」。
# 同一首歌在歌单里常有多条同名同歌手的记录（实测本机 804 条里有 53 组），
# 它们会被调度器同时派发给不同 worker；即便有 _inflight_songs 去重，
# 「主任务 + 重试队列」重叠时仍可能并发。两个线程写同一个 .part 时，
# Windows 上第二个 open(..., 'wb') 直接抛 PermissionError（errno 13），
# 表现为整批歌报 [Errno 13] Permission denied: 'xxx.part.part0'。
# 更糟的是 safe_unlink 会删掉对方正在写的文件。
#
# 因此改成「每次尝试一个独占名字，成功后原子改名到正式文件名」：
#   - 互相不再抢同一个句柄；
#   - 失败清理只清自己的临时文件；
#   - 谁最后改名谁胜出，结果仍是一份完整的歌。
_part_counter = itertools.count()


def unique_part_suffix():
    """生成进程内唯一的临时文件后缀（pid + 线程 id + 序号）。"""
    return f'.{os.getpid()}-{threading.get_ident()}-{next(_part_counter)}'


def _is_permission_error(exc):
    """判断异常是否属于「写不进去」（权限/只读/被安全软件拦截）。

    Windows 上文件被别的句柄占用时，Python 的 open(..., 'wb') 也会抛
    PermissionError（errno 13），所以这里不能假设一定是 ACL 问题。

    注意也要认「被包装过」的情况：download_file 重试耗尽后抛出的是
    RuntimeError(f'下载失败: {last_error}')，原始类型已经丢了，
    只能从文案里认（Python 的英文/中文系统消息 + WinError 编号）。
    """
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        # errno：5 = EACCES(Windows 拒绝访问) / 13 = EACCES/PermissionError
        # winerror：5 = ERROR_ACCESS_DENIED / 32 = ERROR_SHARING_VIOLATION
        # 注意 errno 32 在 POSIX 上是 EPIPE（连接断开），不能当权限错误，
        # 否则断流会被误判成「目录不可写」并触发多余的探针写盘。
        if (getattr(exc, 'errno', None) in (5, 13)
                or getattr(exc, 'winerror', None) in (5, 32)):
            return True
    msg = str(exc).lower()
    return ('permission denied' in msg
            or 'errno 13' in msg
            or 'winerror 5' in msg
            or '拒绝访问' in str(exc))


def describe_dir_unwritable(directory):
    """把「目录写不进去」翻译成用户能照做的说明。"""
    return (
        f'下载目录不可写：{directory}\n'
        f'  常见原因：安全软件（Kaspersky / Reason / 火绒 / Defender 的「受保护文件夹」）'
        f'拦截了未签名程序写入「音乐」「文档」等受保护目录；或该目录被设为只读、磁盘已满。\n'
        f'  怎么处理：把本程序与它的引擎加入安全软件信任区，或在「设置」里换一个下载目录'
        f'（例如 D:\\Music）。'
    )


def _temp_roots():
    """系统临时目录的几种写法（短名 8.3 / 长名 / %TMP% / Windows 下的 Temp）。"""
    roots = set()
    for cand in (tempfile.gettempdir(),
                 os.environ.get('TEMP'),
                 os.environ.get('TMP'),
                 os.path.join(os.environ.get('SystemRoot') or 'C:/Windows', 'Temp')):
        if not cand:
            continue
        for fn in (os.path.abspath, os.path.realpath):
            try:
                roots.add(os.path.normcase(fn(cand)))
            except Exception:
                pass
    return {r.rstrip('\\/') for r in roots if r}


def _is_under_temp(path):
    """判断 path 是否真的落在系统临时目录下（临时目录会被定期清理）。

    为什么要写得这么啰嗦：旧实现是「realpath 后做字符串 startswith」，
    有两个坑——
      ① 前缀比较会误判：C:\\TempX 用 startswith('C:\\Temp') 会被判成在临时目录里；
      ② 只认一种写法：Windows 上 %TEMP% 常是短名（C:\\Users\\GODKNO~1\\...），
         而落点路径可能是长名（C:\\Users\\God Know\\...），两者对不上就漏判。
    现在改成「规范化后按带分隔符的前缀比较」，并同时覆盖短名/长名/多来源。
    """
    try:
        target = os.path.normcase(os.path.abspath(os.fspath(path)))
    except Exception:
        return False
    for root in _temp_roots():
        if target == root or target.startswith(root + os.sep):
            return True
    return False


def build_location_marker(requested, actual, reason=None):
    """构造「文件实际保存到哪」的结构化标记行，供 GUI 直接解析。

    为什么需要机器可读的一行：用户设的目录写不进去时程序会自动换目录，
    这件事过去只写在日志流里（「已自动改用可写目录: …」）。批量下载时
    日志有几千行，用户根本不会看到那一行，结果是「下完了却找不到文件」。
    GUI 收到这一行就能直接把落点、原目录与原因显示成一条横幅。

    格式约定（改动需同步 Rust 侧 parse_location_marker 与前端类型）：
      ##LOCATION## {"requested":"…","actual":"…","reason":"…","fallback":true,"inTemp":false}
    """
    fallback = reason is not None
    payload = {
        'requested': os.fspath(requested),
        'actual': os.fspath(actual),
        'reason': str(reason) if fallback else '',
        'fallback': bool(fallback),
        'inTemp': bool(_is_under_temp(actual)),
    }
    # ensure_ascii=False：中文路径要直接可读（下游按 UTF-8 解码）。
    return '##LOCATION## ' + json.dumps(payload, ensure_ascii=False)


def pick_writable_download_dir(requested):
    """选一个**真的能写**的下载目录，返回 (目录, 提示信息或 None)。

    为什么需要：实测在某些机器上，安全软件（HIPS/受保护文件夹）会单独拦截
    我们的引擎进程创建目录，报 WinError 5 / Errno 13；而同一个目录用别的程序
    （甚至未签名的小 exe）却能正常创建。这类拦截我们没法绕过、也不该绕过，
    但**不该因此让整批下载直接失败**——用户要的是能下到歌。

    策略：优先用用户指定目录；建不了就依次试几个备选，命中即用，
    并通过返回的提示把「实际落点」明确告诉用户（不静默改变行为）。
    """
    requested = Path(requested)
    info = None
    try:
        requested.mkdir(parents=True, exist_ok=True)
        if check_dir_writable(requested)[0]:
            return requested, None
    except Exception as exc:
        info = exc

    candidates = []
    # 数据目录旁（引擎/程序自己的可写区，几乎总可写）
    # 注意 APP_DIR 是 str（os.path.dirname 的返回值），必须包成 Path 再用 /。
    # 之前写成 APP_DIR / 'downloads' 会抛 TypeError，又被下面的 except 静默吞掉，
    # 导致这个「几乎总可写」的首选回退目录永远失效。
    candidates.append(Path(APP_DIR) / 'downloads')
    # 用户音乐库下的固定名（仍符合用户预期位置）
    try:
        candidates.append(Path.home() / 'Music' / '落雪音乐下载')
    except Exception:
        pass
    candidates.append(Path(tempfile.gettempdir()) / '落雪音乐下载')
    try:
        candidates.append(Path.cwd() / '落雪音乐下载')
    except Exception:
        pass

    for cand in candidates:
        if cand == requested:
            continue
        try:
            cand.mkdir(parents=True, exist_ok=True)
        except Exception:
            continue
        if check_dir_writable(cand)[0]:
            reason = info if info is not None else '指定的下载目录不可写'
            # 这里**故意**不再拼接任何关于临时目录的提示文字。
            # 原因：这类提示原本有两个来源（引擎 reason + 前端按 inTemp 渲染），
            # 两边一旦不一致就出现作者截图里那种矛盾——实际落点是仓库目录，
            # 横幅却两次说它会被定期清理。
            # 现在唯一来源是 ##LOCATION## 里的 inTemp 字段，
            # 由前端按实际路径渲染，不会再和落点对不上。
            return cand, reason

    # 全都不行：把原始错误抛给调用方，由它给出可读说明
    raise _DirUnwritable(describe_dir_unwritable(requested))


def check_dir_writable(directory):
    """实测目录可写性：真的写一个探针文件再删掉。

    为什么不能只看权限位：安全软件的拦截、只读卷、磁盘满都不会体现在 ACL 上，
    只有真写一次才知道。返回 (可写, 失败原因)。

    **探针文件名必须与真实下载写的文件同类**。曾经踩过的坑：探针用点开头的
    隐藏式名字（.lx-write-probe...），被安全软件的「勒索防护」启发式拦下
    （拦截创建隐藏文件是常见反勒索规则），于是把「有 150+ 首成功下载」的目录
    误判成不可写，直接把整批下载拦死。现在依次试几种名字，任一成功即算可写：
      1. 与真实分片同款：<随机>.part     ← 最贴近实际行为
      2. 普通名字：lx-write-probe-<随机>.tmp
      3. 点开头（最后才试，只为兼容确实要求隐藏文件的环境）
    """
    directory = Path(directory)
    suffix = unique_part_suffix()
    candidates = [
        directory / f'lx-writetest{suffix}.part',
        directory / f'lx-write-probe{suffix}.tmp',
        directory / f'.lx-write-probe{suffix}',
    ]
    reasons = []
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return False, str(exc)
    for probe in candidates:
        created = False
        try:
            with open(probe, 'xb') as fp:
                created = True
                fp.write(b'probe')
            return True, ''
        except Exception as exc:
            reasons.append(f'{probe.name}: {exc}')
        finally:
            if created:
                safe_unlink(probe)
    return False, '; '.join(reasons)


AUDIO_EXTS = ('.mp3', '.m4a', '.flac', '.aac', '.wav', '.ogg', '.ape')

# 目录索引缓存：{目录绝对路径: (目录签名, {归一化文件名: 路径})}
#
# 为什么需要：song_exists_in_dir 原先每首歌都把整个下载目录扫一遍并逐项
# 做归一化比较。实测 500 首/500 文件的目录里，仅「判断是否已下载」就要
# 31.8 秒（单首均摊 63.5ms）；歌单越大越慢，且这批开销完全发生在下载之前，
# 用户会看到「点了下载却半天没动静」。
# 改成一次性建索引后，单首查询降到 O(1)。
#
# 索引会在下载成功落盘后增量更新（见 remember_downloaded），
# 因此同一次运行里重复下载不会漏判。
_DIR_INDEX = {}
_DIR_INDEX_LOCK = threading.Lock()


def _build_dir_index(download_dir):
    """扫描一次目录，建立「归一化文件名 → 路径」索引。"""
    index = {}
    try:
        for f in Path(download_dir).iterdir():
            try:
                if f.is_file() and f.suffix.lower() in AUDIO_EXTS:
                    index[strict_song_key(f.stem)] = f
            except OSError:
                continue   # 单个文件读不到属性不影响整体
    except OSError:
        pass
    return index


def _dir_signature(download_dir):
    """目录签名：用 (mtime_ns, 文件数) 判断目录是否被外部改动过。

    只读目录自身的 mtime 是一次 stat 系统调用，比遍历整个目录便宜几个数量级。
    增删文件都会更新目录 mtime，因此它能可靠地告诉我们「索引是否过期」。
    """
    try:
        st = Path(download_dir).stat()
        return (st.st_mtime_ns, getattr(st, 'st_size', 0))
    except OSError:
        return None


# 目录路径 → 已解析的绝对路径缓存。Path.resolve() 每次都要走文件系统，
# 在「每首歌查一次」的热路径上累积起来很可观（实测 500 次约 0.2s）。
_RESOLVED_DIRS = {}


def _resolve_dir(download_dir):
    # 统一用 os.fspath 转成字符串再当键：调用方可能传 str 也可能传 Path，
    # 两者 str() 结果相同，但直接拿对象当键会因类型不同而拆成两份缓存。
    key = os.fspath(download_dir)
    resolved = _RESOLVED_DIRS.get(key)
    if resolved is None:
        try:
            resolved = str(Path(key).resolve())
        except OSError:
            resolved = key
        _RESOLVED_DIRS[key] = resolved
    return resolved


def _dir_index_for(download_dir):
    """取目录索引；目录被外部改动过时自动重建。

    注意：**不能**在「查不到」时无脑重建。全新下载（一首都没下过）时
    每首歌都查不到，无脑重建等于每首都扫一遍目录——比原来的实现还慢。
    这里只依赖目录 mtime 判断是否需要刷新，未命中就直接返回 None。
    """
    key = _resolve_dir(download_dir)
    sig = _dir_signature(download_dir)
    with _DIR_INDEX_LOCK:
        cached = _DIR_INDEX.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    index = _build_dir_index(download_dir)
    with _DIR_INDEX_LOCK:
        _DIR_INDEX[key] = (sig, index)
    return index


def reset_dir_index(download_dir=None):
    """丢弃目录索引（下载目录变化或需要重新扫描时调用）。"""
    with _DIR_INDEX_LOCK:
        if download_dir is None:
            _DIR_INDEX.clear()
        else:
            _DIR_INDEX.pop(_resolve_dir(download_dir), None)


def remember_downloaded(download_dir, path):
    """把刚落盘的文件登记进索引，避免同一次运行里重复下载。

    登记后要同步刷新签名，否则下次 `_dir_index_for` 发现目录 mtime
    与记录不符，会白白重建一次索引。
    """
    try:
        p = Path(path)
        key = _resolve_dir(download_dir)
        with _DIR_INDEX_LOCK:
            entry = _DIR_INDEX.get(key)
            if entry is not None:
                entry[1][strict_song_key(p.stem)] = p
        # 目录刚被写过，签名已变；用最新签名把索引标记为「新鲜」
        sig = _dir_signature(download_dir)
        with _DIR_INDEX_LOCK:
            cur = _DIR_INDEX.get(key)
            if cur is not None:
                _DIR_INDEX[key] = (sig, cur[1])
    except Exception:
        pass


def _song_file_key(singer, name):
    return strict_song_key(sanitize_filename(f'{singer} - {name}'))


def song_exists_in_dir(download_dir, singer, name):
    """检查歌单中某首歌是否已下载（按「歌手 - 歌名」**严格**匹配任意扩展名）。

    严格等于「归一化后完全相同」：只忽略空白/大小写/全半角，
    绝不把「晴天」当成「晴天 (Live)」——否则用户要原版时会被错误跳过，
    拿到的是伴奏/Live 版，而且每次重跑都会跳过、永远得不到纠正。

    查的是进程内目录索引（见 `_dir_index_for`），不再每首歌都扫盘。
    """
    key = _song_file_key(singer, name)
    return _dir_index_for(download_dir).get(key)


def songs_for_link_fetch(songs, args):
    """根据一次目录快照估算预热和预取需求。正式任务仍逐首确认文件和音质。"""
    if getattr(args, 'upgrade_existing', False):
        return songs
    index = _dir_index_for(args.dir)
    if not index:
        return songs
    needed = []
    for song in songs:
        if DOWNLOAD_STOP_EVENT.is_set():
            break
        existing = index.get(_song_file_key(song['singer'], song['name']))
        try:
            if existing and existing.stat().st_size > 1024:
                continue
        except OSError:
            pass
        needed.append(song)
    return needed


class _DirUnwritable(RuntimeError):
    """内部信号：下载目录写不进去（只读 / 安全软件拦截 / 磁盘满）。

    单独一个类型，是因为它和「这首歌失败了」完全不同：整个目录都不能写，
    继续跑剩下的歌只会把同一行 Errno 13 刷满日志，必须整批中止。
    文案面向用户，直接展示即可。
    """


class _QualityShortfall(RuntimeError):
    """内部信号：下载内容本身合格，只是达不到当前请求的音质档位。

    与「内容不合格」区分开，是为了让跨档位复用（download_with_candidates 的
    reuse 参数）能保留已下好的文件。它是 RuntimeError 的子类，
    调用方无需特殊处理，错误文案与语义和普通失败一致。
    """


class _RangeUnsatisfiable(RuntimeError):
    """内部信号：服务器未能返回所请求的分片区间。

    成因通常是「探测到的总大小 > 实际大小」，例如链接被换成了更短的版本、
    CDN 缓存了旧长度。内容本身是好的，只是切片算错了，
    因此 _multipart_download 收到它应该降级为顺序下载，而不是判整首失败。
    """


def find_produced_target(dest_base):
    """在 dest_base 所在目录里找「已经落盘成品」的实际文件（按音频扩展名逐个试）。

    为什么不能猜扩展名：并发下胜出者写的是 .flac/.m4a/.ogg，而按「读文件头」猜
    扩展名时文件还不存在（dest_base 是不含扩展名的基名），detect_audio_ext 会
    回退成 .mp3 —— 于是找不到那个 .flac，白判一次失败（实测就是这样）。
    这里按 AUDIO_EXTS 逐个 exists 检查，任一命中即返回；都没有返回 None。
    """
    try:
        parent = Path(dest_base).parent
        name = Path(dest_base).name
    except Exception:
        return None
    for ext in AUDIO_EXTS:
        cand = parent / (name + ext)
        try:
            if cand.is_file() and cand.stat().st_size > 1024:
                return cand
        except OSError:
            continue
    return None


# ============ 跨源兜底候选：匹配规则与落盘缓存 ============

# 候选缓存文件名（写在下载目录里）。放下载目录而不是 AppData：
# 用户换目录重下时，缓存跟着音乐走；清理下载目录也就清理了缓存。
CANDIDATE_CACHE_FILE = '.lx-candidates.json'
CANDIDATE_CACHE_VERSION = 1
# 按名搜索缓存的候选 URL 也带签名/时效；与 search cache 一致，5 分钟后不再信任。
# 此前没有 TTL：真实测试里 3.8 天前缓存的候选被反复拿来下载（HTTP 410 Gone），
# 每次「重试失败的歌」都复用同一份失效链接，永远等不到重新搜索。
CANDIDATE_CACHE_TTL = 300.0
# 缓存是「读-改-写」，批量下载时多个 worker 线程会同时改同一份文件：
# 原子写只能保证不读坏，仍会丢条目（后写的覆盖先写的）。加锁串行化这一步。
CANDIDATE_CACHE_LOCK = threading.Lock()
# 跨源兜底候选的时长容差（秒）。作者口径：只收「时长只差 ±1 秒以内」的候选，
# 而且验收也按 ±1 秒。主路径（原源/替代源直查）仍用 verify_duration 默认的 15 秒，
# 免得把本来能用的主路径判死。
CANDIDATE_TOLERANCE_SEC = 1.0
# 版本噪声词：命中即视为「不是原版」，连候选都不收。
# 与文件的 VERSION_REJECT_KEYWORDS 口径一致，但这里判的是候选**元数据**（歌名文本），
# 不是下载后的标签，因此单独列一份不含正则分支的简单词表。
CANDIDATE_VERSION_NOISE = (
    '伴奏', '纯音乐', '翻唱', '卡拉ok', 'カラオケ', 'karaoke',
    'instrumental', 'off vocal', 'offvocal', 'remix', 'live', 'cover',
    'sped up', 'slowed', 'acoustic', 'demo', 'inst',
)


def candidate_has_version_noise(*texts):
    """候选的歌名/版本字段里是否带「非原版」词（伴奏/翻唱/Live/remix 等）。"""
    for text in texts:
        low = str(text or '').lower()
        if not low:
            continue
        for word in CANDIDATE_VERSION_NOISE:
            if word in low:
                return True
    return False


def candidate_title_key(text):
    """歌名归一化：全半角/大小写/空格 + 去掉括号后缀，用于跨源比较。

    为什么去括号后缀：同一个歌在不同音源里常写成「歌名 (电视剧版)」「歌名（Live）」；
    但**版本词已经由 candidate_has_version_noise 拦掉**，所以这里去掉括号内容是安全的。
    """
    s = strict_song_key(text)
    if not s:
        return ''
    s = re.sub(r'[\(\[【「][^\)\]】」]*[\)\]】」]', '', s)
    return s.strip()


def candidate_matches(name, singer, cand_name, cand_singer, cand_interval,
                      expected_interval=None, tol=CANDIDATE_TOLERANCE_SEC):
    """判断一条跨源候选是否是「要找的那首歌」。返回 (是否通过, 不通过原因)。

    规则（作者 2026-11-28 定）：
      1. 歌名归一化后必须一致；
      2. 歌手必须匹配（多歌手按集合比较，容忍异体字）；
      3. 时长差必须在 ±tol 内（默认 1 秒）；候选没带时长时不因此判死，
         交给下载后的实测时长校验兜底；
      4. 命中版本噪声词（伴奏/翻唱/Live/remix）直接丢掉。
    """
    if candidate_has_version_noise(cand_name, cand_singer):
        return False, '版本不符(伴奏/翻唱/Live/remix)'
    want = candidate_title_key(name)
    got = candidate_title_key(cand_name)
    if not want or not got:
        return False, '候选缺歌名'
    if want != got:
        return False, '歌名不符'
    if not _artist_matches_meta(singer, cand_singer):
        return False, '歌手不符'
    if expected_interval and cand_interval:
        try:
            diff = abs(float(cand_interval) - float(interval_to_seconds(expected_interval) or 0))
        except (TypeError, ValueError):
            diff = 0.0
        if diff > float(tol):
            return False, f'时长差 {diff:.1f}s 超出 ±{tol:g}s'
    return True, ''


def _artist_matches_meta(expected, actual):
    """按元数据比较歌手（不读文件标签）。多歌手按集合比较，容忍异体字与尾随标点。"""
    if not expected:
        return True
    if not actual:
        return False

    def norm(x):
        key = strict_song_key(x)
        key = ''.join(_HAN_VARIANT_TABLE.get(ch, ch) for ch in key)
        return key.rstrip('.．·・`\'" ')

    split_re = r'[、,，;&/]'
    exp = [norm(x) for x in re.split(split_re, str(expected)) if x.strip()]
    act = [norm(x) for x in re.split(split_re, str(actual)) if x.strip()]
    exp = [x for x in exp if x]
    act = [x for x in act if x]
    if not exp or not act:
        return False
    return any(e == a for e in exp for a in act)


def filter_cross_source_candidates(candidates, name, singer, expected_interval=None,
                                   tol=CANDIDATE_TOLERANCE_SEC):
    """把跨源候选过滤成「歌名+歌手符合、时长 ±tol」的那一批（保持原顺序）。

    返回 (通过列表, 被丢弃的条数)。排序沿用音源给的 score 顺序，
    不做二次打分：音源最了解自己的候选质量，我们只负责剔除明显不对的。
    """
    kept = []
    dropped = 0
    for cand in candidates or []:
        if not isinstance(cand, dict) or not cand.get('url'):
            dropped += 1
            continue
        ok, _why = candidate_matches(
            name, singer, cand.get('name'), cand.get('singer'), cand.get('interval'),
            expected_interval, tol)
        if ok:
            kept.append(cand)
        else:
            dropped += 1
    return kept, dropped


def candidate_cache_path(download_dir):
    """候选缓存文件路径（位于下载目录）。"""
    return Path(download_dir) / CANDIDATE_CACHE_FILE


def candidate_cache_key(name, singer):
    """缓存键：归一化后的「歌名|歌手」。"""
    return f'{candidate_title_key(name)}|{candidate_title_key(singer)}'


def load_candidate_cache(download_dir):
    """读取候选缓存；文件缺失/损坏时返回空表（缓存只是加速，坏了不能用就重建）。"""
    path = candidate_cache_path(download_dir)
    try:
        with open(path, 'r', encoding='utf-8') as fp:
            data = json.load(fp)
    except Exception:
        return {}
    if not isinstance(data, dict) or data.get('version') != CANDIDATE_CACHE_VERSION:
        return {}
    songs = data.get('songs')
    return songs if isinstance(songs, dict) else {}


def save_candidate_cache(download_dir, cache):
    """写回候选缓存（原子写 + 上限裁剪）。

    为什么必须原子：批量下载时多线程都会写这个文件，直接覆盖会读出半截 JSON，
    下次重试就白瞎了缓存（读失败等于没有）。
    """
    if not isinstance(cache, dict):
        return
    # 只保留最近 MAX 首歌，避免文件无限膨胀
    MAX_ENTRIES = 300
    if len(cache) > MAX_ENTRIES:
        ordered = sorted(cache.items(), key=lambda kv: kv[1].get('ts', 0), reverse=True)
        cache = dict(ordered[:MAX_ENTRIES])
    path = candidate_cache_path(download_dir)
    payload = {'version': CANDIDATE_CACHE_VERSION, 'songs': cache}
    tmp = path.with_name(path.name + unique_part_suffix() + '.tmp')
    try:
        with open(tmp, 'w', encoding='utf-8') as fp:
            json.dump(payload, fp, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        safe_unlink(tmp)


def store_candidates_for(download_dir, name, singer, candidates):
    """把某首歌的候选列表写进缓存（合并去重，保留最新时间戳）。"""
    if not candidates:
        return
    key = candidate_cache_key(name, singer)
    with CANDIDATE_CACHE_LOCK:
        cache = load_candidate_cache(download_dir)
        old_entry = cache.get(key) or {}
        old = old_entry.get('candidates') or []
        # 过期缓存不能因为「新结果合并写回」而复活：只合并仍在 TTL 内的旧候选。
        try:
            if not old_entry.get('ts') or time.time() - float(old_entry['ts']) > CANDIDATE_CACHE_TTL:
                old = []
        except (TypeError, ValueError):
            old = []
        merged = {}
        for cand in list(old) + list(candidates):
            url = (cand or {}).get('url')
            if url:
                merged[url] = cand
        cache[key] = {'name': name, 'singer': singer, 'ts': time.time(),
                      'candidates': list(merged.values())[:12]}
        save_candidate_cache(download_dir, cache)


def cached_candidates_for(download_dir, name, singer):
    """取某首歌上次搜到并缓存的候选（没有或已过期则空列表）。"""
    key = candidate_cache_key(name, singer)
    entry = load_candidate_cache(download_dir).get(key) or {}
    cands = entry.get('candidates')
    if not isinstance(cands, list):
        return []
    ts = entry.get('ts')
    try:
        if ts and time.time() - float(ts) > CANDIDATE_CACHE_TTL:
            return []
    except (TypeError, ValueError):
        return []
    return cands


def cross_source_batches(server, download_dir, song, retry, deadline):
    """先给可用缓存，取尽后才搜索。新批次只交付本轮尚未尝试的合格地址。"""
    name, singer, interval = song['name'], song['singer'], song.get('interval')
    seen = set()

    def filtered(raw):
        matched, dropped = filter_cross_source_candidates(raw, name, singer, interval)
        unique = []
        for cand in matched:
            url = cand['url']
            if isinstance(url, str) and url not in seen:
                seen.add(url)
                unique.append(cand)
        return unique, dropped

    if not retry:
        cached = search_cache_take(name, singer) or cached_candidates_for(download_dir, name, singer)
        candidates, dropped = filtered(cached)
        if candidates:
            yield '缓存', candidates, dropped

    if DOWNLOAD_STOP_EVENT.is_set():
        raise InterruptedError('下载已停止')
    remaining = min(SEARCH_TIME_BUDGET, deadline - time.time())
    if remaining <= 0:
        raise RuntimeError('单曲时间预算耗尽')
    # 已尝试过的缓存不能被旧时间戳或合并写入复活。即使搜索失败，下次也要取新地址。
    with _PREFETCH_LOCK:
        _SEARCH_CACHE.pop((str(name or ''), str(singer or '')), None)
    with CANDIDATE_CACHE_LOCK:
        cache = load_candidate_cache(download_dir)
        if cache.pop(candidate_cache_key(name, singer), None) is not None:
            save_candidate_cache(download_dir, cache)
    with timed_stage('crossSourceSearch'):
        trace_bump('searchRequests')
        searched = server.search_by_name_list(name, singer, interval, timeout=remaining)
    candidates, dropped = filtered(searched)
    if candidates:
        search_cache_store(name, singer, candidates)
        store_candidates_for(download_dir, name, singer, candidates)
    yield '新搜', candidates, dropped


def download_with_candidates(candidates, dest_base, expected_interval=None, expected_singer=None,
                             requested_quality='320k', reuse=None, interval_tolerance=15):
    """尝试多个候选 URL；每个候选都独立临时文件，避免坏链接污染下一个候选。
    可传 expected_singer 做歌手标签校验，防止翻唱版冒充原唱。
    requested_quality 决定音质校验门槛（请求 128k 就按 128k 验收，请求无损就必须真无损）。
    dest_base 为不含扩展名的目标路径；四重校验通过后按文件内容确定真实扩展名
    再落盘（URL 扩展名不可靠，避免把 FLAC 存成假 .mp3）。
    reuse：可选的 dict，用于跨音质档位复用「已下载且内容校验通过」的文件。
      降级序列会是 flac → 320k → 192k…，同一个候选在高档位可能因为
      「音质不达标」被拒，到低档位时又得整首重下一遍；只要时长/版本/歌手
      已经通过，内容本身是好的，重下纯属浪费带宽。命中时直接从 reuse 取内容指标。
    interval_tolerance：时长校验容差（秒）。跨源兜底传 1（作者口径：±1 秒以内），
      主路径用默认 15，避免把数据库时长略有出入的正常文件判死。
    返回 (音质标签, 实际保存路径)。"""
    errors = []
    # 只处理本次生成的临时路径。按歌名扫描无法区分别人的分片、同名前缀的成品。
    # 本次调用独占一个临时文件：并发下载同一首歌时不再互相抢句柄。
    # 见 unique_part_suffix() 的注释（Errno 13 就是这么来的）。
    base_part_path = Path(str(dest_base) + unique_part_suffix() + '.part')
    for cand in candidates:
        safe_unlink(base_part_path)
        url = cand.get('url')
        # 只允许 http(s)：候选 URL 来自第三方音源脚本，若不校验 scheme，
        # `file:///C:/Users/x/.ssh/id_rsa` 会被 urlopen 直接读出来并落成"歌曲文件"。
        if not is_safe_http_url(url):
            continue
        # 平台加密容器（.mgg/.mflac/.qmc*）无法解析时长与码率，四重校验必然失败。
        # 按后缀先判一次，省掉整首白下载（实测单个 .mgg 有 27MB）。
        if is_encrypted_audio_url(url):
            errors.append('加密格式(不可播放)')
            continue
        # 本次候选实际使用的临时文件：可能是新下载的，也可能复用上一档位的成果。
        # 复用文件**不属于**本轮清理范围，因此单独记一个标记。
        caching = False
        part_path = base_part_path
        trace_bump('downloadAttempts')
        try:
            # 同一首歌降到低档位时，若这个候选已经完整通过过一次内容校验，
            # 直接用它当时测得的文件（内容指标与档位无关，音质门槛另行判定）。
            cached = (reuse or {}).get(url)
            if cached and Path(cached).exists():
                part_path = Path(cached)
                caching = True
            else:
                download_file(url, part_path, retries=2)
                # 后缀看不出来时按文件头兜底：同一个音源可能用无扩展名的代理地址
                # 返回加密内容（形如 .../get?id=xxx），只有下载后才知道。
                if is_encrypted_audio_file(part_path):
                    raise RuntimeError('加密格式(不可播放)')
            with timed_stage('validate'):
                trace_bump('validations')
                if not verify_duration(part_path, expected_interval, tolerance=interval_tolerance):
                    raise RuntimeError(f'时长校验失败(预期{expected_interval}，容差±{interval_tolerance}s)')
                if is_rejected_version(part_path):
                    raise RuntimeError('版本不符(伴奏/翻唱/卡拉ok等)')
                if not artist_matches_downloaded(part_path, expected_singer):
                    raise RuntimeError('歌手不符(疑似翻唱版)')
                if not verify_quality(part_path, requested_quality):
                    # 内容本身没问题，只是这个档位不够高：把文件留给更低档位复用，
                    # 否则 320k 的文件在 flac 档被判掉后，降到 320k 还要再下一遍。
                    # 注意：这里抛出专用异常，绕开下面的通用清理——通用清理会
                    # 把刚存进 reuse 的文件删掉，使复用机制彻底失效。
                    if reuse is not None and not caching:
                        # 同一批里的不同 URL 不能共享临时文件，否则后一个会覆盖前一个。
                        keep = Path(str(dest_base) + unique_part_suffix() + '.part.reuse')
                        try:
                            base_part_path.replace(keep)
                            reuse[url] = str(keep)
                        except OSError:
                            pass  # 挪不动就放弃复用，功能不受影响
                    raise _QualityShortfall(f'音质不达标(低于 {requested_quality})')
            final_path = _path_with_ext(dest_base, detect_audio_ext(part_path))
            # 目标占用时统一由下方权限错误分支复验已存在的成品。
            os.replace(part_path, final_path)
            # 已经落盘成正式文件，复用缓存里的路径随之失效，必须摘掉，
            # 否则同一次运行里降到更低档位会拿到一个不存在的文件。
            if reuse is not None:
                reuse.pop(url, None)
            # 日志里展示**实测**音质：音源脚本自报的 quality 经常虚高
            # （16bit/44.1kHz 的普通 FLAC 被标成 flac24bit），直接用会误导用户。
            return (detect_actual_quality(final_path) or cand.get('quality', ''),
                    str(final_path))
        except _QualityShortfall as e:
            errors.append(f"{cand.get('quality', '?')}: {e}")
        except InterruptedError:
            # 用户停止：立刻放弃剩余候选并清掉半成品，不要继续试下一条链接。
            if not caching:
                safe_unlink(part_path)
            raise
        except Exception as e:
            # 内容不合格（时长/版本/歌手/加密）时，连同复用缓存一起丢掉，
            # 免得下一档位继续拿同一份坏文件反复校验。
            if not caching:
                safe_unlink(part_path)
            if reuse is not None and url in reuse:
                safe_unlink(reuse.pop(url, None))
            if _is_permission_error(e):
                # 三种可能，判别顺序很重要：
                #   a) 同一首歌被并发下载，文件句柄被对方占着 —— 对方会产出成品，
                #      本次直接算成功（不要报错、也不要重复重试）；
                #   b) 目录真的写不进去（只读 / 安全软件拦截 / 磁盘满）——
                #      必须整批中止并说明原因，不能刷 30 遍 Errno 13；
                #   c) 其他偶发占用 —— 按普通失败处理。
                produced = find_produced_target(dest_base)
                # 命中后仍要过校验：光看「有同名文件」就认成功，
                # 会把用户原有的旧文件（或并发方写坏的）当成这次下载的成果。
                if (produced is not None
                        and not is_encrypted_audio_file(produced)
                        and verify_duration(produced, expected_interval, tolerance=interval_tolerance)
                        and not is_rejected_version(produced)
                        and artist_matches_downloaded(produced, expected_singer)
                        and verify_quality(produced, requested_quality)):
                    return (detect_actual_quality(produced) or cand.get('quality', ''),
                            str(produced))
                dir_ok, _why = check_dir_writable(dest_base.parent)
                if not dir_ok:
                    raise _DirUnwritable(describe_dir_unwritable(dest_base.parent)) from e
            errors.append(f"{cand.get('quality', '?')}: {e}")
    # 清理残留 .part
    safe_unlink(base_part_path)
    raise RuntimeError('; '.join(errors))


def detect_actual_quality(path):
    """按文件内容推断**真实**音质档位（用于日志展示，不参与校验）。

    为什么需要它：落盘时记录的「音质标签」一直取音源脚本自报的 `quality`，
    而脚本经常把自己 16bit/44.1kHz 的普通 FLAC 报成 flac24bit。
    用户看到的 `[flac24bit]` 因此不可信——实测 32MB/138s 的文件被标成
    Hi-Res，实际是 16bit。这里按解析结果给出可信档位。
    无法解析时返回空串，由调用方回退到原标签。
    """
    try:
        from mutagen import File as MFile
        mf = MFile(path)
        if mf is None or mf.info is None:
            return ''
        if is_lossless_audio(mf):
            bits = int(getattr(mf.info, 'bits_per_sample', 0) or 0)
            sr = int(getattr(mf.info, 'sample_rate', 0) or 0)
            # Hi-Res 判定沿用常见口径：位深 > 16 或采样率 > 48kHz
            if bits > 16 or sr > 48000:
                return 'flac24bit'
            return 'flac'
        br = int(getattr(mf.info, 'bitrate', 0) or 0)
        if br >= 320000 * _BITRATE_TOLERANCE:
            return '320k'
        if br >= 192000 * _BITRATE_TOLERANCE:
            return '192k'
        if br > 0:
            return '128k'
    except Exception:
        pass
    return ''


def lower_quality_options(quality, min_quality='128k'):
    """返回当前音质及其以下音质，按优先级从高到低排列；最低不降到 min_quality 以下。
    min_quality 可取任意档位（128k/192k/320k/flac/flac24bit），表示允许的最低档位。
    例：quality=flac, min_quality=192k → [flac, 320k, 192k]"""
    ordered = ['128k', '192k', '320k', 'flac', 'flac24bit']  # 低 -> 高
    try:
        start = ordered.index(quality)
    except ValueError:
        return [quality]
    levels = list(reversed(ordered[:start + 1]))
    if min_quality in ordered:
        idx = ordered.index(min_quality)
        allowed = ordered[idx:]  # 含该档及更高档
        levels = [q for q in levels if q in allowed]
    return levels or [quality]


# ============ 内容校验（音质 / 时长 / 版本 / 歌手） ============
# 所有校验都基于下载文件的“真实内容”而非扩展名/URL：
# 伪 flac（低码率 MP3 换壳）、伴奏版、翻唱版在这里被统一拦截。


# 音质档位 → 要求的最低码率（bps）；None 表示必须是真无损。
QUALITY_MIN_BITRATE = {
    '128k': 128000,
    '192k': 192000,
    '320k': 320000,
    'flac': None,
    'flac24bit': None,
}
# 码率判定容差：VBR/V0 编码的实际平均码率常略低于标称 320k，放宽 5% 避免误杀。
_BITRATE_TOLERANCE = 0.95
# mutagen 中代表真无损的解析类型（小写类名）。
_LOSSLESS_TYPE_NAMES = {
    'flac', 'wave', 'aiff', 'monkeysaudio', 'wavpack', 'tak', 'trueaudio',
    'dsf', 'dsdiff', 'als',
}


def quality_min_bitrate(quality):
    """返回该音质档位要求的最低码率；None 表示必须是真无损。
    未知档位按 320k 处理，避免拼写错误把门槛放低。"""
    return QUALITY_MIN_BITRATE.get(str(quality or '').lower(), 320000)


def is_lossless_audio(mf):
    """按 mutagen 解析结果判断是否为真无损（FLAC/ALAC/APE/WAV/AIFF/WavPack…）。"""
    if mf is None or getattr(mf, 'info', None) is None:
        return False
    from mutagen.flac import FLAC
    if isinstance(mf, FLAC):
        return True
    codec = str(getattr(mf.info, 'codec', '') or '').lower()
    if 'alac' in codec or 'flac' in codec or 'pcm' in codec:
        return True
    return type(mf).__name__.lower() in _LOSSLESS_TYPE_NAMES


def verify_quality(path, quality='320k'):
    """校验音频真实音质（按内容而非扩展名）。

    规则：
      - 请求 flac / flac24bit → 必须是真无损（伪 flac、低码率 MP3 一律拒绝）
      - 请求 128k / 192k / 320k → 码率不低于对应档位（含 5% 容差）；
        更高音质（含无损）同样通过，绝不因为“比要求的更好”而拒收
    无法解析的文件一律视为不达标。
    """
    try:
        from mutagen import File as MFile
        mf = MFile(path)
        if mf is None or mf.info is None:
            return False
        if is_lossless_audio(mf):
            return True
        min_br = quality_min_bitrate(quality)
        if min_br is None:
            return False
        br = int(getattr(mf.info, 'bitrate', 0) or 0)
        return br >= int(min_br * _BITRATE_TOLERANCE)
    except Exception:
        return False


# 平台加密容器的魔数。酷我 `.mgg`/`.mflac` 用自定义容器加密，头两字节固定
# 为 0x29 0x01，后接 11 字节魔数 `Uap1P4q75f72`（实测样本）。
# QQ 的 `.qmc*`/`.tkm` 系列同属不可直接播放的加密容器。
#
# 这类文件**不是**音频，mutagen 解析不出时长与码率，因此四重校验必然拒绝。
# 早期没有单独识别，表现为「时长校验失败 / 音质不达标」这种误导性错误，
# 而且要先白下载几十 MB 才失败。这里按文件头判定，尽早给出准确原因。
_ENCRYPTED_MAGIC = {
    b')\x01Uap1P4q75f72': 'kuwo-mgg',
    b'\x9a\x9b\xa2\x11': 'qmc',   # QQ qmc 系列部分版本的头部
}
# URL 后缀同样能识别加密格式（音源直接给出 .mgg/.mflac 时无需下载即可判断）
ENCRYPTED_URL_EXT_RE = re.compile(
    r'\.(?:mgg|mgg1|mggl|mflac|mflac0|mflach|qmc0|qmc2|qmc3|qmcflac|qmcogg|tkm)(?:$|\?)',
    re.IGNORECASE,
)


def is_encrypted_audio_url(url):
    """按 URL 后缀判断是否为平台加密容器。"""
    if not url:
        return False
    try:
        return bool(ENCRYPTED_URL_EXT_RE.search(urlsplit(str(url)).path or ''))
    except Exception:
        return bool(ENCRYPTED_URL_EXT_RE.search(str(url)))


def is_encrypted_audio_file(path):
    """按文件头判断是否为平台加密容器（不是可直接播放的音频）。"""
    try:
        with open(path, 'rb') as f:
            head = f.read(32)
    except Exception:
        return False
    for magic in _ENCRYPTED_MAGIC:
        if head.startswith(magic):
            return True
    return False


def detect_audio_ext(path):
    """按文件内容魔数探测真实音频格式，返回规范扩展名。
    URL 推断的扩展名不可靠（代理链接常无扩展名，会把 FLAC 存成 .mp3），
    落盘前一律以内容为准。无法识别时回退 .mp3。"""
    try:
        with open(path, 'rb') as f:
            head = f.read(64)
    except Exception:
        return '.mp3'
    if head[:4] == b'fLaC':
        return '.flac'
    if head[:4] == b'OggS':
        return '.ogg'
    if head[:4] == b'RIFF' and head[8:12] == b'WAVE':
        return '.wav'
    if head[4:8] == b'ftyp':
        return '.m4a'
    if head[:3] == b'MAC':
        return '.ape'
    # ID3v2 标签或 MPEG 帧同步头 → MP3
    if head[:3] == b'ID3':
        return '.mp3'
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return '.mp3'
    return '.mp3'


def _path_with_ext(base_path, ext):
    """给不含扩展名的基础路径追加扩展名。
    不用 Path.with_suffix：歌名本身含点（如 "Mr.Chu"）时会被误当扩展名切掉。"""
    return base_path.parent / (base_path.name + ext)


def probe_duration(path):
    """解析音频文件时长（秒），支持 mp3/m4a/flac"""
    try:
        # 尝试 mutagen（若已安装）
        try:
            from mutagen import File as MFile
            mf = MFile(path)
            if mf is not None and mf.info and mf.info.length:
                return float(mf.info.length)
        except Exception:
            pass
        # 手动解析 MP3：只读文件头部（含 ID3 与首个音频帧头），避免对整文件占内存。
        # 时长按 CBR 估算：文件总大小 ×8 / 码率。
        file_size = os.path.getsize(path)
        with open(path, 'rb') as f:
            data = f.read(256 * 1024)
        if data[:3] == b'ID3':
            id3_size = ((data[6] & 0x7f) << 21) | ((data[7] & 0x7f) << 14) | ((data[8] & 0x7f) << 7) | (data[9] & 0x7f)
            pos = 10 + id3_size
        else:
            pos = 0
        while pos < len(data) - 4:
            if data[pos] == 0xFF and (data[pos + 1] & 0xE0) == 0xE0:
                break
            pos += 1
        if pos >= len(data) - 4:
            return None
        hdr = data[pos:pos + 4]
        ver = (hdr[1] >> 3) & 3
        bitrate_idx = (hdr[2] >> 4) & 0xF
        srate_idx = (hdr[2] >> 2) & 3
        rates_v1 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
        rates_v2 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]
        srates = [44100, 48000, 32000, 0]
        if bitrate_idx == 15 or srate_idx == 3:
            return None
        br = rates_v1[bitrate_idx] if ver == 3 else rates_v2[bitrate_idx]
        sr = srates[srate_idx]
        if br == 0 or sr == 0:
            return None
        duration = file_size * 8 / (br * 1000)
        return duration if duration > 0 else None
    except Exception:
        return None


def interval_to_seconds(interval):
    """把时长约定转换成秒数。支持三种输入：

      - `'02:56'` / `'03:45.5'` / `'00:03:45'`（数据库与 failed.txt 的形态）
      - 纯数字 `269` / `269.0` / `'269'`：**以秒为单位**
      - 数字字符串里带冒号的交给上面的分支

    为什么必须支持纯数字：GUI 搜索页拿到的 `interval` 是**秒数**（Rust 侧
    定义为 `Option<f64>`），单曲下载时原样写进 `--song-file` 传给引擎。
    旧实现只认冒号格式，遇到数字直接返回 None，于是 `verify_duration`
    走「无法校验 → 放行」的分支——**时长校验静默失效**，
    翻唱版、错歌因此能混过四重校验里的第一关。
    """
    if interval is None or interval == '':
        return None
    # 纯数字（含 float）优先按秒处理，避免 str(269) 被当成冒号格式解析失败
    if isinstance(interval, bool):
        return None
    if isinstance(interval, (int, float)):
        return float(interval) if interval > 0 else None
    text = str(interval).strip()
    if not text:
        return None
    if ':' not in text:
        # 纯数字字符串（容忍 "269.0" 这种从 JSON 数字转来的形态）
        try:
            val = float(text)
        except ValueError:
            return None
        return val if val > 0 else None
    try:
        parts = text.split(':')
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except Exception:
        pass
    return None


def verify_duration(path, expected_interval, tolerance=15):
    """校验下载文件时长与预期是否一致（秒），防止下错歌"""
    if not expected_interval:
        return True
    expected = interval_to_seconds(expected_interval)
    actual = probe_duration(path)
    if expected is None or actual is None:
        return True  # 无法校验时放行
    return abs(actual - expected) <= tolerance


# 伴奏/乐器/翻唱等“非原唱版本”关键词。某些接口会返回同曲的伴奏、卡拉OK或
# 他人翻唱版，标题/标签里带这些词。时长校验无法区分（伴奏常与原版等长），
# 需按标题标签硬拦截。
VERSION_REJECT_KEYWORDS = [
    'instrument', 'inst\\.', '伴奏', 'カラオケ', 'karaoke', 'off vocal', 'offvocal',
    'off\\s*vocal', '(?<![a-z])acoustic', '卡拉ok', '翻唱', 'cover\\.?$', '纯音乐',
    '(?i)remix', '(?i)sped[ _-]?up', '(?i)slowed', '(?i)live[ _-]version',
]
_VERSION_REJECT_RE = [re.compile(k, re.IGNORECASE) for k in VERSION_REJECT_KEYWORDS]


def is_rejected_version(path):
    """检查文件标签标题是否命中“非原唱版本”关键词（伴奏/翻唱/卡拉ok等）。
    命中返回 True（应拒绝）。无标签或无法解析返回 False（不误杀）。"""
    vers = []
    try:
        from mutagen import File as MFile
        mf = MFile(path)
        if mf is not None:
            tags = getattr(mf, 'tags', None) or {}
            for k, v in tags.items():
                if isinstance(v, (list, tuple)):
                    vers.extend(str(x) for x in v)
                elif isinstance(v, str):
                    vers.append(v)
            # 依类型取常见标题键
            if isinstance(tags, dict):
                for k in ('title', 'TIT2', '\xa9nam', '©nam'):
                    if k in tags:
                        v = tags[k]
                        if isinstance(v, (list, tuple)):
                            vers.extend(str(x) for x in v)
                        else:
                            vers.append(str(v))
    except Exception:
        return False
    for v in vers:
        for rx in _VERSION_REJECT_RE:
            if rx.search(v):
                return True
    return False


def read_artist_tag(path):
    """读取音频文件 artist 标签（尽力而为，返回去重后的字符串列表）。"""
    try:
        from mutagen import File as MFile
        mf = MFile(path)
        if mf is None:
            return []
        tags = getattr(mf, 'tags', None) or {}
        artists = []
        # 遍历所有键更鲁棒（部分容器对非法键的 in 判断会抛异常）
        for k, v in tags.items():
            if not isinstance(v, (list, tuple, str)):
                continue
            key = str(k).lower()
            if 'art' in key and 'artist' in key:
                if isinstance(v, (list, tuple)):
                    artists.extend(str(x) for x in v)
                else:
                    artists.append(v)
        # 兼容 ID3 TPE1（以字节字符串描述）
        if not artists:
            for k in ('artist', 'TPE1', '\xa9ART'):
                try:
                    if k not in tags:
                        continue
                    v = tags[k]
                except Exception:
                    continue
                if isinstance(v, (list, tuple)):
                    artists.extend(str(x) for x in v)
                else:
                    artists.append(v)
        return [a.strip() for a in artists if a and a.strip()]
    except Exception:
        return []


# 中日文异体字 → 统一写法。只收录实测会遇到的高频字，
#
# 用途仅限**歌手名比对**：不同平台/标签把同一位歌手的名字写成日文汉字或
# 简体字（实测 `平野綾` vs `平野绫`，时长 279.1s 与预期 04:38 完全吻合，
# 内容正确却因名字字形被判成翻唱版）。
# 绝不用于歌名比对——歌名必须严格区分「晴天」与「晴天 (Live)」。
_HAN_VARIANT_TABLE = {
    '綾': '绫', '澤': '泽', '黒': '黑', '浜': '滨', '辺': '边', '広': '广',
    '徳': '德', '恵': '惠', '絵': '绘', '拡': '扩', '楽': '乐', '桜': '樱',
    '壁': '壁', '斎': '斋', '竜': '龙', '渕': '渊', '髙': '高', '﨑': '崎',
}


def artist_matches_downloaded(path, expected_singer):
    """若文件带 artist 标签，校验其中是否有与预期歌手匹配的项。

    匹配口径：两侧都按分隔符拆成歌手集合，**至少有一位完全相同**即通过。
    不要求「预期里每位都出现」——合作曲的音频标签常只写主唱一人
    （实测 `林俊杰、G.E.M. 邓紫棋` 的 FLAC 只有 `林俊杰` 标签，
    时长 280.1s 与预期 280s 完全吻合，内容其实正确），
    按「全都要有」会把这类正确文件大面积误判成翻唱版。

    严格化点：不做括号内容剥离与标点忽略，避免「某某（feat. 谁）」
    被判成「某某」后与真正的翻唱混淆。
    预期歌手为空或标签为空时不做判断（返回 True），避免误杀无标签文件。
    """
    if not expected_singer:
        return True
    tags = read_artist_tag(path)
    if not tags:
        return True  # 无标签不做歌手校验，避免误杀
    exp_n = strict_song_key(expected_singer)
    if not exp_n:
        return True
    for a in tags:
        if strict_song_key(a) == exp_n:
            return True
    # 多歌手：按分隔符拆成集合后比对。
    #
    # 判定规则是「**至少有一位**歌手匹配」，而不是「预期里每一位都要出现」。
    # 原因（真实案例，误杀非常严重）：合作曲的音频文件常只写主唱一个标签，
    # 例如预期 `林俊杰、G.E.M. 邓紫棋`，文件标签只有 `林俊杰`——
    # 内容其实完全正确（时长、码率都对），却因为「少一位歌手」被判成翻唱版。
    # 实测这类误拒占了失败原因的很大比例。
    #
    # 安全性：仍然拒绝真正的翻唱（标签歌手与预期毫无交集），
    # 而且时长校验、版本词校验、音质校验都还在，不会因此放进错歌。
    split_re = r'[、,，;&/]'
    # 歌手名用**专用**归一化，比歌名的 strict_song_key 再宽两点。
    # 这两点都是实测到的真实误杀（时长、码率都对，只是名字写法不同）：
    #   1. 中日文异体字：`平野綾`（日文）vs `平野绫`（简体），同一人
    #   2. 尾随标点：`吐息.` vs `吐息`
    # 注意**不能**把这套规则加到 strict_song_key 上——那里必须严格区分
    # 「晴天」与「晴天 (Live)」，放宽会下错歌。歌手校验是另一回事：
    # 它只用来排除翻唱，容忍异体字不会让人把翻唱当成原唱。
    def _norm_artist(x):
        key = strict_song_key(x)
        # 逐字映射异体字（_HAN_VARIANT_TABLE 是「字 → 统一字」表）
        key = ''.join(_HAN_VARIANT_TABLE.get(ch, ch) for ch in key)
        return key.rstrip('.．·・`\'" ')

    exp_parts = [_norm_artist(x) for x in re.split(split_re, expected_singer) if x.strip()]
    tag_norms = []
    for a in tags:
        tag_norms.extend(_norm_artist(x) for x in re.split(split_re, str(a)) if x.strip())
    exp_parts = [e for e in exp_parts if e]
    tag_norms = [t for t in tag_norms if t]
    if not exp_parts or not tag_norms:
        return False
    return any(e == t for e in exp_parts for t in tag_norms)


# ============ 设置持久化与命令行界面 ============


CONFIG_PATH = Path(DOWNLOADER_DIR) / 'lx-downloader-config.json'


def _looks_mojibake(text):
    """判断字符串是否像被错误编码过的乱码路径。

    典型来源：中文路径经 GBK→UTF-8 双向误解码后残留「钀介洩闊充箰」这类生僻字串。
    这类目录名不是用户有意创建的，出现即说明配置已被污染。
    """
    s = str(text or '')
    if not s:
        return False
    # 中文 Windows 上被误解码的 UTF-8 字节常落在「钀 洩 闊 充 箰 涓 嬭 浇」这类生僻字区间；
    # 用高密度生僻字 + 常见乱码字做判定，避免误伤正常中文目录。
    mojibake_chars = '钀洩闊箰涓嬭浇鏂囦欢澶归煶涔愪笅杞戒腑鏂囦贡鐮佺殑鍒楄〃'
    hits = sum(1 for ch in s if ch in mojibake_chars)
    return hits >= 2


def _dir_is_usable(path):
    """判断下载目录是否可用。

    判定顺序很重要：
      1. 空值 → 不可用
      2. 乱码路径 → 不可用。必须先于任何文件系统操作：乱码目录往往能被成功创建，
         一旦先 mkdir，就会把“脏配置”误判成“可用目录”，并真的建出一个乱码目录
      3. 已存在且可写 → 可用
      4. 不存在但能创建（父目录存在或可逐级创建）→ 可用（首次下载允许自动创建）
    """
    text = str(path or '').strip()
    if not text:
        return False
    if _looks_mojibake(text):
        return False
    return check_dir_writable(text)[0]


def load_config():
    """读取命令行菜单保存的设置；损坏或不存在时使用默认值。
    读取时修正失效的模拟包数据库路径、乱码路径和临时音源目录。"""
    cpu_count = os.cpu_count() or 4
    defaults = {
        # 自动探测时保留空值，避免把第一候选当成用户手动指定的路径。
        'db': '',
        'dir': DOWNLOAD_DIR,
        'quality': '320k',
        'fallback_quality': False,
        # 降级时允许的最低音质。GUI 里是可选项，必须持久化，
        # 否则用户每次改完、下次启动又回到默认 128k（1.1.1 之后从 320k 下调，
        # 面向「能听就行」场景：320k 起降级在缺源时常常直接失败收场）。
        'min_quality': '128k',
        # 默认并发 6。
        #
        # 实测（12 首 320k，取链接已改为「并行竞速」后）：
        #   4 并发 66.5s / 1.56 MB/s      6 并发 67.3s / 1.74 MB/s
        #   8 并发 79.1s / 1.28 MB/s      12 并发 140.7s（被限流）
        # 4-6 吞吐最好，8 以上明显变慢。
        #
        # 关键：getMusicUrls 现在会**并行问 3 个音源**（竞速取最快），
        # 所以对平台的瞬时压力是 workers × 3。并发开太高会触发限流，
        # 反而让每首都变慢——这是 8 以上掉速的主因。
        #
        # 这只是**起始窗口**，run_download 会按实测失败率动态升降。
        'workers': max(4, min(6, (cpu_count or 4))),
        'node': '',
        'api': '',
        'api_dir': USER_SOURCES_DIR,
    }
    try:
        with CONFIG_PATH.open('r', encoding='utf-8') as f:
            saved = json.load(f)
        defaults.update({k: v for k, v in saved.items() if k in defaults})
    except (OSError, ValueError, TypeError):
        pass
    # 旧模拟包曾将 APPDATA 指向自身，自动保存了不存在的数据库路径。
    # 只忽略这个特定的失效默认值，保留手动指定的数据库和导出歌单。
    db = str(defaults.get('db') or '')
    if (db.replace('\\', '/').lower().endswith('/update-preview/lx-music-desktop/lxdatas/lx.data.db')
            and not os.path.exists(db)):
        defaults['db'] = ''
    # 确保用户音源目录存在（空目录时由前置校验给出“请先导入音源”的清晰提示）。
    try:
        os.makedirs(USER_SOURCES_DIR, exist_ok=True)
    except OSError:
        pass
    # 单文件 EXE 的 _MEIPASS 是每次启动都会变化的临时目录，不能持久化使用；
    # 同理，若保存的 api_dir 已不存在（如临时目录残留），自动回退到用户音源目录。
    saved_api_dir = str(defaults.get('api_dir') or '')
    if not saved_api_dir or '_MEI' in saved_api_dir or not os.path.isdir(saved_api_dir):
        defaults['api_dir'] = USER_SOURCES_DIR
    defaults['fallback_quality'] = bool(defaults.get('fallback_quality', False))
    # 下载目录自愈：早期版本曾把 GBK 乱码路径或临时目录写进配置，会导致
    # 首次下载时凭空建出一个乱码目录。这里统一回落到默认下载目录并回写配置。
    if not _dir_is_usable(defaults.get('dir')):
        defaults['dir'] = DOWNLOAD_DIR
        try:
            save_config(defaults)
        except OSError:
            pass
    return defaults


def save_config(config):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_PATH.open('w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def reset_config():
    """删除持久化设置并返回默认配置。"""
    try:
        CONFIG_PATH.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f'重置设置失败：{exc}')
        return load_config()
    print('设置已重置为默认值。')
    return load_config()


def settings_menu(config):
    """命令行设置页：路径、音质、并发和音源服务均可持久化。"""
    print('\n========== 设置 ==========', flush=True)
    print('直接回车保留当前值；输入 q 返回主菜单。')
    fields = [
        ('db', '落雪音乐数据库路径'), ('dir', '下载目录'),
        ('quality', '默认音质（1-5）'),
        ('fallback_quality', '下载失败自动降低音质（1=是，2=否）'),
        ('workers', '同时下载歌曲数（1-32）'), ('node', 'Node.js 路径（通常无需设置）'),
        ('api', '单个音源文件（留空使用音源目录）'), ('api_dir', '音源目录'),
    ]
    for key, label in fields:
        current = config[key]
        if key == 'quality':
            current_number = next((n for n, item in QUALITY_OPTIONS.items() if item[0] == current), '3')
            print('1=128k 标准  2=192k 较高  3=320k 高品质  4=flac 无损  5=flac24bit Hi-Res')
            answer = input(f'{label}\n[当前 {current_number}：{QUALITY_LABELS.get(current, current)}] > ').strip()
        elif key == 'fallback_quality':
            current_value = '1' if current else '2'
            answer = input(f'{label}\n[当前 {current_value}] > ').strip()
        else:
            answer = input(f'{label}\n[{current}] > ').strip()
        if answer.lower() == 'q':
            return config
        if not answer:
            continue
        if key == 'quality':
            if answer not in QUALITY_OPTIONS:
                print('音质无效，请输入 1-5，保留原设置。'); continue
            answer = QUALITY_OPTIONS[answer][0]
        if key == 'fallback_quality':
            if answer not in ('1', '2'):
                print('请输入 1 或 2，保留原设置。'); continue
            answer = answer == '1'
        if key == 'workers':
            try:
                answer = max(1, min(32, int(answer)))
            except ValueError:
                print('并发数无效，保留原设置。'); continue
        config[key] = answer
    if getattr(sys, 'frozen', False) and '_MEI' in str(config.get('api_dir', '')):
        config['api_dir'] = USER_SOURCES_DIR
    save_config(config)
    print(f'设置已保存：{CONFIG_PATH}')
    return config


def check_sources(api_file, api_dir):
    """音源前置校验：返回缺失说明（None 表示可用）。

    音源必须存在（单文件模式）或目录非空（目录模式），否则下载必然全部失败，
    提前给出“请先导入音源”的清晰指引，而不是让每首歌都报一遍错。
    """
    if api_file:
        return None if Path(api_file).is_file() else f'[错误] 音源文件不存在: {api_file}'
    d = Path(api_dir)
    if not d.is_dir():
        return f'[错误] 音源目录不存在: {api_dir}'
    try:
        state = _disabled_file(api_file, api_dir)
        disabled = _read_disabled_sources(state, api_dir) if state else {}
        files = [file for file in d.iterdir() if _is_source_name(file.name) and file.is_file()]
        if not files:
            return f'[错误] 音源目录为空: {api_dir}'
        if all(file.name in disabled for file in files):
            for file in files:
                with file.open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != disabled[file.name]:
                        return None
            return '[错误] 音源均已停用，请在「音源」页恢复后再试。'
    except (OSError, RuntimeError) as exc:
        return f'[错误] 无法检查音源：{exc}'
    return None


def main_menu():
    """无参数启动时显示的主菜单。"""
    config = load_config()
    print('\n╔══════════════════════════════╗')
    print('║        落雪音乐下载器        ║')
    print('╚══════════════════════════════╝')
    print('1. 下载歌曲')
    print('2. 设置')
    print('3. 重置设置')
    print('0. 退出')
    while True:
        choice = input('\n请选择 [1/2/3/0]: ').strip()
        if choice == '1':
            return config
        if choice == '2':
            config = settings_menu(config)
            print('\n1. 下载歌曲\n2. 设置\n3. 重置设置\n0. 退出')
        elif choice == '3':
            confirm = input('确定重置所有设置吗？输入 yes 确认：').strip().lower()
            if confirm == 'yes':
                config = reset_config()
            else:
                print('已取消重置。')
            print('\n1. 下载歌曲\n2. 设置\n3. 重置设置\n0. 退出')
        elif choice == '0':
            return None
        else:
            print('输入无效，请选择 1、2、3 或 0。')


def request_stop(signum=None, frame=None):
    """Ctrl+C handler: stop scheduling new work and let current tasks finish safely."""
    if not DOWNLOAD_STOP_EVENT.is_set():
        DOWNLOAD_STOP_EVENT.set()
        print('\n\n[停止] 收到 Ctrl+C，正在停止新任务；当前歌曲完成后退出……', flush=True)
    else:
        print('\n[停止] 已请求停止，请稍候……', flush=True)


# ============ 主流程编排 ============
# run()：解析参数 → 探测数据库/导入歌单 → 选歌单 → 启动线程本地音源服务池
#        → 并发执行 process_song（管线见文件头注释）→ 失败歌曲二次重试 → 汇总报告


def run():
    import signal
    signal.signal(signal.SIGINT, request_stop)
    config = load_config()
    if len(sys.argv) == 1:
        config = main_menu()
        if config is None:
            return
    parser = argparse.ArgumentParser(description='落雪音乐歌单一键下载器')
    parser.add_argument('--db', default=config['db'], help='落雪音乐数据库路径（或 .lxmc/.json 歌单导出文件）')
    parser.add_argument('--list', action='store_true', help='列出所有歌单')
    parser.add_argument('--playlist', '-p', help='要下载的歌单 ID（如 default、love）')
    parser.add_argument('--quality', '-q', default=config['quality'], choices=['128k', '192k', '320k', 'flac', 'flac24bit'],
                        help='音质代码（默认使用设置值；设置菜单使用 1-5）')
    parser.add_argument('--fallback-quality', action='store_true', default=config['fallback_quality'],
                        help='下载失败时自动逐级降低音质')
    parser.add_argument('--min-quality', default=config.get('min_quality', '128k'),
                        choices=['128k', '192k', '320k', 'flac', 'flac24bit'],
                        help='降级时允许的最低音质（默认使用设置值）')
    # 设置持久化：GUI 用这两个命令读写同一个配置文件，
    # 这样 GUI 与命令行界面共享一份设置，不会出现「两套默认值」。
    parser.add_argument('--upgrade-existing', action='store_true',
                        help='已有文件音质不达标时重新下载（默认「存在即跳过」）')
    parser.add_argument('--dump-config', action='store_true',
                        help='以 JSON 输出当前持久化设置（GUI 启动时读取）')
    parser.add_argument('--save-config', default=None, metavar='JSON',
                        help='把 JSON 里的字段合并进配置文件（GUI 保存设置用）')
    # --dir 默认留空（而不是直接取设置值），是为了区分「用户显式指定」与「用默认」：
    # --retry-failed 没带目录时，下载目录必须等于失败清单所在目录，
    # 否则读的是一份清单、写的又是另一份，成功的歌永远移不出去。
    parser.add_argument('--dir', '-d', default=None, help='下载目录（默认使用设置值）')
    parser.add_argument('--workers', '-w', type=int, default=config['workers'], help='同时下载歌曲数（默认使用设置值）')
    parser.add_argument('--node', default=config['node'] or None, help='Node.js 可执行文件路径（EXE 已内置）')
    parser.add_argument('--api', default=config['api'] or None, help='音源脚本路径（JS 文件或 user_api.json）')
    parser.add_argument('--api-dir', default=config['api_dir'], help=f'音源目录（默认 {USER_SOURCES_DIR}，可在 GUI「音源」页导入）')
    parser.add_argument('--exclude', default='', help='排除歌曲，使用逗号分隔的歌名或“歌手 - 歌名”')
    parser.add_argument('--max', type=int, default=0, help='最多下载数量（0=全部，用于测试）')
    parser.add_argument('--export-songs', action='store_true',
                        help='导出歌单歌曲清单为“歌手 - 歌名”（与 --playlist/-p 搭配；去重、按歌单原顺序）')
    parser.add_argument('--stop-file', default=None,
                        help='优雅停止信号文件（GUI 使用：该文件出现即收尾退出，不直接强杀进程）')
    parser.add_argument('--interactive', action='store_true',
                        help='结束前等待按键（仅用于双击运行的控制台 EXE；GUI 调用不要传，否则会污染 stdout）')
    parser.add_argument('--search', default=None,
                        help='单曲搜索：按关键词搜索歌曲，以 JSON 输出候选列表（不下载）')
    parser.add_argument('--search-limit', type=int, default=30, help='单曲搜索返回条数上限（默认 30）')
    parser.add_argument('--list-songs', action='store_true',
                        help='以 JSON 输出指定歌单的歌曲列表（与 --playlist 搭配）')
    parser.add_argument('--song-file', default=None,
                        help='从 JSON 文件读取待下载歌曲列表（GUI 单曲下载用；绕过数据库/歌单）')
    # 用 nargs='?'：`--retry-failed <目录>` 与 `--retry-failed`（不带值，用 --dir/默认目录）
    # 都支持。GUI 传的是显式目录；手动跑时省略即可复用 --dir。
    # 不带值时 const='' 而不是 None —— None 是「未启用该模式」的哨兵，两者必须能区分。
    parser.add_argument('--retry-failed', nargs='?', const='', default=None, metavar='目录',
                        help='只重试上次失败的歌：读取该目录下 failed.txt 并只下载其中歌曲（省略目录则用 --dir）')
    parser.add_argument('--count-failed', nargs='?', const='', default=None, metavar='目录',
                        help='以 JSON 输出该目录 failed.txt 里的失败歌曲数量（GUI 用于显示重试按钮）')
    parser.add_argument('--probe-sources', action='store_true',
                        help='音源体检：检查各音源的链接可用性和响应速度（JSON 输出）')
    parser.add_argument('--probe-quality', default='320k',
                        help='体检时请求的音质（默认 320k，避免无损源缺失造成误判）')
    parser.add_argument('--probe-timeout-ms', type=int, default=8000,
                        help='单个音源单次探测的超时毫秒数（默认 8000）')
    parser.add_argument('--check-update', action='store_true',
                        help='检查 GitHub 上是否有新版本（JSON 输出）')
    parser.add_argument('--update-repo', default=None,
                        help='检查更新用的仓库（默认 MyGodKnow/lx-music-downloader）')
    args = parser.parse_args()

    # 解析下载目录：命令行显式给了就用它，否则用设置里的默认值。
    # 注意顺序——必须先确定 args.dir，失败清单模式要用它当兜底目录。
    if not str(args.dir or '').strip():
        args.dir = config['dir']

    # GUI 优雅停止：先挂上信号文件监听，再做后续耗时操作。
    if args.probe_sources:
        # 下载的停止提示会写 stdout，体检只置位，由体检入口统一输出结果。
        signal.signal(signal.SIGINT, lambda *_: DOWNLOAD_STOP_EVENT.set())
    if args.stop_file:
        watch_stop_file(args.stop_file, on_stop=DOWNLOAD_STOP_EVENT.set if args.probe_sources else None)

    # ---- 设置读写：不需要数据库/歌单，尽早处理 ----
    # 放在最前面：GUI 启动时要立刻拿到设置，不该被任何探测拖慢。
    if getattr(args, 'dump_config', False):
        print(json.dumps(load_config(), ensure_ascii=False), flush=True)
        return 0
    if getattr(args, 'save_config', None) is not None:
        try:
            patch = json.loads(args.save_config)
            if not isinstance(patch, dict):
                raise ValueError('保存内容必须是 JSON 对象')
        except Exception as exc:
            print(f'[错误] 设置格式无效: {exc}', file=sys.stderr, flush=True)
            return 1
        merged = load_config()
        # 只接受已知字段，避免 GUI 传错键把配置文件污染成无法自愈的形态
        merged.update({k: v for k, v in patch.items() if k in merged})
        try:
            save_config(merged)
        except OSError as exc:
            print(f'[错误] 保存设置失败: {exc}', file=sys.stderr, flush=True)
            return 1
        print(json.dumps(merged, ensure_ascii=False), flush=True)
        return 0

    # ---- 失败清单模式：不碰数据库/歌单，先于一切探测处理 ----
    # （放在 --search 之前：两者都走「无歌单」路径，且重试最需要尽快拉起下载）
    if args.retry_failed is not None:
        return run_retry_failed(args)
    if args.count_failed is not None:
        return run_count_failed(args)
    # 音源体检：不需要数据库/歌单，尽早处理
    if getattr(args, 'probe_sources', False):
        return run_probe_sources(args)
    # 检查更新：同样不需要数据库
    if getattr(args, 'check_update', False):
        return run_check_update(args)

    # ---- 单曲搜索模式：不需要数据库，先于一切数据库探测处理 ----
    if args.search is not None:
        return run_search(args)

    # ---- 单曲下载模式：歌曲来自 --song-file，不需要数据库与歌单 ----
    if args.song_file:
        try:
            songs = load_song_file(args.song_file)
        except Exception as exc:
            print(f'[错误] 读取歌曲文件失败: {exc}')
            return 1
        if not songs:
            print('[错误] 歌曲文件里没有可下载的歌曲')
            return 1
        print(f'\n单曲下载：共 {len(songs)} 首歌曲')
        return run_download(args, songs, db_path=None, title=None)

    # 自动探测数据库（支持官方版/便携版/fork/扩展名差异）；也支持导入 .lxmc 导出歌单
    db_path, report = detect_database_with_report(args.db)
    if not db_path:
        print('[错误] 未找到可用的落雪音乐数据库。')
        print('请确认落雪音乐桌面版已安装并运行过，或用 --db 指定路径/歌单导出文件。')
        # 关键：把「每个候选为什么用不了」印出来。
        # 过去这里只列路径，用户看到的是「文件明明在那儿却说找不到」，无法自救。
        print('已探测到的候选数据库：')
        print(format_db_report(report))
        print('提示：若是安全软件拦截，请把本引擎加入信任区；')
        print('      也可在界面「下载歌曲」页点「选择数据库文件」手动指定。')
        sys.exit(1)
    # ---- 列歌模式：以 JSON 输出指定歌单的歌曲（GUI 歌单页展开用） ----
    if args.list_songs and not args.list:
        if not args.playlist:
            print('[错误] --list-songs 需要搭配 --playlist', flush=True)
            sys.exit(1)
        songs = get_songs(db_path, args.playlist) if not is_lxmc_file(db_path) \
            else load_lxmc_songs(db_path, args.playlist)
        out = []
        for s in songs:
            # 关键：必须把 meta 一起输出。
            # 数据库里的 id 是带平台前缀的（如 wy_30070747），
            # 而音源需要的是 meta 里的纯数字 songId（30070747）。
            # 之前只输出 5 个字段，导致 GUI 单曲下载把带前缀的 id 传给音源，
            # 音源认不出来 → 「首页选歌单后无法下单曲」。
            meta_raw = s.get('meta') or '{}'
            try:
                meta = json.loads(meta_raw) if isinstance(meta_raw, str) else dict(meta_raw)
            except Exception:
                meta = {}
            out.append({
                'name': s.get('name', ''),
                'singer': s.get('singer', ''),
                'source': s.get('source', ''),
                'interval': s.get('interval', ''),
                'id': str(s.get('id', '')),
                # 完整 meta 原样带回，前端写入 --song-file 后引擎即可还原
                'meta': meta,
            })
        print(json.dumps(out, ensure_ascii=False), flush=True)
        return

    if is_lxmc_file(db_path):
        print(f'[导入] 使用落雪导出的歌单文件: {db_path}')
        try:
            playlists = load_lxmc_playlists(db_path)
        except Exception as e:
            print(f'[错误] 歌单文件解析失败: {e}')
            sys.exit(1)
    else:
        playlists = list_playlists(db_path)
    if args.list:
        print('落雪音乐中的歌单：')
        for p in playlists:
            print(f'  [{p["id"]}] {p["name"]} ({p["cnt"]} 首)')
        return

    # 选择歌单
    if not args.playlist:
        print('选择要下载的歌单：')
        for i, p in enumerate(playlists):
            print(f'  {i + 1}. {p["name"]} ({p["cnt"]} 首) [{p["id"]}]')
        try:
            sel = input('请输入序号: ').strip()
            playlist_id = playlists[int(sel) - 1]['id']
        except (ValueError, IndexError):
            print('输入无效')
            sys.exit(1)
    else:
        playlist_id = args.playlist

    # 查找歌单
    pl = next((p for p in playlists if p['id'] == playlist_id), None)
    if not pl:
        print(f'[错误] 未找到歌单: {playlist_id}')
        print('可用歌单:')
        for p in playlists:
            print(f'  [{p["id"]}] {p["name"]} ({p["cnt"]} 首)')
        sys.exit(1)

    # 获取歌曲（数据库或导入文件）
    if is_lxmc_file(db_path):
        songs = load_lxmc_songs(db_path, playlist_id)
    else:
        songs = get_songs(db_path, playlist_id)

    # ---- 导出模式：直接输出“歌手 - 歌名”清单（去重、歌单原顺序），不进入下载流程 ----
    if args.export_songs:
        lines = []
        seen = set()
        for s in songs:
            name = str(s.get('name', '') or '').strip()
            if not name:
                continue
            singer = str(s.get('singer', '') or '').strip()
            # 严格去重：只合并「完全同名同歌手」的多平台记录，
            # 不把「晴天」与「晴天 (伴奏)」合并成一行
            key = (strict_song_key(singer), strict_song_key(name))
            if key in seen:
                continue
            seen.add(key)
            lines.append(f'{singer} - {name}' if singer else name)
        for line in lines:
            print(line, flush=True)
        return

    if DOWNLOAD_STOP_EVENT.is_set():
        print('[停止] 启动阶段收到停止请求，已退出。', flush=True)
        return

    excluded = {x.strip().casefold() for x in args.exclude.split(',') if x.strip()}
    if excluded:
        songs = [s for s in songs if s['name'].casefold() not in excluded and f"{s['singer']} - {s['name']}".casefold() not in excluded]
    if args.max > 0:
        songs = songs[:args.max]
    return run_download(args, songs, db_path=db_path, title=pl['name'])


def order_songs_easy_first(songs, download_dir, db_path=None):
    """把「难点歌」排到队尾，先快速下完好下的（作者 2026-11-29 确认的策略）。

    难点判据（都不联网，只查本地）：
      1. 上次失败清单（failed.txt）里出现过的 → 已知难下，排后面；
      2. 歌名里带「伴奏/消音/纯音乐/翻唱/Live/remix」等版本词的 → 音源覆盖差，排后面；
      3. 其余保持原顺序（稳定排序，不打乱用户预期的播放顺序）。

    为什么要这么做：实测 233 首里约 20% 是音源侧根本没有的冷门版本，
    它们会各吃掉 60–100 秒预算。排到队尾后，用户先看到大批歌快速完成，
    剩下的硬骨头在后台慢慢啃，整体观感与「完成时间」都更好。
    """
    try:
        known_failed = set()
        try:
            for item in load_failed_songs(download_dir) or []:
                key = _failed_key(failed_to_song(item)) if item else ''
                if key:
                    known_failed.add(key)
        except Exception:
            pass

        def difficulty(song):
            score = 0
            try:
                if _failed_key(song) in known_failed:
                    score += 100
                if candidate_has_version_noise(song.get('name')):
                    score += 50
            except Exception:
                pass
            return score

        # sorted 是稳定排序：同分项保持原相对顺序。
        return sorted(songs, key=difficulty)
    except Exception:
        return songs


def run_download(args, songs, db_path=None, title=None):
    """下载一批歌曲（歌单下载与单曲下载共用）。

    songs: 与 get_songs() 同构的歌曲列表
    db_path: 落雪数据库路径（用于查同名替代源）；单曲下载传 None
    title: 歌单名（仅用于日志展示）；单曲下载传 None
    """
    # 复位「目录不可写」标志：它是模块级全局，若上一批曾置位而没清，
    # 本批会在派发阶段直接空跑中止（一行歌都不下）。
    global _dir_unwritable_reason
    _dir_unwritable_reason = ''
    # 先下好下的、难点歌排到队尾（作者确认的策略）。
    # 必须在打印总数之前重排，日志顺序 = 实际派发顺序。
    _original_count = len(songs)
    songs = order_songs_easy_first(songs, args.dir)
    print(f'\n歌单「{title}」共 {_original_count} 首歌曲' if title else f'\n共 {_original_count} 首歌曲')
    fallback_text = f"开启（最低降到 {args.min_quality}）" if args.fallback_quality else '关闭'
    print(f'音质: {args.quality} ({QUALITY_LABELS.get(args.quality, "")})  下载目录: {args.dir}')
    print(f'失败后自动降低音质（最低 {args.min_quality}）: {fallback_text}')
    print(f'同时下载歌曲数: {args.workers}\n')

    # 下载目录预检：不可写就立刻说清楚并退出。
    #
    # 为什么放在启动音源服务之前：安全软件拦截写入时，过去的表现是 30 首歌
    # × 3 个通道各报一行 [Errno 13] Permission denied，日志被刷满、
    # 用户既看不懂也找不到该改什么。这里真写一个探针文件，一次说清原因。
    download_root = Path(args.dir)
    dir_ok, dir_reason = check_dir_writable(download_root)
    if not dir_ok:
        # 只警告，不中止：预检是「尽力探测」，不能一票否决。
        # 曾经因为探针文件名被安全软件反勒索规则拦截，把明明可写的目录
        # （用户有 150+ 首成功下载）误判成不可写，导致整批下载被拦死。
        # 真写不进去时，下载过程会自己报错并给出同样的说明。
        print(f'[警告] 预检未通过：{download_root} 可能不可写（{dir_reason}）', flush=True)
        print(f'[警告] 将照常尝试下载；若确实写不进去，会在此说明：', flush=True)
        print(f'[警告] {describe_dir_unwritable(download_root)}', flush=True)

    # 建目录可能被安全软件拦（WinError 5），换一个可写目录继续，别整批失败。
    # 放在启动音源之前：这一步只建目录 + 写探针，不依赖音源；
    # 放后面会让「文件落在哪」的提示被几秒的服务启动拖慢。
    download_dir, fallback_reason = pick_writable_download_dir(args.dir)
    # 无条件发一行结构化落点（GUI 据此显示「文件实际保存到哪」）。
    # 未回退时也要发：GUI 需要这一行来区分「这次正常」与「这次被换了目录」，
    # 否则上一批的告警横幅会一直挂在那里。
    print(build_location_marker(args.dir, download_dir, fallback_reason), flush=True)
    if fallback_reason is not None:
        print(f'[警告] 原下载目录不可用（{fallback_reason}）', flush=True)
        print(f'[警告] 已自动改用可写目录: {download_dir}', flush=True)
        print(f'[警告] 本次下载的歌曲会保存到上面的目录；如需原目录，请把本程序与引擎'
              f'加入安全软件信任区后重试。', flush=True)
        # 必须同步回 args.dir：失败清单(failed.txt)与 GUI 的「重试失败的歌 /
        # 失败计数」都按这个目录找文件。只改局部变量会让清单写在回退目录、
        # 而 GUI 去原目录读 → 永远显示 0 首失败，用户点不出重试入口。
        args.dir = str(download_dir)

    # 启动 Node 音源服务
    node_exe = args.node or find_node()
    if not node_exe:
        print('[错误] 未找到 Node.js，请安装或用 --node 指定路径')
        sys.exit(1)
    # 音源前置检查：没有可用音源时直接给出清晰指引，而不是让每个歌曲都报错
    missing = check_sources(args.api, args.api_dir)
    if missing:
        print(missing)
        if '停用' not in missing:
            print('提示：请在 GUI「音源」页导入音源脚本（.js / .json，或落雪导出的 user_api.json），')
            print('      或用 --api / --api-dir 指定音源。导入后音源保存在 %APPDATA%\\lx-downloader-sources。')
        sys.exit(1)
    if DOWNLOAD_STOP_EVENT.is_set():
        print('[停止] 启动阶段收到停止请求，已退出。', flush=True)
        return
    # 每个工作线程使用独立 JSON-RPC 管道，避免单个全局锁把 URL 请求串行化。
    server_local = threading.local()
    servers = []
    servers_lock = threading.Lock()
    # 预热好的服务队列：主线程并行启动若干个，worker 直接取用。
    ready_pool = queue.Queue()

    def make_server():
        server = UrlServer(node_exe, args.api, args.api_dir).start()
        with servers_lock:
            servers.append(server)
        return server

    def get_worker_server():
        server = getattr(server_local, 'server', None)
        if server is None:
            # 优先取预热好的实例；池子空了才现起一个
            try:
                server = ready_pool.get_nowait()
            except queue.Empty:
                server = make_server()
            server_local.server = server
        return server

    # 预热：Node 进程要加载并解析全部音源脚本，单个约 3.5s。
    # 原实现是「谁先用谁去起」，且完全串行发生在每首歌的第一步里——
    # 8 个 worker 等于把 ~28s 的启动时间摊进了前几首歌的耗时中，
    # 用户看到的是「点了下载要等半分钟才出第一条结果」。
    # 这里在主线程里并行预热，总耗时约等于单个进程的启动时间。
    worker_cap = max(1, min(32, args.workers))
    link_songs = songs_for_link_fetch(songs, args)
    warm_target = min(worker_cap, 8, len(link_songs))
    if warm_target > 0:
        print(f'正在启动 {warm_target} 个并行音源服务...')
        t_warm = time.time()
        with ThreadPoolExecutor(max_workers=warm_target) as warm_pool:
            futures = [warm_pool.submit(make_server) for _ in range(warm_target)]
            for fut in as_completed(futures):
                try:
                    ready_pool.put(fut.result())
                except Exception as exc:
                    print(f'[警告] 音源服务预热失败（稍后会按需重试）: {redact_sensitive(str(exc))}', file=sys.stderr, flush=True)
                if DOWNLOAD_STOP_EVENT.is_set():
                    break
        print(f'音源服务并行池已就绪（{ready_pool.qsize()} 个，预热 {time.time() - t_warm:.1f}s），开始下载。\n')
    else:
        print('音源服务将按需启动，开始下载。\n')

    # 下载目录已在上面（预检之后、启动音源之前）确定并同步回 args.dir。

    # 统计
    stats = {'success': 0, 'fail': 0, 'skip': 0}
    fail_list = []
    failed_songs = []
    # 本次已「解决」的歌（成功落盘或已存在被跳过）。结束时要按这些键把旧清单里的
    # 同名条目摘掉，否则重试成功后清单还在，用户会反复重下已经下好的歌。
    resolved_keys = set()
    resolved_lock = threading.Lock()
    print_lock = threading.Lock()

    def mark_resolved(song):
        with resolved_lock:
            resolved_keys.add(_failed_key(song))

    def process_song(idx, song, retry=False):
        DOWNLOAD_GATE.wait()
        if DOWNLOAD_STOP_EVENT.is_set():
            return 'stopped'
        _t0 = time.time()
        _url_cost = 0.0
        _dl_cost = 0.0
        # 跨音质档位复用的临时文件（见 download_with_candidates 的 reuse 参数）。
        # 无论成功、失败还是被停止，都要在退出前清掉，否则下载目录会残留 .reuse。
        verified_files = {}
        # 并发去重：同一首歌（歌手+歌名）在歌单里常有多条记录
        # （同一首曲子在 kw/wy/tx 各存一份，实测本机 804 条记录里有
        # 53 组「同名同歌手、id 不同」）。这些记录会被调度器**同时**
        # 派发给不同 worker，而每个 worker 查「磁盘上是否已存在」时
        # 目录里都还没有——于是同一首歌被并行下载多遍，重复消耗
        # 音源配额与带宽，最后互相覆盖同一个文件名。
        #
        # 占位与释放都放在这一层：无论成功、失败、被中断都必须释放，
        # 否则该歌曲会被永久卡在「进行中」而再也下不了。
        song_key = _failed_key(song)
        claimed = False
        with _inflight_lock:
            if song_key not in _inflight_songs:
                _inflight_songs.add(song_key)
                claimed = True
        if not claimed:
            with print_lock:
                print(f'[跳过] {song["name"]} - {song["singer"]} (同曲任务进行中)')
            return 'skip'
        trace = TaskTrace(
            f'{idx}-{"retry" if retry else "primary"}',
            song, getattr(args, 'quality', ''),
            'retry' if retry else 'primary')
        _ACTIVE_TRACE.trace = trace
        outcome = 'fail'
        final_quality = ''
        try:
            result = _process_song_inner(idx, song, retry, verified_files)
            if isinstance(result, str):
                outcome = result
            elif isinstance(result, tuple) and result:
                outcome = str(result[0])
                if outcome in ('fail', 'dir_error') and len(result) >= 4:
                    trace.set_failure(result[3])
            final_quality = trace.final_quality
            if retry:
                trace.add_stage('retry', time.perf_counter() - trace.started_at)
            return result
        except Exception as exc:
            outcome = 'stopped' if DOWNLOAD_STOP_EVENT.is_set() else 'fail'
            if not trace.failure_category:
                trace.set_failure(str(exc) or outcome)
            if retry:
                trace.add_stage('retry', time.perf_counter() - trace.started_at)
            raise
        finally:
            _ACTIVE_TRACE.trace = None
            try:
                record_task_trace(trace, outcome, final_quality)
            except Exception:
                pass
            with _inflight_lock:
                _inflight_songs.discard(song_key)
            for leftover in list(verified_files.values()):
                safe_unlink(leftover)

    def _process_song_inner(idx, song, retry, verified_files):
        _t0 = time.time()
        _url_cost = 0.0
        _dl_cost = 0.0
        try:
            if DOWNLOAD_STOP_EVENT.is_set():
                return 'stopped'
            # 优先：按 歌手-歌名 匹配任意扩展名的已存在文件，存在则跳过
            # （放在取音源服务之前：已下载的歌不该再拉起 Node 子进程）
            existing = song_exists_in_dir(download_dir, song['singer'], song['name'])
            if existing and existing.stat().st_size > 1024:
                # 默认「存在即跳过」，避免重复下载。
                # 但用户把音质从 320k 调到 flac 后，旧的低码率文件会让这首歌
                # 永远不再被下载——想要无损也拿不到。开启 --upgrade-existing
                # 时，先看已有文件是否达到当前请求档位：达标才跳过，不达标就重下。
                if not getattr(args, 'upgrade_existing', False) or \
                        verify_quality(existing, args.quality):
                    with print_lock:
                        print(f'[跳过] {song["name"]} - {song["singer"]} (已存在)')
                    return 'skip'
                with print_lock:
                    print(f'[升级] {song["name"]} - {song["singer"]} '
                          f'(已有 {detect_actual_quality(existing) or "未知"}，'
                          f'重新下载 {args.quality})')

            errors = []
            server = get_worker_server()
            # 目标文件基础名（不含扩展名）：扩展名在下载后按文件内容确定。
            # 用 safe_join 兜底：歌名/歌手来自音源脚本，必须确保拼出的路径不越出下载目录。
            dest_base = safe_join(
                download_dir,
                sanitize_filename(f"{song['singer']} - {song['name']}"),
            )
            # 尝试原源 + 替代源
            # 清单里来源为空（老 v1 格式没有记录 source）时不把这首歌当候选：
            # 空 source 会让音源报「不支持的平台: 」，白白耗掉 3 次退避重试（约 30s/首），
            # 而且每个 worker 都这样卡一遍。直接走按名搜索，又快又准。
            candidates_queue = [song] if song.get('source') else []
            # 只有歌单下载（有数据库）才查同名替代源；单曲下载没有数据库上下文
            if db_path:
                candidates_queue += get_alternative_sources(db_path, song)
            if retry:
                candidates_queue.reverse()
            tried_sources = set()

            # 单首歌的总时间预算：超过就放弃，避免一首卡住整个 worker。
            # 实测失败歌曲常因「多源 × 多音质档 × 每源 20s 超时」累积到 200-400s，
            # 而这段时间足以让其它 5-8 首歌完成下载。宁可把这首歌记进 failed.txt，
            # 也不要它独占一个并发位。
            song_deadline = _t0 + SONG_TIME_BUDGET
            # 首轮优先原平台。重试给按名搜索预留时间，防止两轮都被同一慢源占满。
            reserve = min(SEARCH_TIME_BUDGET, SONG_TIME_BUDGET / 3) if retry else 0
            direct_deadline = song_deadline - reserve

            # 把用户主动暂停的时长归还给本曲和音质档位的预算。
            paused_at = DOWNLOAD_GATE.elapsed()
            quality_deadline = direct_deadline

            def checkpoint():
                nonlocal paused_at, song_deadline, direct_deadline, quality_deadline
                DOWNLOAD_GATE.wait()
                if DOWNLOAD_STOP_EVENT.is_set():
                    raise InterruptedError('用户请求停止')
                elapsed = DOWNLOAD_GATE.elapsed()
                delta = elapsed - paused_at
                song_deadline += delta
                direct_deadline += delta
                quality_deadline += delta
                paused_at = elapsed

            for cand in candidates_queue:
                checkpoint()
                if time.time() > direct_deadline:
                    errors.append('单曲时间预算耗尽')
                    break
                if cand['source'] in tried_sources:
                    continue
                tried_sources.add(cand['source'])
                try:
                    source = cand['source']
                    # 开启降级时，获取链接、下载和严格时长校验都失败后才切换低音质。
                    quality_levels = lower_quality_options(args.quality, args.min_quality if hasattr(args, 'min_quality') else '128k') if args.fallback_quality else [args.quality]
                    quality_errors = []
                    # 不再因为某一档「所有音源均未返回可用链接」就跳过剩余更低档位：
                    # 那条错误文本是多个源的聚合（名字里就可能带 SVIP/授权/加密等词），
                    # 分类器无法可靠判断全部源都属于能力边界；实测曾误把 320k 档
                    # 整个跳过。降档本来就是为了在源只支持低一档时仍能拿到合格文件，
                    # 必须让每档都真正尝试过（是否达标由真实内容校验决定）。
                    # 音质档并行预取：实测**负收益**，默认关闭。
                    # 2026-11-29 实测对照（同机同歌单 10 首）：
                    #   关闭：取链接 40–99s
                    #   开启（等 5s）：取链接 46–150s ← 更差
                    # 原因：并行线程与真正的取链请求抢同一批音源配额（平台限流），
                    # 且 5s 内等不到结果时串行循环还要再问一遍，等于白跑一轮。
                    # 保留函数与开关，供以后在「音源足够快」的环境里再试。
                    if QUALITY_PREFETCH_ENABLED:
                        _prefetch_quality_levels(
                            song, source, cand, quality_levels, server, direct_deadline)
                    for quality_index, requested_quality in enumerate(quality_levels):
                        with optional_timed_stage('downgrade', requested_quality != args.quality):
                            checkpoint()
                            if time.time() > direct_deadline:
                                quality_errors.append('单曲时间预算耗尽')
                                break
                            # 把剩余预算按「还没试过的音质档」均分：否则 flac 档的
                            # 两三轮取链就会把 90s 预算吃光，320k 档根本没机会尝试。
                            # 例：私の言葉 在 flac 花掉 77s 后，320k 只剩跳过。
                            levels_left = max(1, len(quality_levels) - quality_index)
                            remaining_budget = max(0.0, direct_deadline - time.time())
                            quality_deadline = time.time() + remaining_budget / levels_left
                            try:
                                # musicInfo 必须按档位重建：酷狗等平台每个音质档
                                # 用的是不同的 hash，沿用上一个档位的 hash 会一直
                                # 拿到低码率文件，然后被判「音质不达标」。
                                music_info = get_music_info(cand, requested_quality)
                                # 音源脚本内部有随机性：同一首歌多次请求，这次给 128k，
                                # 下次可能给 flac（实测同一 musicInfo 连问 6 次，
                                # 3 次只有 128k、3 次拿到真 FLAC）。
                                # 因此「本轮候选全不达标」时值得再问一轮，只是要排除
                                # 已经下过并拒掉的 URL，避免反复拉同一个坏文件。
                                tried_urls = set()
                                actual_q = None
                                round_errs = []
                                for round_no in range(3):
                                    checkpoint()
                                    if time.time() > quality_deadline:
                                        round_errs.append('单曲时间预算耗尽')
                                        break
                                    _tu = time.time()
                                    cands = None
                                    # 高档已验过的内容可能正好符合当前档位。按用户允许的
                                    # 顺序复验并落盘，不要求音源再次返回完全相同的签名地址。
                                    if round_no == 0 and quality_index > 0:
                                        cands = [{'url': url, 'quality': requested_quality}
                                                 for url, path in verified_files.items()
                                                 if verify_quality(path, requested_quality)] or None
                                    # 只有第一轮且没有本地可用文件时才消费预取结果。
                                    if round_no == 0 and not cands:
                                        cands = prefetch_take(
                                            prefetch_cache_key(song, source, requested_quality),
                                            deadline=quality_deadline)
                                        if cands is not None:
                                            _trace = current_task_trace()
                                            if _trace is not None:
                                                _trace.prefetch_hit = True
                                    if cands is None:
                                        with source_slot(source, deadline=quality_deadline):
                                            with timed_stage('linkFetch'):
                                                trace_bump('linkRequests')
                                                cands = server.get_urls(source, music_info, requested_quality,
                                                                        exclude_urls=tried_urls or None,
                                                                        deadline=quality_deadline,
                                                                        progressive=True)
                                    _url_cost += time.time() - _tu
                                    if not cands:
                                        if round_no == 0:
                                            raise RuntimeError('音源未返回任何链接')
                                        break
                                    batch_errors = []
                                    while cands:
                                        _trace = current_task_trace()
                                        if _trace is not None:
                                            _trace.add_candidates(len(cands))
                                        tried_urls.update(c['url'] for c in cands if c.get('url'))
                                        _td = time.time()
                                        try:
                                            actual_q, _saved = download_with_candidates(
                                                cands, dest_base, song.get('interval'), song.get('singer'),
                                                requested_quality=requested_quality,
                                                reuse=verified_files)
                                            break
                                        except InterruptedError:
                                            raise
                                        except _DirUnwritable:
                                            # 整个目录不可写时必须中止，不再续取或换源。
                                            raise
                                        except Exception as exc:
                                            batch_errors.append(str(exc))
                                        finally:
                                            _dl_cost += time.time() - _td
                                        checkpoint()
                                        if not isinstance(cands, _FirstCandidates) or time.time() >= quality_deadline:
                                            break
                                        # 首个候选校验不通过，继续同一轮，保留已经在途的备选。
                                        _tu = time.time()
                                        try:
                                            cands = remaining_candidates(cands, server, source, quality_deadline)
                                        except InterruptedError:
                                            raise
                                        except RuntimeError as exc:
                                            batch_errors.append(str(exc))
                                            break
                                        finally:
                                            _url_cost += time.time() - _tu
                                    if actual_q is not None:
                                        break
                                    round_errs.append('; '.join(batch_errors))
                                    # 同一轮的备选已试完，只有音质不达标才重新取链。
                                    if '音质不达标' not in round_errs[-1]:
                                        break
                                if actual_q is None:
                                    raise RuntimeError('; '.join(round_errs[-2:]) or '候选均不可用')
                                remember_downloaded(download_dir, _saved)
                                # 升级模式：新文件已落盘，把被替换的旧文件删掉，
                                # 否则目录里会同时留下 320k 与 flac 两个版本。
                                # 只删「不是刚写出的那个」的文件，避免误删。
                                try:
                                    if existing and Path(_saved) != Path(existing) \
                                            and Path(existing).exists():
                                        safe_unlink(existing)
                                except Exception:
                                    pass
                                with print_lock:
                                    downgrade_note = f'，自动降级至 {requested_quality}' if requested_quality != args.quality else ''
                                    print(f'[成功] {song["name"]} - {song["singer"]} [{actual_q}]{downgrade_note}')
                                    _print_timing(song, _url_cost, _dl_cost, time.time() - _t0)
                                _trace = current_task_trace()
                                if _trace is not None:
                                    _trace.final_quality = actual_q
                                return 'success'
                            except InterruptedError:
                                raise
                            except _DirUnwritable:
                                raise
                            except Exception as quality_error:
                                # download_with_candidates 已经把每个候选的错误
                                # 前缀成 `quality: ...`，这里只标当前档位，
                                # 不再嵌一层，否则日志会出现 `320k: 320k: ...`。
                                msg = str(quality_error)
                                if msg.startswith(f'{requested_quality}:'):
                                    quality_errors.append(msg)
                                else:
                                    quality_errors.append(f'{requested_quality}: {msg}')
                    raise RuntimeError('; '.join(quality_errors) or '所有音质均失败')
                except InterruptedError:
                    raise
                except _DirUnwritable:
                    # 最后一处必须放行的位置：把它降成 "源: 错误文本" 后，
                    # 外层 except _DirUnwritable 就再也收不到，整批中止永远不会触发。
                    raise
                except Exception as e:
                    errors.append(f'{cand["source"]}: {e}')

            checkpoint()
            if time.time() >= song_deadline:
                raise RuntimeError('; '.join(errors) if errors else '耗时超限')

            # 缓存命中即可停手；缓存全失败则刷新一次，二次重试直接用新结果。
            try:
                tol = CANDIDATE_TOLERANCE_SEC
                # 降级序列必须和主路径一致：搜到的候选本就以 320k 居多，
                # 若这里只按 args.quality（例如 flac）验收，即便兜底成功拿到
                # 一首可用的 320k 也会被直接判「音质不达标」而整首失败——
                # 这正是「开了自动降级仍大量失败」的来源之一。
                levels = (lower_quality_options(args.quality, args.min_quality)
                          if args.fallback_quality else [args.quality])
                actual_q = None
                fallback_errors = []
                # 外层候选、内层音质档：一个候选在某档「音质不达标」时，
                # 下一档还能复用同一份文件（reuse），所以先把这个候选试完再换下一个。
                # 一旦成功立即 break 两层——作者要求「直到成功」，不必再消耗剩余候选。
                _tu = time.time()
                for src_tag, cands, dropped in cross_source_batches(
                        server, download_dir, song, retry, song_deadline):
                    _url_cost += time.time() - _tu
                    if not cands:
                        if not fallback_errors:
                            fallback_errors.append(
                                f'跨源无合格候选（丢弃 {dropped} 条：歌名/歌手不符或时长超 ±{tol:g}s）')
                        break
                    _trace = current_task_trace()
                    if _trace is not None:
                        _trace.add_candidates(len(cands))
                    with print_lock:
                        print(f'[兜底] {song["name"]} - {song["singer"]}: '
                              f'{len(cands)} 个候选（{src_tag}，丢弃 {dropped} 条），逐个尝试',
                              flush=True)
                    _td = time.time()
                    for ci, cand in enumerate(cands, 1):
                        checkpoint()
                        got_it = False
                        for requested_quality in levels:
                            with optional_timed_stage('downgrade', requested_quality != args.quality):
                                try:
                                    actual_q, _saved = download_with_candidates(
                                        [cand], dest_base, song.get('interval'), song.get('singer'),
                                        requested_quality=requested_quality,
                                        reuse=verified_files,
                                        # 跨源兜底：时长按 ±1 秒验收（作者口径）
                                        interval_tolerance=tol)
                                    got_it = True
                                    break
                                except InterruptedError:
                                    raise
                                except _DirUnwritable:
                                    # 同上：目录写不进去必须上抛，不能降成一首歌的失败
                                    raise
                                except Exception as quality_error:
                                    msg = str(quality_error)
                                    fallback_errors.append(
                                        msg if msg.startswith(f'{requested_quality}:')
                                        else f'{requested_quality}: {msg}')
                                    # 同一地址降档只改变音质门槛，不能修复失效链接或错误版本。
                                    if '音质不达标' not in msg:
                                        break
                        if got_it:
                            with print_lock:
                                via = cand.get('via') or '未知音源'
                                print(f'[兜底] 第 {ci}/{len(cands)} 个候选成功（{via}）', flush=True)
                            break
                        with print_lock:
                            print(f'[兜底] 第 {ci}/{len(cands)} 个候选不可用，继续下一个', flush=True)
                    _dl_cost += time.time() - _td
                    if actual_q is not None:
                        break
                    _tu = time.time()
                if actual_q is None:
                    raise RuntimeError('; '.join(fallback_errors) or '跨源候选均不可用')
                remember_downloaded(download_dir, _saved)
                with print_lock:
                    note = f'，自动降级至 {actual_q}' if actual_q != args.quality else ''
                    print(f'[成功] {song["name"]} - {song["singer"]} [{actual_q}]'
                          f'(按名搜索){note}')
                    _print_timing(song, _url_cost, _dl_cost, time.time() - _t0)
                _trace = current_task_trace()
                if _trace is not None:
                    _trace.final_quality = actual_q
                return 'success'
            except InterruptedError:
                raise
            except _DirUnwritable:
                # 目录整体不可写：直接上抛，让下面 except _DirUnwritable 置位并中止整批。
                # 若在此被拼成字符串，最终只会变成一句普通 RuntimeError，
                # 中止逻辑就永远不会触发（实测过：2 首歌会各跑 2 轮、日志刷满 [失败]）。
                raise
            except Exception as e:
                errors.append(f'按名搜索: {e}')

            raise RuntimeError('; '.join(errors) if errors else '无可用来源')
        except InterruptedError:
            return 'stopped'
        except _DirUnwritable as e:
            # 整个下载目录写不进去：这不是「这一首失败」，而是整批都下不了。
            # 记下原因、让调度层立刻收工，并由外层打印一次可读说明。
            global _dir_unwritable_reason
            err_text = redact_sensitive(str(e))
            _dir_unwritable_reason = err_text
            with print_lock:
                print(f'[错误] {err_text}')
            return ('dir_error', song['name'], song['singer'], err_text)
        except Exception as e:
            err_text = redact_sensitive(str(e))
            with print_lock:
                print(f'[失败] {song["name"]} - {song["singer"]}: {err_text}')
                _print_timing(song, _url_cost, _dl_cost, time.time() - _t0)
            return ('fail', song['name'], song['singer'], err_text)
    start_time = time.time()
    # 每批开始清零：否则「实时速率」会把上一批的字节算进来，显示成虚高速度
    reset_downloaded_bytes()
    # 清空上一批的预取/搜索缓存：直链带签名，跨批复用只会拿到失效链接。
    prefetch_clear()
    # 清空上一批的结构化任务记录，##SUMMARY## 只统计本次任务。
    reset_task_traces()
    # 每个任务重新开始音源级健康状态（上一批的退避不带到下一批）。
    _SOURCE_SCHEDULER.reset()
    worker_count = max(1, min(32, args.workers))
    # 启动后台取链线程：实测取链 23~154s 而下载只需 1~22s，
    # 不预取的话千兆带宽基本在空转（见 start_prefetcher 的注释）。
    _prefetch_stop = start_prefetcher(
        link_songs, args, make_server, workers=max(1, min(3, worker_count // 4 or 1)))
    # 自适应并发：固定并发不可靠——实测同一批歌 8 并发 139s、12 并发 97s，
    # 而另一轮 8 并发反而优于 16 并发（最优值随网络与音源状态漂移）。
    # 这里用「分批调度」：每批完成后根据实测成功率与耗时调整下一批的并发度。
    # 池子按最大并发建好复用，实际同时在跑的任务数由调度器控制。
    max_workers = min(32, max(worker_count, 12))
    stopped_early = False
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            total = len(songs)
            done = 0
            pending_index = 0
            in_flight = {}          # future -> song
            cur_window = worker_count   # 当前允许的在途任务数
            import collections
            recent = collections.deque(maxlen=30)  # 最近结果：True=成功
            # 最近失败的原因（与 recent 平行，成功项记空串）。
            # 用途：区分「内容不符」（重试无用）与「音源超时」（过载，退让即缓解）。
            recent_reasons = collections.deque(maxlen=30)
            batch_done = 0

            def submit_until_full():
                nonlocal pending_index
                while pending_index < total and len(in_flight) < cur_window:
                    DOWNLOAD_GATE.wait()
                    if DOWNLOAD_STOP_EVENT.is_set():
                        return
                    # 目录写不进去就别再派发了：剩下的歌只会重复同一个错误
                    if _dir_unwritable_reason:
                        return
                    s = songs[pending_index]
                    prefetch_mark_dispatched(s, args.quality)
                    fut = pool.submit(process_song, pending_index, s)
                    in_flight[fut] = s
                    pending_index += 1

            submit_until_full()

            while in_flight:
                # 等任意一个完成
                done_set, _ = wait(list(in_flight.keys()), return_when=FIRST_COMPLETED)
                for fut in done_set:
                    song_obj = in_flight.pop(fut, None)
                    done += 1
                    batch_done += 1
                    try:
                        result = fut.result()
                    except Exception as exc:
                        _safe_exc = redact_sensitive(str(exc))
                        result = ('fail', (song_obj or {}).get('name', 'unknown'),
                                  (song_obj or {}).get('singer', ''), _safe_exc)
                        with print_lock:
                            print(f'\n[线程异常] {(song_obj or {}).get("name", "unknown")}: {_safe_exc}')
                    if result == 'stopped' and DOWNLOAD_STOP_EVENT.is_set():
                        for p in in_flight:
                            p.cancel()
                        in_flight.clear()
                        stopped_early = True
                        break
                    if isinstance(result, tuple) and result[0] == 'dir_error':
                        # 整批中止：取消在途任务，跳出调度循环
                        with print_lock:
                            print('[错误] 下载目录不可写，已中止本批剩余歌曲。')
                        for p in in_flight:
                            p.cancel()
                        in_flight.clear()
                        stopped_early = True
                        break
                    if result == 'success':
                        stats['success'] += 1
                        recent.append(True)
                        recent_reasons.append('')
                        if song_obj:
                            mark_resolved(song_obj)
                    elif result == 'skip':
                        stats['skip'] += 1
                        recent.append(True)
                        recent_reasons.append('')
                        # 已存在也算解决：这首不需要再出现在失败清单里
                        if song_obj:
                            mark_resolved(song_obj)
                    elif result == 'stopped':
                        continue
                    else:
                        stats['fail'] += 1
                        recent.append(False)
                        recent_reasons.append(result[3] if len(result) >= 4 else '')
                        if len(result) >= 4:
                            failure = (result[1], result[2], result[3])
                            fail_list.append(failure)
                            failed_songs.append((song_obj, failure))
                        else:
                            failure = (str(result), '', 'unknown')
                            fail_list.append(failure)
                            failed_songs.append((song_obj, failure))

                    elapsed = time.time() - start_time
                    speed = done / elapsed if elapsed > 0 else 0
                    active = len(in_flight)
                    # 界面需要「现在在干嘛、还要多久」：只给 done/total，
                    # 用户只能看到百分比在爬，不知道卡没卡、剩多久。
                    try:
                        _bps = get_downloaded_bytes() / elapsed if elapsed > 0 else 0
                        _remaining = max(0, total - done)
                        _eta = int(_remaining / speed) if speed > 0 else None
                        _names = []
                        for _s in list(in_flight.values())[:3]:
                            if not _s:
                                continue
                            _n = _s.get('name') or ''
                            _a = _s.get('singer') or ''
                            if _n:
                                _names.append(f'{_n} - {_a}' if _a else _n)
                    except Exception:
                        _bps, _eta, _names = 0, None, []
                    try:
                        _progress = {
                            'done': done,
                            'total': total,
                            'success': stats['success'],
                            'fail': stats['fail'],
                            'skip': stats['skip'],
                            'active': active,
                            'speed': round(speed, 1),
                            # bytesPerSec：实时吞吐（含在途分片），与 speed（首/秒）互补
                            'bytesPerSec': round(_bps, 1),
                            # etaSec：按平均速度估算剩余秒数；speed 为 0 时给 null
                            'etaSec': _eta,
                            # activeSongs：正在下载的歌曲（最多 3 首），让用户看到进展
                            'activeSongs': _names,
                        }
                        print('##PROGRESS## ' + json.dumps(_progress, ensure_ascii=False), flush=True)
                    except Exception:
                        pass

                if stopped_early:
                    break

                # 每完成 6 首评估一次：失败率高就降并发，全成功且仍有积压就小幅升
                if batch_done >= 6:
                    fail_rate = 1.0 - (sum(recent) / len(recent) if recent else 1.0)
                    old_window = cur_window
                    # 失败率高**不再降低并发**：实测失败原因几乎全是音源侧不可用
                    # （加密格式 / block ip / 仅授权客户端 / 只有 128k）与 CDN 502/SSL 中断，
                    # 这些都不是「我们压得太狠」造成的，降并发只会让整体更慢。
                    # 只在「失败率极高」时轻微收敛，避免真的把音源打到限流。
                    # 「音源超时密集」要主动退让。
                    #
                    # 依据（2026-11-29，233 首实测）：22 首失败里约 14 首是
                    # 「平台排队超时 / 取链接超时」，而**二次重试时大多又成功了**——
                    # 说明不是没有音源，而是我们把音源侧打满了。
                    # 这类失败占比高时要降并发「喘口气」，而不是硬扛。
                    # 与「内容不符」（时长/歌手/音质）区分开：那类重试无用，降并发纯亏。
                    timeout_like = 0
                    fail_seen = 0
                    for grew in recent_reasons:
                        if not grew:
                            continue
                        fail_seen += 1
                        if classify_failure_reason(grew) in ('source_timeout', 'gateway_timeout'):
                            timeout_like += 1
                    overloaded = fail_seen >= 4 and (timeout_like / fail_seen) >= 0.6

                    if overloaded:
                        # 退让幅度比「普通高失败率」更大：超时是过载信号，要真降下来。
                        cur_window = max(4, cur_window - 3)
                    elif fail_rate > 0.6:
                        cur_window = max(8, cur_window - 2)
                    elif fail_rate < 0.12 and cur_window < max_workers:
                        cur_window = min(max_workers, cur_window + 2)
                    if cur_window != old_window:
                        with print_lock:
                            reason = (f'音源超时占 {timeout_like}/{fail_seen}，让音源喘口气'
                                  if overloaded else
                                  f'失败率 {fail_rate*100:.0f}%')
                        print(f'[调度] 并发窗口 {old_window} → {cur_window}（{reason}）', flush=True)
                    batch_done = 0

                submit_until_full()
    finally:
        # 先停预取线程：它自己也持有一个 Node 音源服务，
        # 不先停会在下面关服务时撞上「正被使用」或被重新拉起。
        try:
            _prefetch_stop.set()
        except Exception:
            pass
        # 无论主循环是否异常退出，都必须回收 Node 子进程。
        # 这里原先没有 try/finally：一旦调度或统计代码抛异常，
        # 每个 worker 线程各起的 Node 实例（最多 32 个）会全部残留成僵尸进程，
        # 用户看到的是「下载器关了但后台还有一堆 node.exe」。
        for worker_server in servers:
            try:
                worker_server.close()
            except Exception:
                pass
        servers.clear()
    print()

    # 停止时等待在途任务收尾：ThreadPoolExecutor 退出时会 join 所有运行中的任务，
    # 这期间它们看到 STOP_EVENT 会立刻放弃剩余候选，把已下完的文件正常落盘。
    if stopped_early and DOWNLOAD_STOP_EVENT.is_set():
        print('[停止] 正在等待在途任务收尾（已下载的文件会保留）……', flush=True)

    if failed_songs and not DOWNLOAD_STOP_EVENT.is_set():
        retry_songs = [song for song, _failure in failed_songs]
        print(f'\n开始二次重试：{len(retry_songs)} 首失败歌曲，切换音源顺序。')
        retry_servers = []
        retry_local = threading.local()

        def get_retry_server():
            server = getattr(retry_local, 'server', None)
            if server is None:
                server = UrlServer(node_exe, args.api, args.api_dir).start()
                retry_local.server = server
                with servers_lock:
                    retry_servers.append(server)
            return server

        old_get_worker_server = get_worker_server
        get_worker_server = get_retry_server
        retry_failures = []
        retry_workers = max(1, min(4, worker_count))
        try:
            with ThreadPoolExecutor(max_workers=retry_workers) as retry_pool:
                retry_futures = {retry_pool.submit(process_song, i, song, True): song for i, song in enumerate(retry_songs)}
                retry_done_count = 0
                for retry_future in as_completed(retry_futures):
                    song = retry_futures[retry_future]
                    try:
                        retry_result = retry_future.result()
                    except Exception as exc:
                        retry_result = ('fail', song['name'], song['singer'], str(exc))
                    if retry_result == 'success':
                        stats['fail'] -= 1
                        stats['success'] += 1
                        fail_list = [item for item in fail_list if not (item[0] == song['name'] and item[1] == song['singer'])]
                        mark_resolved(song)
                    elif retry_result == 'skip':
                        stats['fail'] -= 1
                        stats['skip'] += 1
                        fail_list = [item for item in fail_list if not (item[0] == song['name'] and item[1] == song['singer'])]
                        mark_resolved(song)
                    elif retry_result != 'stopped':
                        retry_failures.append(retry_result)
                    # 重试阶段也要推进度。
                    #
                    # 原先这里一次都不发 ##PROGRESS##，而界面顶部的
                    # 「成功 / 失败」数字完全来自该事件，于是停在主循环结束时的
                    # 数字不再更新。用户看到的是「成功 185 失败 46」，
                    # 而引擎最终汇总打印「成功 216 失败 15」——两边对不上，
                    # 让人以为统计出错。这里把重试后的真实计数推给界面。
                    retry_done_count += 1
                    try:
                        _progress = {
                            'done': stats['success'] + stats['fail'] + stats['skip'],
                            'total': len(songs),
                            'success': stats['success'],
                            'fail': stats['fail'],
                            'skip': stats['skip'],
                            'active': 0,
                            'speed': None,
                            # 界面据此显示「正在二次重试 X/Y 首」。
                            # 只有 retrying 标记而无数量的老版本，界面会退化成
                            # 只说「正在二次重试」，作者实测时就以为卡住了。
                            'retrying': True,
                            'retryDone': retry_done_count,
                            'retryTotal': len(retry_songs),
                        }
                        print('##PROGRESS## ' + json.dumps(_progress, ensure_ascii=False),
                              flush=True)
                    except Exception:
                        pass
        finally:
            # 同主循环：重试阶段也要保证 Node 子进程被回收
            for retry_server in retry_servers:
                try:
                    retry_server.close()
                except Exception:
                    pass
        if retry_failures:
            fail_list = [(item[1], item[2], item[3]) for item in retry_failures if len(item) >= 4]
        else:
            fail_list = []
        print(f'二次重试完成：仍失败 {len(fail_list)} 首。')

    # 收尾时再推一次最终计数，保证界面数字与引擎汇总完全一致
    # （含停止时补记的「未完成」条目）。
    try:
        _final = {
            'done': stats['success'] + stats['fail'] + stats['skip'],
            'total': len(songs),
            'success': stats['success'],
            'fail': stats['fail'],
            'skip': stats['skip'],
            'active': 0,
            'speed': None,
            'finished': True,
        }
        print('##PROGRESS## ' + json.dumps(_final, ensure_ascii=False), flush=True)
    except Exception:
        pass

    # 结束时把失败原因归类打出来（作者要求：失败要知道为什么）。
    # 不打的话，作者只能看到「失败 22 首」，无法判断该重试、该换源还是该放弃。
    try:
        for _line in format_failure_summary([(n, s, e) for n, s, e in fail_list]):
            print(_line, flush=True)
    except Exception:
        pass

    # 新的稳定错误码诊断：是否值得稍后重试、建议动作、以及「能播 != 能下」说明。
    try:
        for _line in format_failure_diagnostics([(n, s, e) for n, s, e in fail_list]):
            print(_line, flush=True)
    except Exception:
        pass

    # 结构化汇总：基准对比用（阶段耗时分位、请求数、重试数、预取命中数）。
    try:
        _summary = build_run_summary(time.time() - start_time,
                                     stats['success'], stats['fail'], stats['skip'])
        print('##SUMMARY## ' + json.dumps(_summary, ensure_ascii=False), flush=True)
    except Exception:
        pass

    # 被动停止时，把「本次还没轮到下载」的歌补进失败清单。
    #
    # 为什么必须补：用户点「停止」后，未被派发的歌与在途但被中断的歌
    # 既不算 success 也不进 fail_list。它们若不在旧清单里（首次下载），
    # 就会**彻底消失**——用户下次点「重试上次失败的歌」根本看不到它们，
    # 只能自己回忆还差哪些。这与「失败要有记录」的设计目标相悖。
    #
    # 只在「用户主动停止」时补，且用明确的错误原因，方便区分于真正的下载失败。
    if stopped_early or DOWNLOAD_STOP_EVENT.is_set():
        known = {_failed_key({'name': n, 'singer': s}) for n, s, _e in fail_list}
        intercepted = 0
        for song in songs:
            key = _failed_key(song)
            if key in known or key in resolved_keys:
                continue
            # 已存在于磁盘的歌不算「没下」
            if song_exists_in_dir(download_dir, song['singer'], song['name']):
                continue
            fail_list.append((song['name'], song['singer'], '下载被用户停止，尚未完成'))
            failed_songs.append((song, (song['name'], song['singer'], '下载被用户停止，尚未完成')))
            known.add(key)
            intercepted += 1
        if intercepted:
            stats['fail'] += intercepted
            print(f'[提示] 有 {intercepted} 首因停止未完成，已记入失败清单，可稍后重试。',
                  flush=True)

    # 总结
    print('\n' + '=' * 50)
    if DOWNLOAD_STOP_EVENT.is_set():
        print('下载已停止，已完成的文件会保留，未完成文件不会写入正式文件。')
    else:
        print('下载完成！')
    print(f'成功 {stats["success"]} 首，失败 {stats["fail"]} 首，跳过 {stats["skip"]} 首')
    print(f'保存位置: {download_dir}')
    report_path = download_dir / FAILED_FILE_NAME
    if fail_list:
        print('\n失败的歌曲：')
        for name, singer, err in fail_list:
            print(f'  {singer} - {name}: {err}')

    # 统一维护失败清单（v2）：
    #   1. 先读回旧清单，保留历次失败记录（用户可能还没重试过）
    #   2. 把本次已解决的歌（成功落盘 / 已存在跳过）摘掉，清单不会越滚越大
    #   3. 本次仍失败的歌以最新错误原因写回，并补上 source/interval
    #      （重试时先问原平台，比纯按名搜索命中率高）
    if resolved_keys or fail_list:
        merged = {}
        for old in load_failed_songs(download_dir):
            merged[_failed_key(old)] = old
        for key in resolved_keys:
            merged.pop(key, None)
        # failed_songs 是 (song_obj, failure) 列表，用它还原 source/interval
        origin_by_key = {}
        for song_obj, _failure in failed_songs:
            if isinstance(song_obj, dict):
                origin_by_key[_failed_key(song_obj)] = song_obj
        for name, singer, err in fail_list:
            item = {
                'name': name,
                'singer': singer,
                'source': '',
                'interval': '',
                'error': err,
            }
            origin = origin_by_key.get((strict_song_key(name), strict_song_key(singer)))
            if origin:
                item['source'] = str(origin.get('source') or '')
                item['interval'] = str(origin.get('interval') or '')
                # 保留平台 ID 与 meta：重试时可直接命中原平台记录，
                # 不必依赖「按名搜索」重新找一遍（搜索接口经常不可用）。
                # 早先刻意不存 ID，理由是「ID 会失效」；但实测失效远比
                # 搜不到常见，且 ID 失效时自然会退回搜索，因此保留更有价值。
                if origin.get('id'):
                    item['id'] = str(origin['id'])
                if origin.get('meta'):
                    item['meta'] = origin['meta']
            merged[_failed_key(item)] = item
        write_failed_file(download_dir, list(merged.values()))
        if fail_list:
            print(f'\n失败清单已写入: {report_path}（共 {len(merged)} 首）')
            print('提示：失败可能是音源临时不可用，稍后可在「下载歌曲」页点「重试上次失败的歌」。')
        elif merged:
            print(f'\n失败清单还剩 {len(merged)} 首历史记录（本次未涉及）。')
        else:
            print('\n失败清单已清空（之前的失败歌曲本次都已补齐）。')


def resolve_failed_dir(args):
    """确定失败清单所在目录。

    取值顺序：`--retry-failed` / `--count-failed` 显式给的目录 → `--dir` → 设置里的默认目录。
    最后一级兜底很关键：GUI 的「重试」按钮在用户没填下载目录时**不传值**，
    此时必须落到引擎自己的默认目录，才能读到「开始下载」留在那里的 failed.txt。
    """
    explicit = getattr(args, 'retry_failed', None)
    if explicit is None:
        explicit = getattr(args, 'count_failed', None)
    text = str(explicit or '').strip()
    if text:
        return Path(text)
    if str(getattr(args, 'dir', '') or '').strip():
        return Path(args.dir)
    return Path(load_config()['dir'])


def run_count_failed(args):
    """输出失败清单里可重试的歌曲数量（JSON），供 GUI 决定是否显示重试按钮。

    只输出一行 JSON：stdout 是 GUI 的解析通道，任何多余输出都会破坏解析。
    文件不存在时输出 0（而不是报错）——「没有失败清单」是正常状态。
    """
    directory = resolve_failed_dir(args)
    songs = load_failed_songs(directory)
    print(json.dumps({'count': len(songs), 'dir': str(directory)}, ensure_ascii=False), flush=True)
    return 0


# 音源体检用的探测样本：选几首不同平台、不同年代、命中率高的常见歌。
# 用固定样本而不是随机歌，是为了让多次体检结果可比（同一把尺子）。
_PROBE_SAMPLES = [
    ('kw', '晴天', '周杰伦', '186016'),
    ('kw', '夜曲', '周杰伦', '186021'),
    ('wy', '晴天', '周杰伦', '186016'),
]


def run_check_update(args):
    """检查 GitHub 上是否有新版本，输出一行 JSON。

    只输出 JSON（stdout 是 GUI 的解析通道）。网络失败时返回 ok:false 而不是报错退出——
    「检查更新失败」不应打断用户任何正常操作。
    """
    node_exe = args.node or find_node()
    if not node_exe:
        print(json.dumps({'ok': False, 'error': '未找到 Node.js'}, ensure_ascii=False), flush=True)
        return 1

    repo = getattr(args, 'update_repo', None) or 'MyGodKnow/lx-music-downloader'

    # 注意：这里**不能**复用 UrlServer —— 它启动时必须加载音源目录里的脚本，
    # 而「检查更新」根本不需要音源。之前误把引擎目录当音源目录传进去，
    # 结果 Node 把 lx_url_server.js 自己当音源加载并报错。
    # 因此直接起一个最小的 Node 子进程，只发 checkUpdate 一条指令。
    # 注意：必须用 RESOURCE_DIR 而不是 dirname(__file__)。
    # PyInstaller 打包后 __file__ 指向临时解压目录，与真实的资源目录不一致，
    # 用错会导致找不到 lx_url_server.js（表现为「未收到响应」且 stderr 全空）。
    script = URL_SERVER
    if not os.path.isfile(script):
        print(json.dumps({'ok': False, 'error': '找不到 lx_url_server.js'}, ensure_ascii=False), flush=True)
        return 1

    cmd = [node_exe]
    # 注意：这里**刻意不加 --permission**。
    # --permission 是给「加载第三方音源脚本」用的隔离；而检查更新不加载任何
    # 第三方脚本，只发一个 HTTPS 请求。加上它反而会让 Node 内部某些 API
    # （如读取临时目录）被拒绝，触发 uncaughtException 后进程直接退出，
    # 表现为「未收到响应」且 stderr 只有一行 Access to this API has been restricted。
    # 不开隔离不会降低安全性：这里执行的只有我们自己的 lx_url_server.js。
    #
    # --update-only：让 Node 完全跳过音源加载。否则音源目录为空时
    # failNoSources 会 exit(1)，导致没导入音源的用户永远查不了更新。
    cmd += [script, '--update-only']

    proc = None
    try:
        if os.environ.get('LX_DEBUG_UPDATE') == '1':
            print(f'[update] 命令: {cmd}', file=sys.stderr, flush=True)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            env=build_sandbox_env(),
        )
        # init() 失败时 Node 会 exit(1)，此时 stdout 只有 {"ready":true} 或什么都没有，
        # 但 checkUpdate 的响应仍可能已写入 —— 所以先读完 stdout 再判断。
        try:
            out, err = proc.communicate(
                json.dumps({'id': 1, 'cmd': 'checkUpdate', 'repo': repo}) + '\n',
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            # 超时必须把子进程收干净：只 kill 不 wait 会留下句柄与管道（Windows 上
            # 表现为句柄泄漏），而且旧代码会掉到通用 except 里、
            # 把英文的 "Command ... timed out" 原样丢给用户。
            proc.kill()
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            print(json.dumps({'ok': False, 'error': '检查更新超时（网络较慢或 GitHub 不可达）'},
                             ensure_ascii=False), flush=True)
            return 0
        if os.environ.get('LX_DEBUG_UPDATE') == '1':
            print(f'[update] rc={proc.returncode} stdout={out[:300]!r}', file=sys.stderr, flush=True)
            print(f'[update] stderr={err[:600]!r}', file=sys.stderr, flush=True)
        payload = {'ok': False, 'error': '未收到响应'}
        for line in (out or '').splitlines():
            line = line.strip()
            if not line.startswith('{'):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get('id') == 1:
                payload = obj
        payload.pop('id', None)
        print(json.dumps(payload, ensure_ascii=False), flush=True)
        return 0 if payload.get('ok') else 1
    except Exception as exc:
        print(json.dumps({'ok': False, 'error': str(exc)[:200]}, ensure_ascii=False), flush=True)
        return 1
    finally:
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


def run_probe_sources(args):
    """音源体检：并行检查各音源的链接可用性和响应速度。

    输出一行 JSON（stdout 是 GUI 的解析通道，必须保持纯净）：
      {"sources":[{"name","fileName","fileCount","fileHash","status","okCount","total","speedMs","error"}],"probedAt":...}
    status: ok（全部成功）/ flaky（部分成功）/ dead（全部失败）/ skipped（未探测）

    **进度日志一律写 stderr**：stdout 只留给最终 JSON。
    GUI 从 stderr 读取进度，从本轮 stdout 读取报告。缓存只用于下次启动。

    设计取舍：
      - 每个源用同一组探测样本，保证横向可比；
      - 样本故意跨平台（kw + wy），避免只测一个平台时把「只支持某平台」的源误判为死；
      - 全失败才算 dead，部分成功记为 flaky —— 音源抖动很常见，一次失败不足以判死。
    """
    def log(msg):
        print(f'[体检] {msg}', file=sys.stderr, flush=True)

    def failed(message):
        log('已收到停止请求，取消体检' if message == '已停止' else f'失败：{message}')
        print(json.dumps({'error': message}, ensure_ascii=False), flush=True)
        return 1

    node_exe = args.node or find_node()
    if not node_exe:
        return failed('未找到 Node.js')
    missing = check_sources(args.api, args.api_dir)
    if missing:
        return failed(missing.removeprefix('[错误] '))

    probes = [
        {'source': src, 'quality': args.probe_quality or '320k',
         'musicInfo': {'name': name, 'singer': singer, 'source': src,
                       'songId': song_id, 'id': song_id}}
        for src, name, singer, song_id in _PROBE_SAMPLES
    ]

    log(f'开始：{len(probes)} 个探测样本（'
        + '、'.join(f'{s[0]}:{s[1]}' for s in _PROBE_SAMPLES) + '）')
    server = UrlServer(node_exe, args.api, args.api_dir)
    finished = threading.Event()

    def interrupt_on_stop():
        # 初始化和等待第一条进度时都可能阻塞在 readline。只中断本轮独占的 Node，
        # 由主线程统一回收进程和管道，避免跨线程关闭正在读取的文件。
        while not finished.wait(0.1):
            if DOWNLOAD_STOP_EVENT.is_set() and server.proc is not None:
                try:
                    server.proc.terminate()
                except OSError:
                    pass
                return

    watcher = threading.Thread(target=interrupt_on_stop, daemon=True)
    watcher.start()
    try:
        if DOWNLOAD_STOP_EVENT.is_set():
            return failed('已停止')
        server.start()

        # 边跑边把进度写 stderr：Node 侧每完成一个音源就发一行 probeProgress
        def on_progress(line):
            if DOWNLOAD_STOP_EVENT.is_set():
                raise InterruptedError('用户请求停止')
            try:
                obj = json.loads(line)
            except Exception:
                return
            if obj.get('event') != 'probeProgress':
                return
            name = obj.get('name', '?')
            status = obj.get('status', '')
            ok_n = obj.get('okCount', 0)
            total = obj.get('total', 0)
            speed = obj.get('speedMs')
            completed = obj.get('completedSources')
            total_sources = obj.get('totalSources')
            progress = (
                f'进度 {completed}/{total_sources} · '
                if isinstance(completed, int) and isinstance(total_sources, int)
                else ''
            )
            if status == 'skipped':
                log(f'{progress}跳过 {name}（{obj.get("error") or "未探测"}）')
                return
            mark = {'ok': '正常', 'flaky': '不稳定', 'dead': '失活'}.get(status, status)
            tail = f'  {speed} ms' if speed is not None else ''
            log(f'{progress}{mark} {name}（{ok_n}/{total}）{tail}')

        resp = server.request('probeSources', probes=probes,
                              timeoutMs=getattr(args, 'probe_timeout_ms', 8000),
                              on_event=on_progress)
    except (OSError, RuntimeError) as exc:
        return failed('已停止' if DOWNLOAD_STOP_EVENT.is_set() else redact_sensitive(str(exc)))
    finally:
        finished.set()
        watcher.join()
        server.close()

    if DOWNLOAD_STOP_EVENT.is_set():
        return failed('已停止')
    if not resp.get('ok'):
        return failed(resp.get('error') or '体检失败')

    sources = resp.get('sources', [])
    ok_n = sum(1 for s in sources if s.get('status') == 'ok')
    flaky_n = sum(1 for s in sources if s.get('status') == 'flaky')
    dead_n = sum(1 for s in sources if s.get('status') == 'dead')
    skipped_n = sum(1 for s in sources if s.get('status') == 'skipped')
    skipped = f'，跳过 {skipped_n} 个' if skipped_n else ''
    log(f'完成：正常 {ok_n} 个，不稳定 {flaky_n} 个，失活 {dead_n} 个{skipped}')

    # 记录本轮完成时的系统时间，不依赖加载第三方音源的 Node 进程时钟。
    result = {'sources': sources, 'probedAt': time.time_ns() // 1_000_000, 'cacheSaved': True}

    # 仅用完整的新报告替换历史缓存。音源目录被安全软件拦截时，退回到
    # 引擎工作目录下的独立元数据目录，避免本轮结果只留在内存里。
    cache_dir = args.api_dir or USER_SOURCES_DIR
    primary = Path(cache_dir) if cache_dir else None
    try:
        if not primary or not primary.is_dir():
            raise FileNotFoundError('音源目录不存在')
        _write_probe_cache(primary / '.probe.json', result)
    except OSError as primary_error:
        try:
            fallback = _probe_cache_fallback_dir()
            if primary and primary.absolute() == fallback:
                result['cacheSaved'] = False
                log(f'缓存写入失败，本轮结果仍可查看（{primary_error}）')
            else:
                fallback_report = dict(result, cacheFallback=True)
                _write_probe_cache(fallback / '.probe.json', fallback_report)
                result = fallback_report
                log(f'缓存写入失败，已保存到备用位置（主目录：{primary_error}）')
        except OSError as exc:
            result['cacheSaved'] = False
            log(f'缓存写入失败，本轮结果仍可查看（主目录：{primary_error}；备用位置：{exc}）')

    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def _probe_cache_fallback_dir():
    """返回与 Rust engine_workdir 一致的独立缓存目录。"""
    return Path.cwd() / 'lx-downloader-sources'


def _write_probe_cache(cache_path, result):
    """原子写入体检缓存，目标为只读时只解除该文件的只读属性。"""
    cache_path = Path(cache_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=cache_path.parent,
                                         prefix='.probe.json.', suffix='.tmp', delete=False) as f:
            tmp_path = Path(f.name)
            json.dump(result, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp_path, cache_path)
        except PermissionError:
            # Windows 替换只读文件会报 WinError 5。仅处理普通缓存文件，不跟随链接。
            if os.name != 'nt' or not cache_path.exists():
                raise
            mode = cache_path.lstat().st_mode
            if not stat.S_ISREG(mode) or mode & stat.S_IWRITE:
                raise
            os.chmod(cache_path, mode | stat.S_IWRITE)
            try:
                os.replace(tmp_path, cache_path)
            except OSError:
                os.chmod(cache_path, mode)
                raise
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def run_retry_failed(args):
    """只重试上次失败的歌：读 <目录>/failed.txt，只下载其中歌曲。

    与普通歌单下载的区别：
      1. 歌单来源是失败清单，不需要数据库/歌单（但数据库仍可用于查替代源）
      2. 已存在的歌由 process_song 里的 song_exists_in_dir 直接跳过
      3. 下载完成后 run_download 会把成功的歌从清单里摘掉
    """
    directory = resolve_failed_dir(args)
    items = load_failed_songs(directory)
    if not items:
        print(f'[提示] {directory / FAILED_FILE_NAME} 里没有待重试的歌曲，无需重试。')
        return 0
    songs = [failed_to_song(item) for item in items]
    # 关键：重试时下载目录**必须**与清单目录一致，否则「成功的歌从清单移除」会写错地方
    # （读 X 的清单、写 Y 的清单，成功的歌永远移不出去，清单只增不减）。
    # 因此即使显式传了不同的 --dir 也以清单目录为准，并明确告知用户。
    if str(getattr(args, 'dir', '') or '').strip() and \
            Path(args.dir).resolve() != directory.resolve():
        print(f'[提示] --dir 已按失败清单目录覆盖为: {directory}')
    args.dir = str(directory)
    print(f'\n重试失败歌曲：共 {len(songs)} 首（来自 {directory / FAILED_FILE_NAME}）')
    # 清单里没有平台 ID，但如果有数据库，仍可查「同名其他平台版本」当替代源
    db_path = None
    try:
        detected = detect_database(args.db)
        if detected and not is_lxmc_file(detected):
            db_path = detected
    except Exception:
        db_path = None
    return run_download(args, songs, db_path=db_path, title=None)


def run_search(args):
    """单曲搜索模式：按关键词搜索歌曲，以 JSON 输出候选列表（不下载）。
    输出为单行 JSON 数组，字段与 GUI 搜索结果表对应：
      [{name, singer, source, interval, id, via, album, qualitys}]
    出错时以 [错误] 前缀输出到 stderr 并返回非零码。
    """
    node_exe = args.node or find_node()
    if not node_exe:
        print('[错误] 未找到 Node.js，请安装或用 --node 指定路径')
        return 1
    missing = check_sources(args.api, args.api_dir)
    if missing:
        print(missing)
        if '停用' not in missing:
            print('提示：请在 GUI「音源」页导入音源脚本后再搜索。')
        return 1
    server = None
    try:
        server = UrlServer(node_exe, args.api, args.api_dir).start()
        songs = server.search_songs(args.search, max(1, args.search_limit))
        print(json.dumps(songs, ensure_ascii=False), flush=True)
        return 0
    except Exception as exc:
        print(f'[错误] 搜索失败: {redact_sensitive(str(exc))}')
        return 1
    finally:
        if server is not None:
            server.close()


def load_song_file(path):
    """读取 GUI 传入的待下载歌曲 JSON（单曲下载用）。

    支持两种形态：
      - 单首：{"name": "...", "singer": "...", "source": "kw", ...}
      - 多首：{"songs": [ {...}, {...} ]} 或直接 [...]
    返回与 get_songs() 同构的歌曲列表（含 meta 字段）。
    """
    raw = Path(path).read_text(encoding='utf-8')
    data = json.loads(raw)
    if isinstance(data, dict) and 'songs' in data:
        items = data['songs']
    elif isinstance(data, dict):
        items = [data]
    elif isinstance(data, list):
        items = data
    else:
        raise RuntimeError('歌曲文件格式无法识别')
    songs = []
    # 在过滤和调度前标记原行。重试会重新编号，不能靠 taskId 回填逐曲结果。
    for index, s in enumerate(items):
        if not isinstance(s, dict):
            continue
        name = str(s.get('name', '') or '').strip()
        if not name:
            continue
        singer = str(s.get('singer', '') or '').strip()
        meta = {k: v for k, v in s.items()
                if k not in ('name', 'singer', 'source', 'interval', 'meta') and v is not None}
        if isinstance(s.get('meta'), dict):
            meta.update(s['meta'])

        # 兼容音源期望的 ID 字段名。
        #
        # 关键：数据库里的 id 形如 `wy_30070747`（带平台前缀），而音源要的是
        # 纯数字 `30070747`。若 meta 已带纯数字 songId（歌单路径），以 meta 为准；
        # 否则把前缀剥掉，避免把 `wy_30070747` 直接喂给音源导致取链失败。
        sid = s.get('id') or s.get('songId') or s.get('songmid')
        bare_sid = re.sub(r'^[A-Za-z]{2}_', '', str(sid)) if sid is not None else None
        src = str(s.get('source', '') or '')

        # meta 里已有的 songId 优先（那是数据库原始 ID，最准确）
        meta_song_id = meta.get('songId') or meta.get('songmid') or meta.get('id')
        if meta_song_id is not None:
            # 若 meta 里也是带前缀的，同样剥掉
            meta_song_id = re.sub(r'^[A-Za-z]{2}_', '', str(meta_song_id))
        effective_id = meta_song_id or bare_sid

        if effective_id is not None:
            meta.setdefault('id', effective_id)
            meta.setdefault('songId', effective_id)
            if src == 'tx':
                meta.setdefault('songmid', str(effective_id))
        songs.append({
            '_input_index': index,
            'id': str(sid or ''),
            'name': name,
            'singer': singer,
            'source': src,
            'interval': s.get('interval', '') or '',
            'meta': json.dumps(meta, ensure_ascii=False),
        })
    return songs


def _write_crash_log(exc):
    try:
        log_path = Path(APP_DIR) / 'lx-downloader-crash.log'
        with log_path.open('a', encoding='utf-8') as f:
            f.write('\n' + '=' * 72 + '\n')
            f.write(time.strftime('%Y-%m-%d %H:%M:%S') + '\n')
            f.write(redact_sensitive(traceback.format_exc()))
        return log_path
    except Exception:
        return None


def _ensure_utf8_stdio():
    """把 stdout/stderr 切到 UTF-8 并容错，避免 OSError [Errno 22]。

    真实故障：GUI 用 `--check-update` 调用引擎时，stdout 是管道且编码为
    cp936 一类的本地代码页；一旦输出里出现本地代码页无法编码的字符，
    `print(..., flush=True)` 会抛 `OSError: [Errno 22] Invalid argument`，
    整个进程随即崩溃，GUI 只看到「检查更新失败」甚至「未收到响应」。

    这里不依赖「猜对编码」：直接把标准流重开为 UTF-8 + errors='replace'，
    即使真有无法编码的字符也只会变成替换符，不会让进程挂掉。
    """
    for name in ('stdout', 'stderr'):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
            continue
        except Exception:
            pass
        # PyInstaller 的窗口版没有 reconfigure 时，退回到缓冲包装
        try:
            buf = getattr(stream, 'buffer', None)
            if buf is not None:
                wrapper = io.TextIOWrapper(buf, encoding='utf-8', errors='replace',
                                           line_buffering=True)
                setattr(sys, name, wrapper)
        except Exception:
            pass


def _ensure_usable_cwd():
    """确保当前工作目录有效；失效就切到一个肯定可用的位置。

    为什么需要：Windows 上如果进程的 CWD 指向一个**已被删除**的目录，
    之后所有相对路径操作、tempfile 探测都会失败，而报出来的错误极具误导性：
      - [Errno 2] No usable temporary directory found in [...]
      - [Errno 13] Permission denied / [WinError 5] 拒绝访问
    看起来像「目录没权限」，实际是 CWD 废了（实测可稳定复现：
    把 CWD 设为随后被删除的目录，即出现上述两组错误）。
    父进程（GUI）已经显式设置 current_dir，这里是引擎侧的第二道防线：
    即使被单独运行或父进程环境异常，也能自愈。
    """
    try:
        os.getcwd()
        # 还要验证真的能访问（getcwd 在某些失效状态下仍返回字符串）
        os.listdir('.')
        return
    except Exception:
        pass
    # 候选必须「用时才算」：tempfile.gettempdir() 在临时目录不可用时自身会抛
    # FileNotFoundError，若在循环外提前求值，这个函数会在自愈开始前就崩掉。
    def _candidate_dirs():
        for maker in (lambda: os.path.expanduser('~'),
                      tempfile.gettempdir,
                      lambda: os.path.dirname(os.path.abspath(sys.argv[0] or '.'))):
            try:
                yield maker()
            except Exception:
                continue

    for cand in _candidate_dirs():
        try:
            if cand and os.path.isdir(cand):
                os.chdir(cand)
                return
        except Exception:
            continue


if __name__ == '__main__':
    _ensure_utf8_stdio()
    try:
        # 放在 try 内：自愈本身失败时也要走下面的崩溃日志路径，
        # 而不是甩一个未捕获 traceback 给用户。
        _ensure_usable_cwd()
        run()
    except KeyboardInterrupt:
        request_stop()
        print('已停止。')
    except Exception as exc:
        crash_log = _write_crash_log(exc)
        print(f'\n[致命错误] {redact_sensitive(str(exc))}')
        # 必须打印完整 traceback 的末几行到 stderr：
        # GUI 只透传 stdout/stderr，光有「[致命错误] xxx」在 sqlite 这类
        # 异常上等于没说（例如 unable to open database file 不告诉你是哪个文件）。
        try:
            print(redact_sensitive(traceback.format_exc().strip()), file=sys.stderr)
        except Exception:
            pass
        if crash_log:
            print(f'详细错误已保存：{crash_log}')
        # 关键：异常必须以非零退出码结束。
        # 原实现走完 except 就正常返回，退出码是 0——GUI 侧 client 看到
        # 「成功但输出里没有歌单」，于是报成「未能解析到歌单」（误导性提示），
        # 真正的原因（数据库打不开）被彻底吞掉。这是本次「读不到歌单」的直接成因之一。
        sys.exit(1)
    finally:
        # 双击控制台 EXE 时不要在完成/异常后直接关闭窗口。
        #
        # 关键：GUI（Tauri）调用时 stdin 被重定向到 NUL 设备，某些环境下
        # isatty() 仍会返回 True，于是这里会等待输入并打印提示语，
        # 污染 stdout —— 上层按 JSON 解析时就会报
        # 「返回了非 JSON 内容: 程序已结束，输入 q 退出：」。
        #
        # 因此追加三个条件：
        #   1. 只有显式传入 --interactive 才等待（GUI 永远不传）
        #   2. stdin 与 stdout 都必须是真终端
        #   3. 任何情况下都不把提示写到 stdout
        interactive = (
            getattr(sys, 'frozen', False)
            and '--interactive' in sys.argv
            and sys.stdin is not None
            and sys.stdout is not None
            and sys.stdin.isatty()
            and sys.stdout.isatty()
        )
        if interactive:
            try:
                while True:
                    answer = input('\n程序已结束，输入 q 退出：').strip().lower()
                    if answer == 'q':
                        break
                    print('请输入 q 退出程序。')
            except (EOFError, KeyboardInterrupt):
                pass
