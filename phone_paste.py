#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
极简「手机浏览器 ↔ 本机粘贴/传文件」工具。

原理：
  1. 本机启动一个 HTTP 服务，手机浏览器扫码/打开带一次性 token 的地址；
  2. 手机输入文本，点「粘贴到电脑」：只写 PRIMARY 选区并注入鼠标中键，
     不触碰 CLIPBOARD，避免污染 Ctrl+V 的内容；
  3. 内置 uinput 虚拟鼠标优先；不可用时才退到 ydotool 中键兜底；
  4. 平行功能：手机可多选文件上传到本机下载目录；本机剪贴板复制 Nautilus 文件后，
     手机网页按钮可下载这些文件；剪贴板里的普通文本也可传回手机。

不依赖任何第三方 Python 包；二维码用 qrencode 在终端直接打印。
仅监听局域网，不要暴露公网。
"""

import argparse
import binascii
import ctypes
import getpass
import json
import mimetypes
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEFAULT_PORT = 8765
TOKEN_BYTES = 12          # 一次性访问令牌长度（十六进制）
MAX_TEXT_CHARS = 200_000  # 单次粘贴文本上限

# 剪贴板普通文本读取候选（仅用于判断剪贴板是否有文字）
CLIPBOARD_READ_CANDIDATES = [
    ("wl-paste", ["--no-newline"]),
    ("xclip", ["-selection", "clipboard", "-o"]),
    ("xsel", ["--clipboard", "--output"]),
]
# PRIMARY 选区写入候选（中键粘贴通道，不碰 Clipboard）
PRIMARY_WRITE_CANDIDATES = [
    ("wl-copy", ["--primary"]),
    ("xclip", ["-selection", "primary"]),
    ("xsel", ["--primary", "--input"]),
]
# 文件 URI 列表读取候选（Nautilus 复制文件时写 text/uri-list）
URI_LIST_READ_CANDIDATES = [
    ("wl-paste", ["-t", "text/uri-list"]),
    ("xclip", ["-selection", "clipboard", "-t", "text/uri-list", "-o"]),
    ("xsel", ["--clipboard", "--output", "--format", "text/uri-list"]),
]

# ---------------------------------------------------------------------------
# uinput 虚拟键盘（核心：让 Wayland 会话能收到注入的按键）
# ---------------------------------------------------------------------------

UINPUT_DEV = "/dev/uinput"

# 本脚本自带的 uinput 权限规则：不依赖任何其它软件包顺带安装的 udev 规则。
# TAG+="uaccess" 会给当前登录会话的用户加 ACL，无需把用户塞进 input 组。
UINPUT_UDEV_RULE = 'KERNEL=="uinput", MODE="0660", GROUP="input", TAG+="uaccess"'
UINPUT_UDEV_PATH = "/etc/udev/rules.d/70-phone-paste-uinput.rules"

# 开机自加载 uinput：少了它，每次重启后模块都不在，/dev/uinput 会退回
# devtmpfs 的 root:root 0600 静态节点，普通用户打不开（SilentInput 同受影响）。
# 更麻烦的是死结：模块要"有人打开 /dev/uinput"才按需加载，而打开前就
# 被 0600 挡掉，udev 规则因此永远等不到 uevent。写这个文件即解结。
UINPUT_MODULE_CONF = "/etc/modules-load.d/uinput.conf"
UINPUT_MODULE_SYSFS = "/sys/module/uinput"


def uinput_udev_cmd() -> str:
    # 规则里只有双引号，用单引号包住即可，无需转义
    return (f"printf '%s\\n' '{UINPUT_UDEV_RULE}' "
            f"| sudo tee {UINPUT_UDEV_PATH} "
            f"&& sudo udevadm control --reload "
            f"&& sudo udevadm trigger --name-match=uinput --action=add")


def uinput_manual_cmds() -> list[str]:
    """自动修复不可用时，给人手动复制的一整套命令。"""
    return [
        f"printf 'uinput\\n' | sudo tee {UINPUT_MODULE_CONF}",
        "sudo modprobe uinput",
        uinput_udev_cmd(),
    ]


def uinput_module_loaded() -> bool:
    return os.path.isdir(UINPUT_MODULE_SYSFS)


def uinput_writable() -> bool:
    """真开一次 /dev/uinput 判断，比 os.access 更准（覆盖 ACL 生效的情况）。"""
    try:
        os.close(os.open(UINPUT_DEV, os.O_WRONLY | os.O_NONBLOCK))
    except OSError:
        return False
    return True


def _sudo(argv, feed: bytes | None = None) -> bool:
    """跑一条 sudo。有终端就正常要密码，没终端（如自启动）只试免密。"""
    tty = sys.stdin.isatty()
    cmd = ["sudo"] + ([] if tty else ["-n"]) + list(argv)
    try:
        # 有终端时不接管 stderr：sudo 的密码提示和报错直接落在用户眼前
        proc = subprocess.run(cmd, input=feed,
                              stdout=subprocess.DEVNULL if feed is not None else None,
                              stderr=None if tty else subprocess.PIPE)
    except OSError as exc:
        print(f"[uinput] 无法执行 sudo：{exc}", file=sys.stderr)
        return False
    if proc.returncode != 0:
        print(f"[uinput] 命令失败（退出码 {proc.returncode}）：{' '.join(cmd)}",
              file=sys.stderr)
        if proc.stderr:
            detail = proc.stderr.decode("utf-8", "replace").strip()
            if detail:
                print("  " + detail.replace("\n", "\n  "), file=sys.stderr)
        return False
    return True


def _sudo_write(path: str, content: str) -> bool:
    return _sudo(["tee", path], feed=(content.strip() + "\n").encode())


def _file_has(path: str, content: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip() == content.strip()
    except OSError:
        return False


def ensure_uinput(auto_fix: bool = True, quiet: bool = False) -> bool:
    """保证 /dev/uinput 当前用户可写；已经好的话一个 sudo 都不跑。"""
    if uinput_writable():
        return True
    if not auto_fix:
        return False

    def say(msg: str) -> None:
        if not quiet:
            print(msg, file=sys.stderr)

    say("[uinput] /dev/uinput 不可写，开始自动修复（终端里可能要输入 sudo 密码）……")
    done: list[str] = []

    if not uinput_module_loaded():
        if _sudo(["modprobe", "uinput"]):
            done.append("加载了 uinput 内核模块")
        else:
            say("[uinput] 模块没加载成功，后面的步骤大概率也不会生效。")

    if not _file_has(UINPUT_MODULE_CONF, "uinput"):
        if _sudo_write(UINPUT_MODULE_CONF, "uinput"):
            done.append(f"写了 {UINPUT_MODULE_CONF}（以后开机自动加载模块）")

    rule_installed = False
    if not _file_has(UINPUT_UDEV_PATH, UINPUT_UDEV_RULE):
        if _sudo_write(UINPUT_UDEV_PATH, UINPUT_UDEV_RULE):
            done.append(f"写了 {UINPUT_UDEV_PATH}")
            rule_installed = True

    if rule_installed:
        _sudo(["udevadm", "control", "--reload"])
    _sudo(["udevadm", "trigger", "--name-match=uinput", "--action=add"])

    for _ in range(30):        # udev 是异步的，等它把节点权限和 ACL 改好
        if uinput_writable():
            if done:
                say("[uinput] 修复完成：" + "；".join(done))
            return True
        time.sleep(0.1)

    # 兜底：直接给当前用户加 ACL。重启会丢，但上面已写好开机自加载，
    # 下次启动 udev 规则会正常生效。
    user = getpass.getuser()
    if shutil.which("setfacl") and _sudo(["setfacl", "-m", f"u:{user}:rw", UINPUT_DEV]):
        if uinput_writable():
            done.append(f"给 {user} 直接加了 ACL（临时，下次启动由 udev 规则接管）")
            say("[uinput] 修复完成：" + "；".join(done))
            return True

    say("[uinput] 自动修复没成功，请手动执行下面几条：")
    for line in uinput_manual_cmds():
        say("  " + line)
    return False

EV_SYN, EV_KEY, EV_REL = 0x00, 0x01, 0x02
SYN_REPORT = 0x00
REL_X, REL_Y = 0x00, 0x01

KEY_LEFTCTRL = 29
KEY_ENTER = 28

BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112

_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.ioctl.restype = ctypes.c_int


def _ioc(direction: int, nr: int, size: int) -> int:
    """x86_64 上的 _IOC 编码（dir: 0=none, 1=write）。"""
    return (direction << 30) | (size << 16) | (ord("U") << 8) | nr


UI_DEV_SETUP = _ioc(1, 3, 92)      # struct uinput_setup
UI_SET_EVBIT = _ioc(1, 100, 4)     # int（内核直接取参数值，不是指针）
UI_SET_KEYBIT = _ioc(1, 101, 4)
UI_SET_RELBIT = _ioc(1, 102, 4)    # 鼠标相对轴
UI_DEV_CREATE = _ioc(0, 1, 0)
UI_DEV_DESTROY = _ioc(0, 2, 0)


def _uioctl(fd: int, request: int, arg) -> None:
    if isinstance(arg, int):
        ret = _libc.ioctl(fd, ctypes.c_ulong(request), ctypes.c_ulong(arg))
    else:  # ctypes buffer，需要多写一位带回内核返回值
        ret = _libc.ioctl(fd, ctypes.c_ulong(request), arg)
    if ret < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


class UinputKeyboard:
    """内置虚拟键盘：创建一次、常驻，进程退出时销毁。"""

    def __init__(self, name: str = b"phone-paste-keyboard"):
        self._name = name
        self._fd: int | None = None
        self._lock = threading.Lock()

    # -- 可用性 -----------------------------------------------------------
    @staticmethod
    def available() -> bool:
        return uinput_writable()

    # -- 生命周期 ---------------------------------------------------------
    def _create(self) -> None:
        fd = os.open(UINPUT_DEV, os.O_WRONLY | os.O_NONBLOCK)
        try:
            setup = ctypes.create_string_buffer(
                struct.pack("HHHH80sI", 0x03, 0x1234, 0x5678, 0x0001,
                            self._name, 0), 92)
            _uioctl(fd, UI_DEV_SETUP, setup)
            _uioctl(fd, UI_SET_EVBIT, EV_KEY)
            for code in (KEY_LEFTCTRL, KEY_ENTER):
                _uioctl(fd, UI_SET_KEYBIT, code)
            _uioctl(fd, UI_DEV_CREATE, None)
        except OSError:
            os.close(fd)
            raise
        self._fd = fd
        time.sleep(0.15)  # 等 udev/合成器把新设备接进来

    def _ensure(self) -> bool:
        if self._fd is not None:
            return True
        if not self.available():
            return False
        try:
            self._create()
            return True
        except OSError as exc:
            print(f"[uinput] 创建设备失败：{exc}", file=sys.stderr)
            return False

    def close(self) -> None:
        if self._fd is None:
            return
        try:
            _uioctl(self._fd, UI_DEV_DESTROY, None)
        except OSError:
            pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None

    # -- 事件写入 ---------------------------------------------------------
    def _emit(self, etype: int, code: int, value: int) -> None:
        os.write(self._fd, struct.pack("llHHi", 0, 0, etype, code, value))

    def _key(self, code: int, value: int) -> None:
        self._emit(EV_KEY, code, value)
        self._emit(EV_SYN, SYN_REPORT, 0)

    def tap(self, code: int, gap: float = 0.03) -> bool:
        with self._lock:
            if not self._ensure():
                return False
            try:
                self._key(code, 1)
                time.sleep(gap)
                self._key(code, 0)
            except OSError:
                self.close()
                return False
        return True

class UinputMouse:
    """只用来点一下中键的虚拟鼠标（键盘设备不方便混装 BTN_*）。

    没有指针移动能力（不主动移光标）：中键粘贴是“在光标位置插入选区内容”，
    所以要求用户先把鼠标停在目标输入框上，我们只负责按下/松开中键。
    """

    def __init__(self, name: str = b"phone-paste-mouse"):
        self._name = name
        self._fd: int | None = None
        self._lock = threading.Lock()

    @staticmethod
    def available() -> bool:
        return uinput_writable()

    def _create(self) -> None:
        fd = os.open(UINPUT_DEV, os.O_WRONLY | os.O_NONBLOCK)
        try:
            setup = ctypes.create_string_buffer(
                struct.pack("HHHH80sI", 0x03, 0x1234, 0x5678, 0x0001,
                            self._name, 0), 92)
            _uioctl(fd, UI_DEV_SETUP, setup)
            _uioctl(fd, UI_SET_EVBIT, EV_KEY)
            _uioctl(fd, UI_SET_EVBIT, EV_REL)
            for code in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
                _uioctl(fd, UI_SET_KEYBIT, code)
            for axis in (REL_X, REL_Y):
                _uioctl(fd, UI_SET_RELBIT, axis)
            _uioctl(fd, UI_DEV_CREATE, None)
        except OSError:
            os.close(fd)
            raise
        self._fd = fd
        time.sleep(0.15)  # 等 udev/合成器把新设备接进来

    def _ensure(self) -> bool:
        if self._fd is not None:
            return True
        if not self.available():
            return False
        try:
            self._create()
            return True
        except OSError as exc:
            print(f"[uinput] 创建鼠标设备失败：{exc}", file=sys.stderr)
            return False

    def close(self) -> None:
        if self._fd is None:
            return
        try:
            _uioctl(self._fd, UI_DEV_DESTROY, None)
        except OSError:
            pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None

    def _emit(self, etype: int, code: int, value: int) -> None:
        os.write(self._fd, struct.pack("llHHi", 0, 0, etype, code, value))

    def click(self, code: int = BTN_MIDDLE, gap: float = 0.03) -> bool:
        with self._lock:
            if not self._ensure():
                return False
            try:
                self._emit(EV_KEY, code, 1)
                self._emit(EV_SYN, SYN_REPORT, 0)
                time.sleep(gap)
                self._emit(EV_KEY, code, 0)
                self._emit(EV_SYN, SYN_REPORT, 0)
            except OSError:
                self.close()
                return False
        return True


# ---------------------------------------------------------------------------
# 外部工具兜底（没有 /dev/uinput 权限时）
#
# 只保留 ydotool：它和内置实现同走 /dev/uinput，但 ydotoold 可以用 root 常驻，
# 因而在“当前用户对 /dev/uinput 无写权限”时仍可能可用。
#
# 已刻意不包含 wtype / xdotool：
#   - wtype 依赖 zwp_virtual_keyboard_manager_v1，Mutter 未实现该协议
#     （libmutter-51.so.0 里该接口名出现 0 次），GNOME Wayland 下永远无效；
#   - xdotool 走 XTEST，只能影响 XWayland 的 X11 客户端，Wayland 应用收不到。
# ---------------------------------------------------------------------------

EXTERNAL_ENTER = [
    ("ydotool", ["key", "28:1", "28:0"]),
]

# 中键：ydotool click 接收 BTN_* 码（0x112 = BTN_MIDDLE）
EXTERNAL_MIDDLE = [
    ("ydotool", ["click", "0x112"]),
]

# ---------------------------------------------------------------------------
# 会话 / 工具探测
# ---------------------------------------------------------------------------

def has_wayland() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY"))


def has_x11() -> bool:
    return bool(os.environ.get("DISPLAY"))


def session_env() -> list[tuple[str, str]]:
    env = []
    for k in ("WAYLAND_DISPLAY", "DISPLAY", "XDG_RUNTIME_DIR",
              "XDG_SESSION_TYPE", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS"):
        v = os.environ.get(k)
        if v:
            env.append((k, v))
    return env


def clipboard_read_candidates():
    if has_wayland() and not has_x11():
        return CLIPBOARD_READ_CANDIDATES[:1]
    return CLIPBOARD_READ_CANDIDATES


def primary_write_candidates():
    if has_wayland() and not has_x11():
        return PRIMARY_WRITE_CANDIDATES[:1]
    return PRIMARY_WRITE_CANDIDATES


# ---------------------------------------------------------------------------
# 剪贴板 / 按键执行
# ---------------------------------------------------------------------------

def _run_tool(bin_name, args, stdin_bytes=None, timeout=0.8, capture=False):
    if not shutil.which(bin_name):
        return None
    env = dict(os.environ)
    env.update(session_env())
    try:
        proc = subprocess.Popen(
            [bin_name, *args],
            stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        out, _ = proc.communicate(input=stdin_bytes, timeout=timeout)
        if proc.returncode == 0:
            return out if capture else b""
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except Exception:
            pass
    return None


def notify_desktop(title: str, message: str) -> None:
    """发送桌面通知（notify-send），失败不影响文件传输。"""
    _run_tool("notify-send", ["-a", "phone-paste", title, message], timeout=2.0)


def read_clipboard() -> str | None:
    for bin_name, args in clipboard_read_candidates():
        out = _run_tool(bin_name, args, timeout=0.5, capture=True)
        if out is not None:
            try:
                return out.decode("utf-8", errors="replace")
            except Exception:
                return None
    return None


def write_primary(text: str) -> bool:
    data = text.encode("utf-8")
    for bin_name, args in primary_write_candidates():
        if _run_tool(bin_name, args, stdin_bytes=data) is not None:
            print(f"[primary] 已写入选区 {len(text)} 字符 via {bin_name}")
            return True
    print("[primary] PRIMARY 选区写入失败", file=sys.stderr)
    return False


# ---------------------------------------------------------------------------
# 注入器
# ---------------------------------------------------------------------------

class Injector:
    """优先内置 uinput，其次外部工具。"""

    def __init__(self, keyboard: UinputKeyboard, mouse: UinputMouse | None = None):
        self.kb = keyboard
        self.mouse = mouse or UinputMouse()

    def backend(self) -> str:
        if self.mouse.available():
            return "uinput（内置虚拟鼠标，无需安装）"
        if shutil.which("ydotool"):
            return "外部工具 ydotool"
        return "无（只能手动中键粘贴）"

    def enter(self) -> bool:
        if self.kb.available() and self.kb.tap(KEY_ENTER):
            return True
        for bin_name, args in EXTERNAL_ENTER:
            if _run_tool(bin_name, args, timeout=0.6) is not None:
                return True
        return False

    def middle_click(self) -> bool:
        """在光标当前位置按下/松开中键（不移动指针）。"""
        if self.mouse.available() and self.mouse.click(BTN_MIDDLE):
            print("[paste] 已注入鼠标中键 via uinput")
            return True
        for bin_name, args in EXTERNAL_MIDDLE:
            if _run_tool(bin_name, args, timeout=0.8) is not None:
                print(f"[paste] 已注入鼠标中键 via {bin_name}")
                return True
        print("[paste] 鼠标中键注入失败", file=sys.stderr)
        return False

    def close(self) -> None:
        self.kb.close()
        self.mouse.close()


PASTE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 局域网地址 / 二维码
# ---------------------------------------------------------------------------

def lan_address() -> str | None:
    """获取本机在局域网的 IP（遍历非回环、非链路本地的 IPv4 地址）。"""
    try:
        out = subprocess.run(
            ["ip", "-4", "-o", "addr"], capture_output=True, check=True,
            timeout=3,
        ).stdout.decode()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            ip = parts[3].split("/")[0]
            if ip.startswith("127.") or ip.startswith("169.254."):
                continue
            return ip
    except (OSError, subprocess.CalledProcessError, FileNotFoundError):
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 1))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def ascii_qr(payload: str) -> str:
    """用纯 ASCII 画一个简易二维码。

    优先调用系统 `qrencode`；没有就退回 URL 文本。
    （安装：sudo dnf install qrencode）
    """
    if shutil.which("qrencode"):
        try:
            out = subprocess.run(
                ["qrencode", "-t", "ANSIUTF8", "-o", "-", payload],
                capture_output=True, check=True, timeout=3,
            )
            return out.stdout.decode("utf-8", errors="replace")
        except (subprocess.TimeoutExpired, OSError, subprocess.CalledProcessError):
            pass
    return f"（未安装 qrencode，直接用浏览器打开下面的地址）\n{payload}"


# ---------------------------------------------------------------------------
# 手机文件上传（保存到本机下载目录，不影响原有粘贴流程）
# ---------------------------------------------------------------------------

def download_dir() -> Path:
    """按 XDG / user-dirs 规则找下载目录；找不到就回退到 ~/Downloads。"""
    home = Path.home()
    env_dir = os.environ.get("XDG_DOWNLOAD_DIR")
    if env_dir:
        candidate = Path(env_dir.replace("$HOME", str(home))).expanduser()
    else:
        config = home / ".config" / "user-dirs.dirs"
        value = None
        if config.exists():
            try:
                for line in config.read_text(errors="replace").splitlines():
                    if line.startswith("XDG_DOWNLOAD_DIR="):
                        value = line.split("=", 1)[1].strip().strip('"')
                        break
            except OSError:
                value = None
        if value:
            candidate = Path(value.replace("$HOME", str(home)))
        elif (home / "下载").exists():
            candidate = home / "下载"
        else:
            candidate = home / "Downloads"

    candidate.mkdir(parents=True, exist_ok=True)
    return candidate.resolve()


def safe_upload_filename(raw_name: str) -> str | None:
    name = urllib.parse.unquote(raw_name or "")
    name = Path(name).name.strip()
    if not name or name in (".", ".."):
        return None
    return name


def unique_upload_path(directory: Path, name: str) -> Path:
    stem = Path(name).stem
    suffix = Path(name).suffix
    candidate = directory / name
    index = 1
    while candidate.exists():
        candidate = directory / f"{stem}-{index}{suffix}"
        index += 1
    return candidate


# ---------------------------------------------------------------------------
# 电脑剪贴板文件 → 手机下载（与上传链路平行，不影响原有粘贴）
# ---------------------------------------------------------------------------

def _resolve_share_line(line: str) -> Path | None:
    line = urllib.parse.unquote((line or "").strip())
    if not line or line.startswith("#"):
        return None
    if line.startswith(("http://", "https://", "mailto:")):
        return None
    if line.startswith("file://"):
        parsed = urllib.parse.urlparse(line)
        raw_path = urllib.parse.unquote(parsed.path)
    else:
        raw_path = line
    candidate = Path(raw_path).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.exists() else None


def _paths_from_uri_bytes(data: bytes | None) -> list[Path]:
    if not data:
        return []
    paths: list[Path] = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        path = _resolve_share_line(line)
        if path is not None:
            paths.append(path)
    return paths


def _uri_list_candidates():
    if has_wayland() and not has_x11():
        return URI_LIST_READ_CANDIDATES[:1]
    return URI_LIST_READ_CANDIDATES


def clipboard_share_files() -> list[Path]:
    """读取剪贴板里的 text/uri-list；Nautilus 复制文件时使用该格式。"""
    paths: list[Path] = []
    for bin_name, args in _uri_list_candidates():
        out = _run_tool(bin_name, args, timeout=0.5, capture=True)
        paths.extend(_paths_from_uri_bytes(out))
        if paths:
            break

    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def clipboard_snapshot() -> tuple[list[Path], str, str]:
    """手动获取当前剪贴板：优先识别文件 URI，其次普通文本。"""
    files = clipboard_share_files()
    if files:
        return files, "", "files"
    text = read_clipboard() or ""
    if text.strip():
        return [], text, "text"
    return [], "", "empty"


def human_size(size: int) -> str:
    units = ("B", "KiB", "MiB", "GiB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{size} B"
        value /= 1024


def build_share_zip(paths: list[Path], zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for index, path in enumerate(paths):
            arcname = f"{index + 1}-{path.name}"
            if path.is_dir():
                for root, _dirs, files in os.walk(path):
                    for name in files:
                        file_path = Path(root) / name
                        rel = file_path.relative_to(path)
                        zf.write(file_path, f"{arcname}/{rel}")
            else:
                zf.write(path, arcname)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>手机粘贴</title>
<style>
  :root { color-scheme: light dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 24px 18px;
    font-family: -apple-system, "Noto Sans CJK SC", system-ui, sans-serif;
    max-width: 560px; margin-inline: auto;
  }
  h1 { font-size: 18px; margin: 0 0 16px; }
  textarea {
    width: 100%; height: auto; min-height: auto; padding: 12px; line-height: 1.5;
    font-size: 16px; border: 1px solid #8886; border-radius: 12px;
    background: transparent; color: inherit; resize: vertical;
  }
  .row { display: flex; gap: 12px; margin-top: 14px; align-items: center; flex-wrap: wrap; }
  label { font-size: 14px; display: flex; gap: 8px; align-items: center; }
  button {
    flex: 1; padding: 14px; font-size: 17px; border: 0; border-radius: 12px;
    background: #3563e9; color: #fff; font-weight: 600;
  }
  button:active { opacity: .85; }
  button:disabled { opacity: .5; cursor: not-allowed; }
  .watch-divider { margin-top: 16px; border-top: 1px solid #8886; }
  .watch-note { margin: 10px 0; text-align: center; font-size: 13px; color: #888a; }
  progress { width: 100%; margin-top: 12px; }
  .status { margin-top: 14px; font-size: 14px; min-height: 20px; color: #4a9; }
  .status.err { color: #e5484d; }
  .status.warn { color: #d98324; }
</style>
</head>
<body>
  <textarea id="text" rows="6" placeholder="在这里输入要发送的文本……&#10;使用 primary 鼠标中键粘贴文本模式，避免污染 clipboard 剪贴板。AI 的 TUI 界面拦截鼠标，此时需先在电脑按下 shift 键，再点发送按钮。" autofocus></textarea>
  <div class="row">
    <label><input type="checkbox" id="enter"> 发送后回车</label>
    <label><input type="checkbox" id="clear" checked> 发送后清空</label>
  </div>
  <div class="row">
    <button id="send">粘贴到电脑</button>
  </div>
  <div class="row">
    <button id="upload">上传文件到电脑</button>
  </div>
  <div class="watch-divider"></div>
  <div class="watch-note">获取对面的 clipboard 剪贴板内容，根据内容下载文件或者复制文本。</div>
  <div class="row">
    <button id="download">获取对面的剪贴板</button>
  </div>
  <input type="file" id="file-input" multiple hidden>
  <progress id="progress" max="100" value="0" hidden></progress>
  <div class="status" id="status"></div>
<script>
  const TOKEN = __TOKEN__;
  const statusEl = document.getElementById('status');
  const textEl = document.getElementById('text');
  const enterEl = document.getElementById('enter');
  const clearEl = document.getElementById('clear');
  const sendBtn = document.getElementById('send');
  const uploadBtn = document.getElementById('upload');
  const downloadBtn = document.getElementById('download');
  const fileInput = document.getElementById('file-input');
  const progress = document.getElementById('progress');

  function setStatus(msg, cls) {
    statusEl.textContent = msg;
    statusEl.className = 'status' + (cls ? ' ' + cls : '');
  }

  async function send() {
    const text = textEl.value;
    if (!text) { setStatus('先输入文本', 'err'); return; }
    sendBtn.disabled = true;
    setStatus('发送中…');
    try {
      const r = await fetch('/paste?token=' + encodeURIComponent(TOKEN), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text, enter: enterEl.checked }),
      });
      const j = await r.json();
      if (j.ok && j.warning) {
        setStatus(j.warning, 'warn');
      } else if (j.ok) {
        setStatus('已粘贴到电脑 ✓');
      } else {
        setStatus('失败：' + (j.error || r.status), 'err');
      }
      if (j.ok && clearEl.checked) {
        textEl.value = '';
      }
    } catch (e) {
      setStatus('网络错误：' + e, 'err');
    } finally {
      sendBtn.disabled = false;
    }
  }

  function resetUpload() {
    uploadBtn.disabled = false;
    fileInput.disabled = false;
    uploadBtn.textContent = '上传文件到电脑';
    fileInput.value = '';
  }

  function uploadOne(file, onProgress) {
    return new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/upload?token=' + encodeURIComponent(TOKEN));
      xhr.setRequestHeader('X-Filename', encodeURIComponent(file.name));

      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable) onProgress(event.loaded);
      };

      xhr.onload = () => {
        let j = {};
        try { j = JSON.parse(xhr.responseText); } catch (e) {}
        if (xhr.status >= 200 && xhr.status < 300 && j.ok) {
          resolve({ ok: true, filename: j.filename });
        } else {
          resolve({ ok: false, error: j.error || String(xhr.status) });
        }
      };

      xhr.onerror = () => resolve({ ok: false, error: '网络错误' });
      xhr.send(file);
    });
  }

  async function uploadFiles(files) {
    uploadBtn.disabled = true;
    fileInput.disabled = true;
    progress.hidden = false;
    progress.value = 0;

    const totalBytes = files.reduce((sum, file) => sum + file.size, 0);
    let completedBytes = 0;
    const saved = [];
    const failed = [];

    for (let i = 0; i < files.length; i++) {
      const file = files[i];
      setStatus('正在上传第 ' + (i + 1) + '/' + files.length + ' 个：' + file.name);
      const result = await uploadOne(file, (loaded) => {
        const percent = totalBytes > 0
          ? Math.round((completedBytes + loaded) / totalBytes * 100)
          : Math.round((i + 1) / files.length * 100);
        progress.value = percent;
        uploadBtn.textContent = '上传中 ' + (i + 1) + '/' + files.length + '（' + percent + '%）';
      });
      completedBytes += file.size;
      progress.value = totalBytes > 0
        ? Math.round(completedBytes / totalBytes * 100)
        : Math.round((i + 1) / files.length * 100);
      if (result.ok) {
        saved.push(result.filename);
      } else {
        failed.push(file.name + '（' + result.error + '）');
      }
    }

    progress.hidden = true;
    progress.value = 0;
    resetUpload();

    if (!failed.length) {
      const detail = saved.length <= 3 ? '：' + saved.join('、') : '';
      setStatus('已上传 ' + saved.length + ' 个文件到下载目录' + detail + ' ✓');
    } else {
      setStatus('成功 ' + saved.length + ' 个，失败 ' + failed.length + ' 个：' + failed.join('；'), 'err');
    }
  }

  uploadBtn.addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', () => {
    const files = Array.from(fileInput.files || []);
    if (!files.length) return;
    const valid = files.filter(file => file.size > 0);
    const emptyCount = files.length - valid.length;
    if (!valid.length) {
      setStatus('所选文件均为空文件，未上传', 'err');
      fileInput.value = '';
      return;
    }
    uploadFiles(valid).then(() => {
      if (emptyCount) {
        setStatus(statusEl.textContent + '；另有 ' + emptyCount + ' 个空文件已跳过', 'warn');
      }
    });
  });

  async function fetchClipboard() {
    const oldText = downloadBtn.textContent;
    downloadBtn.disabled = true;
    downloadBtn.textContent = '获取中…';
    try {
      const r = await fetch('/clipboard?token=' + encodeURIComponent(TOKEN));
      const j = await r.json();
      if (!j.ok) {
        setStatus('获取失败：' + (j.error || r.status), 'err');
        return;
      }
      const kind = j.kind || 'empty';
      if (kind === 'text') {
        textEl.value = j.text || '';
        setStatus('已粘贴到输入栏 ✓');
        return;
      }
      if (kind === 'files') {
        const ids = (j.files || []).map(file => file.id);
        if (!ids.length) return;
        const token = encodeURIComponent(TOKEN);
        const url = ids.length === 1
          ? '/dl/' + ids[0] + '?token=' + token
          : '/dl.zip?ids=' + encodeURIComponent(ids.join(',')) + '&token=' + token;
        location.href = url;
        return;
      }
      setStatus('对面剪贴板为空', 'warn');
    } catch (e) {
      setStatus('网络错误：' + e, 'err');
    } finally {
      downloadBtn.disabled = false;
      downloadBtn.textContent = oldText;
    }
  }

  downloadBtn.addEventListener('click', fetchClipboard);

  sendBtn.addEventListener('click', send);
  textEl.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); send(); }
  });
</script>
</body>
</html>
"""


def render_page(token: str) -> bytes:
    page = PAGE.replace("__TOKEN__", json.dumps(token))
    return page.encode()


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "PhonePaste/2.0"

    def log_message(self, fmt, *args):  # 精简日志
        sys.stderr.write("[%s] %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8",
              extra_headers: dict[str, str] | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj: dict):
        self._send(code, json.dumps(obj).encode(),
                   "application/json; charset=utf-8")

    def _check_token(self) -> bool:
        qs = urllib.parse.urlparse(self.path).query
        token = urllib.parse.parse_qs(qs).get("token", [""])[0]
        return token == self.server.access_token

    def do_GET(self):
        if not self._check_token():
            return self._json(403, {"ok": False, "error": "token 无效"})
        parsed = urllib.parse.urlparse(self.path)
        segments = [segment for segment in parsed.path.split("/") if segment]

        if not segments or segments[0] in ("index.html",):
            page = render_page(self.server.access_token)
            return self._send(200, page, "text/html; charset=utf-8")
        if segments[0] == "clipboard" and len(segments) == 1:
            return self._clipboard_snapshot()
        if segments[0] == "dl" and len(segments) == 2:
            return self._serve_share_file(segments[1])
        if segments[0] == "dl.zip" and len(segments) == 1:
            return self._serve_share_zip()
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if not self._check_token():
            return self._json(403, {"ok": False, "error": "token 无效"})
        path = urllib.parse.urlparse(self.path).path
        if path == "/upload":
            return self._handle_upload()
        if path != "/paste":
            return self._json(404, {"ok": False, "error": "not found"})

        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return self._json(400, {"ok": False, "error": "JSON 解析失败"})

        text = str(payload.get("text", ""))
        enter_after = bool(payload.get("enter", False))
        if not text:
            return self._json(400, {"ok": False, "error": "文本为空"})
        if len(text) > MAX_TEXT_CHARS:
            return self._json(400, {"ok": False,
                                    "error": f"文本过长（上限 {MAX_TEXT_CHARS} 字符）"})

        injector = self.server.injector
        with PASTE_LOCK:
            # PRIMARY 通道：只写选区，不碰 Clipboard，也不做还原
            if not write_primary(text):
                return self._json(500, {"ok": False,
                                        "error": "写 PRIMARY 选区失败"})
            time.sleep(0.15)  # 等选区所有者就位
            if not injector.middle_click():
                return self._json(200, {
                    "ok": True,
                    "warning": "文本已写入 PRIMARY 选区，但无法自动点中键，"
                               "请在目标框内手动按中键粘贴",
                })
            if enter_after:
                time.sleep(0.06)
                injector.enter()

        self._json(200, {"ok": True})

    def _current_files(self) -> list[Path]:
        return clipboard_snapshot()[0]

    def _clipboard_snapshot(self):
        files, text, kind = clipboard_snapshot()
        payload: list[dict] = []
        for index, path in enumerate(files):
            try:
                size = path.stat().st_size
                size_text = human_size(size)
            except OSError:
                size = None
                size_text = "未知"
            payload.append({
                "id": index,
                "name": path.name,
                "size": size,
                "size_text": size_text,
                "dir": path.is_dir(),
            })
        self._json(200, {
            "ok": True,
            "kind": kind,
            "files": payload,
            "count": len(payload),
            "text": text,
        })

    def _selected_share_paths(self) -> list[Path] | tuple[int, dict]:
        files = self._current_files()
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        ids_token = query.get("ids", [""])[0]

        if not ids_token:
            return files

        selected: list[Path] = []
        for token in ids_token.split(","):
            if not token.isdigit():
                return 400, {"ok": False, "error": "无效的文件编号"}
            index = int(token)
            if not 0 <= index < len(files):
                return 404, {"ok": False, "error": "文件编号不存在"}
            selected.append(files[index])
        return selected

    def _serve_share_file(self, index_text: str):
        files = self._current_files()
        if not index_text.isdigit():
            return self._json(400, {"ok": False, "error": "无效的文件编号"})
        index = int(index_text)
        if not 0 <= index < len(files):
            return self._json(404, {"ok": False, "error": "文件编号不存在"})
        path = files[index]
        if not path.exists():
            return self._json(404, {"ok": False, "error": "文件已不存在"})
        if path.is_dir():
            return self._json(400, {"ok": False, "error": "目录请使用 ZIP 打包下载"})

        ctype, _encoding = mimetypes.guess_type(path.name)
        ctype = ctype or "application/octet-stream"
        quoted_name = urllib.parse.quote(path.name, safe="")
        headers = {
            "Content-Disposition": f"attachment; filename*=UTF-8''{quoted_name}",
        }
        try:
            size = path.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", headers["Content-Disposition"])
            self.end_headers()
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            notify_desktop("手机下载完成", f"{path.name}（{human_size(size)}）")
        except OSError as exc:
            return self._json(500, {"ok": False, "error": f"读取失败：{exc}"})

    def _serve_share_zip(self):
        selected = self._selected_share_paths()
        if isinstance(selected, tuple):
            return self._json(selected[0], selected[1])
        if not selected:
            return self._json(404, {"ok": False, "error": "没有可下载的文件"})

        with tempfile.TemporaryDirectory(prefix="phone-share-") as tmp:
            zip_path = Path(tmp) / "files.zip"
            try:
                build_share_zip(selected, zip_path)
                body = zip_path.read_bytes()
            except OSError as exc:
                return self._json(500, {"ok": False, "error": f"打包失败：{exc}"})
            quoted_name = urllib.parse.quote("files.zip", safe="")
            headers = {
                "Content-Disposition": f"attachment; filename*=UTF-8''{quoted_name}",
            }
            self._send(200, body, "application/zip", headers)
            notify_desktop("手机下载完成",
                           f"{len(selected)} 个文件打包为 files.zip（{human_size(len(body))}）")

    def _handle_upload(self):
        name = safe_upload_filename(self.headers.get("X-Filename", ""))
        if not name:
            return self._json(400, {"ok": False, "error": "缺少有效文件名"})

        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return self._json(400, {"ok": False, "error": "文件为空"})

        try:
            directory = download_dir()
            target = unique_upload_path(directory, name)
            remaining = length
            with open(target, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            if remaining != 0:
                target.unlink(missing_ok=True)
                return self._json(400, {"ok": False, "error": "上传数据不完整"})
        except OSError as exc:
            return self._json(500, {"ok": False, "error": f"保存失败：{exc}"})

        print(f"[upload] 已保存 {target.name}（{length} 字节）到 {target.parent}")
        notify_desktop("手机文件已上传",
                       f"{target.name}（{human_size(length)}）\n保存到 {target.parent}")
        self._json(200, {"ok": True, "filename": target.name,
                         "directory": str(target.parent)})


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="手机浏览器 → 本机剪贴板粘贴工具")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0")
    ap.add_argument("--selftest", action="store_true",
                    help="自检：创建虚拟键盘并只点一下 Ctrl（不会输入任何内容）")
    ap.add_argument("--no-fix", action="store_true",
                    help="不自动用 sudo 修复 /dev/uinput，只检测并提示")
    ap.add_argument("--print-udev", action="store_true",
                    help="打印 uinput 的 udev 规则和手动修复命令后退出")
    args = ap.parse_args()

    if args.print_udev:
        print("# udev 规则（写入 " + UINPUT_UDEV_PATH + "）")
        print(UINPUT_UDEV_RULE)
        print()
        print("# 手动修复：一条条执行，可重复执行")
        for line in uinput_manual_cmds():
            print(line)
        return 0

    # 自检 + 按需修复：正常时零 sudo、零打扰；坏了才要一次密码。
    ensure_uinput(auto_fix=not args.no_fix)

    keyboard = UinputKeyboard()
    injector = Injector(keyboard)

    if not uinput_writable():
        print("!" * 56, file=sys.stderr)
        print(" /dev/uinput 当前用户不可写，内置虚拟键盘无法使用，", file=sys.stderr)
        print(" 剪贴板仍会写入，只能手动粘贴。手动修复：", file=sys.stderr)
        for line in uinput_manual_cmds():
            print("   " + line, file=sys.stderr)
        print("!" * 56, file=sys.stderr)

    if args.selftest:
        print(f"uinput 模块：{'已加载' if uinput_module_loaded() else '未加载'}")
        print(f"/dev/uinput 可写：{uinput_writable()}")
        print("注入后端：", injector.backend())
        ok = keyboard.tap(KEY_LEFTCTRL)
        print("创建虚拟键盘并注入 Ctrl 单点：", "成功" if ok else "失败")
        # 只创建鼠标设备证实 BTN_MIDDLE 可用，不真的点击
        mouse_ok = injector.mouse._ensure()
        print("创建虚拟鼠标（BTN_MIDDLE，未点击）：", "成功" if mouse_ok else "失败")
        injector.close()
        return 0 if ok and mouse_ok else 1

    token = binascii.hexlify(os.urandom(TOKEN_BYTES)).decode()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    server.access_token = token
    server.injector = injector

    ip = lan_address() or "127.0.0.1"
    url = f"http://{ip}:{args.port}/?token={token}"

    print("=" * 56)
    print(" 手机粘贴服务已启动")
    print(" 会话：Wayland=%s  X11=%s" % (has_wayland(), has_x11()))
    print(" PRIMARY 工具：", [b for b, _ in primary_write_candidates()
                            if shutil.which(b)] or "未找到")
    print(" 剪贴板文字工具：", [b for b, _ in clipboard_read_candidates()
                            if shutil.which(b)] or "未找到")
    print(" 按键注入：", injector.backend())
    print("-" * 56)
    print(" 手机浏览器打开：")
    print(" ", url)
    print("-" * 56)
    print(ascii_qr(url))
    print("=" * 56)
    print(" 按 Ctrl+C 退出")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        server.server_close()
        injector.close()


if __name__ == "__main__":
    sys.exit(main())
#（注：内容由AI生成）
