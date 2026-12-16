"""原生信息框（跨平台）。

Windows：纯 ctypes MessageBoxW（PyInstaller 安全，无第三方依赖）。
macOS：osascript（系统自带，外部进程弹窗）。
  ⚠️ 不要用 tkinter：壳进程里已有 pywebview 的 NSApplication，tk.Tk()
  会在同进程再起一个 Tcl/NSApplication，AppKit 直接 SIGILL 崩掉主线程
  （2026-10-16 真机「关于」弹窗崩溃）。osascript 是独立进程，零干扰。

图标常量沿用 Win32 定义：
  MB_ICONINFORMATION = 0x40      MB_OK = 0x0
  MB_ICONWARNING     = 0x30      MB_OKCANCEL = 0x1
返回值对齐 Win32 按钮ID：1=IDOK，2=IDCANCEL。
"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys

log = logging.getLogger("dt.dialogs")


def _mac_message_box(title: str, text: str, icon: int, *, timeout_ms: int = 0) -> int:
    """macOS 信息框：osascript display dialog（独立进程，不动本进程 AppKit）。

    返回值对齐 Win32：1=IDOK，2=IDCANCEL。``timeout_ms > 0`` 时加
    ``giving up after``（超时 osascript 返回 1，与点 OK 一致）。
    """
    is_okcancel = bool(icon & 0x01)  # MB_OKCANCEL
    give_up = ""
    if timeout_ms > 0:
        give_up = f" giving up after {max(1, int((timeout_ms + 999) // 1000))}"

    esc_title = title.replace("\\", "\\\\").replace('"', '\\"')
    esc_text = text.replace("\\", "\\\\").replace('"', '\\"')
    if is_okcancel:
        script = (
            f'display dialog "{esc_text}" with title "{esc_title}" '
            f'buttons {{"Cancel", "OK"}} default button "OK" '
            f'cancel button "Cancel"{give_up}'
        )
        try:
            res = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, timeout=60, check=False,
            )
            return 1 if res.returncode == 0 else 2
        except Exception:  # noqa: BLE001
            log.exception("message box (osascript) failed")
            return 0
    script = (
        f'display dialog "{esc_text}" with title "{esc_title}" '
        f'buttons {{"OK"}} default button "OK"{give_up}'
    )
    try:
        subprocess.run(
            ["osascript", "-e", script],
            timeout=60, check=False,
        )
    except Exception:  # noqa: BLE001
        log.warning("message box fallback failed; printing to stderr")
        print(f"{title}: {text}", file=__import__("sys").stderr, flush=True)
    return 1


def message_box(title: str, text: str, icon: int = 0x40, *, timeout_ms: int = 0) -> int:
    """弹一个模态信息框；owner=None（无父窗口）。返回用户点击的按钮 ID。

    Windows：MessageBoxW；macOS：osascript。返回值对齐 Win32（1=OK,2=CANCEL）。
    ``timeout_ms > 0`` 时到点自动关闭（配对码倒计时到期自动消失，Windows 走
    ``MessageBoxTimeoutW``，macOS 走 ``giving up after``）。
    """
    if os.name == "nt":
        try:
            if timeout_ms > 0:
                func = getattr(ctypes.windll.user32, "MessageBoxTimeoutW", None)
                if func is not None:
                    return func(0, text, title, icon, 0, int(timeout_ms))
            return ctypes.windll.user32.MessageBoxW(0, text, title, icon)
        except Exception as exc:  # noqa: BLE001
            log.exception("message box failed: %s", exc)
            return 0
    return _mac_message_box(title, text, icon, timeout_ms=timeout_ms)


def confirm(title: str, text: str, warning: bool = False) -> bool:
    """是/否二选一确认框：返回 True 表示用户点了「确定」。

    页面里的二次确认（删除对话等）走这里，替掉 WebView2 自带的
    「127.0.0.1:3782 显示」提示框——那是宿主浏览器 chrome，既没品牌也不
    符合桌面端观感。

    默认**不带图标**（MB_OKCANCEL 纯按钮，观感最轻，删除类确认就是这种）；
    warning=True 才加 MB_ICONWARNING（黄色三角），留给「退出登录」这类
    需要更强提示的动作。
    """
    icon = 0x01 | (0x30 if warning else 0x00)  # MB_OKCANCEL [| MB_ICONWARNING]
    return message_box(title, text, icon) == 1


# --------------------------------------------------------------------------- #
# 目录选择框（托盘「可访问目录… → 添加目录…」用）
# --------------------------------------------------------------------------- #
def _win_choose_folder(title: str) -> str | None:
    """Windows 原生目录选择框（SHBrowseForFolderW，纯 ctypes，无 tkinter）。

    调用线程没有消息循环也可以（对话框内部自带模态循环）；显式
    CoInitializeEx(STA)，避免 pythonnet/后台线程上 COM 套间不对导致对话框不出来。
    """
    import ctypes
    from ctypes import wintypes

    class BROWSEINFOW(ctypes.Structure):
        _fields_ = [
            ("hwndOwner", wintypes.HWND),
            ("pidlRoot", ctypes.c_void_p),
            ("pszDisplayName", wintypes.LPWSTR),
            ("lpszTitle", wintypes.LPCWSTR),
            ("ulFlags", wintypes.UINT),
            ("lpfn", ctypes.c_void_p),
            ("lParam", wintypes.LPARAM),
            ("iImage", ctypes.c_int),
        ]

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    try:
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        initialized = hr in (0, 1)  # S_OK / S_FALSE
    except Exception:  # noqa: BLE001
        initialized = False
    try:
        display = ctypes.create_unicode_buffer(260)
        info = BROWSEINFOW()
        info.hwndOwner = None
        info.pidlRoot = None
        info.pszDisplayName = ctypes.cast(display, wintypes.LPWSTR)
        info.lpszTitle = title
        # BIF_RETURNONLYFSDIRS | BIF_EDITBOX | BIF_NEWDIALOGSTYLE
        info.ulFlags = 0x0001 | 0x0010 | 0x0040
        shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
        shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(info))
        if not pidl:
            return None  # 用户取消
        try:
            path_buf = ctypes.create_unicode_buffer(260)
            shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
            shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
            if shell32.SHGetPathFromIDListW(ctypes.c_void_p(pidl), path_buf):
                return path_buf.value or None
            return None
        finally:
            try:
                ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
                ole32.CoTaskMemFree(ctypes.c_void_p(pidl))
            except Exception:  # noqa: BLE001
                pass
    finally:
        if initialized:
            try:
                ole32.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass


def _mac_choose_folder(title: str) -> str | None:
    """macOS 目录选择：osascript ``choose folder``（独立进程，不碰本进程 AppKit）。"""
    esc = title.replace("\\", "\\\\").replace('"', '\\"')
    script = (
        f'POSIX path of (choose folder with prompt "{esc}")'
    )
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, timeout=300, check=False,
        )
    except Exception:  # noqa: BLE001
        log.exception("choose folder (osascript) failed")
        return None
    if res.returncode != 0:
        return None  # 用户取消
    text = res.stdout.decode("utf-8", "replace").strip()
    if not text:
        return None
    return text.rstrip("/") or "/"


def choose_folder(title: str = "选择目录") -> str | None:
    """弹系统目录选择框，返回所选目录绝对路径；取消/失败返回 ``None``。

    ⚠️ 阻塞调用：托盘菜单回调里务必放到后台线程（见 ``tray.py``），别卡住托盘消息循环。
    """
    if os.name == "nt":
        try:
            return _win_choose_folder(title)
        except Exception:  # noqa: BLE001
            log.exception("choose folder failed")
            return None
    if sys.platform == "darwin":
        return _mac_choose_folder(title)
    return None

