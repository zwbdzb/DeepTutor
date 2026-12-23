"""系统托盘（Windows 通知区域 / macOS 菜单栏）。

两端共用一套实现：pystray 在 macOS 上自带 AppKit 后端（NSStatusBar），
``run_detached()`` 正是为「寄生在别人的主循环里」设计的——pywebview 已经
跑着 NSApplication 的主循环，这里只要把图标挂上去即可，不需要自己碰
NSStatusBar / NSMenu，macOS 也就没有单独的托盘代码要维护。

行为（两端一致）：

* 关闭窗口 = 收进托盘，进程和 DeepTutor 后端继续在后台跑；
* 托盘「退出」（或文件菜单退出 / Cmd+Q）= **真正退出**：销毁窗口 ->
  events.closed -> 停掉 deeptutor start 整棵进程树；
* 托盘「打开」/ 点图标 = 重新显示窗口；
* 再次启动客户端 = 把已收起的窗口叫回来；
* 托盘起不来时不进入「隐藏」状态——关窗退化为旧行为（直接退出），
  免得把窗口藏进一个没有图标的黑洞。

平台钩子统一在 ``on_window_ready()`` 里装（等 ``events.shown``，即
pywebview 建完原生窗口之后），早了会白装或摸到空句柄：

* macOS：替换 app delegate 接管 Cmd+Q（走正常退出链）与 Dock 唤回。
  pywebview 建窗口时才装自己的 delegate（cocoa.py
  ``BrowserView.app.setDelegate_``），在其之前 setDelegate_ 会被覆盖。
* Windows：关机/注销/Restart Manager 触发的关窗（CloseReason 非
  UserClosing）不收托盘，直接放行退出链——否则系统报「应用阻止关机」，
  被 RM 强杀时后端进程树无人清理、残留占端口。
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import sys
import threading

from desktop import APP_NAME
from desktop.runtime import APP_DIR, EXE_DIR

log = logging.getLogger("dt.tray")


def _menu_label(path: str, limit: int = 48) -> str:
    """托盘菜单里的目录名：太长时保留尾部（盘符/父目录 + 末段最有辨识度）。"""
    text = str(path)
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):]

# macOS：第二个实例要求托盘把窗口叫回来的分布式通知名（发送端见
# single_instance._ask_tray_to_show）。
SHOW_NOTIFICATION = "com.thinkbuddy.desktop.show-window"


def _harden_pystray_win32() -> None:
    """修正 pystray win32 后端的两个缺陷（只影响本进程的托盘线程）。

    背景（2026-12-21 实测，150% 缩放下"托盘菜单能弹出但点什么都没反应"）：

    1. **托盘窗口 DPI 上下文不一致**。右键菜单由 ``TrackPopupMenuEx`` 弹出，
       owner 窗口是 pystray 偷偷建的隐藏窗口 ``_menu_hwnd``。若该窗口的 DPI
       上下文与显示器/菜单窗口不一致（实测打包版里 ``_menu_hwnd`` 是 96 DPI
       unaware，菜单窗口是 144），系统按 owner 的坐标体系做命中测试，鼠标永远
       "点不到"菜单项：悬停不展开子菜单、点击只关菜单不触发回调。受控实验
       （system-aware 进程里第二个窗口用 unaware 上下文创建）稳定复现。
       修复：每次创建托盘窗口前都显式设置 ``PER_MONITOR_AWARE_V2``，保证图标
       窗口与菜单 owner 窗口处于同一上下文（跟随所在显示器 DPI）。

    2. **后台线程 ``update_menu()`` 会 ``DestroyMenu`` 正在显示的菜单**。
       实测菜单显示期间被后台线程重建后，菜单窗口还在但项数变 0，同样表现
       为点不动。修复：所有菜单重建都投递到托盘线程执行；菜单弹出期间
       （``TrackPopupMenuEx`` 阻塞期间）延迟到菜单关闭后再重建。

    旧系统没有 ``SetThreadDpiAwarenessContext`` 时只做第 2 条（旧系统没有
    每显示器 DPI，不存在第 1 条问题）。
    """
    import ctypes

    import pystray._win32 as w32

    if getattr(w32, "_dt_hardened", False):
        return
    if not all(
        callable(getattr(w32.Icon, name, None))
        for name in ("_run", "_create_window", "_update_menu", "_on_notify")
    ):
        # 未知 pystray 版本：不碰内部实现，保持原行为
        return

    u32 = ctypes.windll.user32
    set_thread_ctx = getattr(u32, "SetThreadDpiAwarenessContext", None)
    PMV2 = ctypes.c_void_p(-4 & 0xFFFFFFFFFFFFFFFF)  # PER_MONITOR_AWARE_V2

    def _force_pmv2() -> None:
        if set_thread_ctx is None:
            return
        try:
            set_thread_ctx.argtypes = [ctypes.c_void_p]
            set_thread_ctx.restype = ctypes.c_void_p
            set_thread_ctx(PMV2)
        except Exception:  # noqa: BLE001  失败保持原上下文，不影响启动
            pass

    _pwin32 = w32.win32
    WM_DT_REFRESH_MENU = 0x8000 + 0x51  # 私有消息：请托盘线程重建菜单

    orig_run = w32.Icon._run
    orig_create_window = w32.Icon._create_window
    orig_update_menu = w32.Icon._update_menu
    orig_on_notify = w32.Icon._on_notify

    def _apply_update(icon) -> None:
        if getattr(icon, "_dt_menu_open", False):
            icon._dt_update_pending = True
            return
        orig_update_menu(icon)

    def _run(self):
        # 托盘线程初始化：记录线程归属、登记私有刷新消息
        self._dt_tray_thread = threading.current_thread()
        self._dt_menu_open = False
        self._dt_update_pending = False

        def _on_refresh_request(wparam, lparam):
            _apply_update(self)
            return 0

        self._message_handlers[WM_DT_REFRESH_MENU] = _on_refresh_request
        return orig_run(self)

    def _create_window(self, atom):
        # 每次建窗口前强制 PMv2：图标窗口与菜单 owner 窗口必须同上下文
        _force_pmv2()
        return orig_create_window(self, atom)

    def _update_menu(self):
        tray_thread = getattr(self, "_dt_tray_thread", None)
        if tray_thread is None or threading.current_thread() is tray_thread:
            _apply_update(self)
            return
        # 其它线程（后台刷新等）只投递请求，由托盘线程在安全时机重建
        hwnd = getattr(self, "_hwnd", None)
        if not hwnd or not _pwin32.PostMessage(hwnd, WM_DT_REFRESH_MENU, 0, 0):
            _apply_update(self)

    def _on_notify(self, wparam, lparam):
        if lparam != _pwin32.WM_RBUTTONUP:
            return orig_on_notify(self, wparam, lparam)
        self._dt_menu_open = True
        try:
            return orig_on_notify(self, wparam, lparam)
        finally:
            self._dt_menu_open = False
            if getattr(self, "_dt_update_pending", False):
                self._dt_update_pending = False
                try:
                    orig_update_menu(self)
                except Exception:  # noqa: BLE001  更新失败不影响托盘
                    self._log.debug("菜单延迟重建失败（忽略）", exc_info=True)

    w32.Icon._run = _run
    w32.Icon._create_window = _create_window
    w32.Icon._update_menu = _update_menu
    w32.Icon._on_notify = _on_notify
    w32._dt_hardened = True


if sys.platform == "darwin":
    import AppKit
    import Foundation

    class TrayAppDelegate(AppKit.NSObject):
        """托盘用的 NSApplication delegate（替换 pywebview 的）。

        pyobjc 在类定义时就注册 ObjC 类，模块级定义一次即可；回调通过
        实例属性 ``_tray`` 指回 SystemTray。
        """

        def applicationShouldTerminate_(self, app):  # noqa: N802
            # Cmd+Q / 应用菜单「退出」：取消 AppKit 的硬退，改成下一轮跑
            # 正常退出链：销毁窗口 -> closed -> 停后端进程树。
            from PyObjCTools import AppHelper

            AppHelper.callAfter(self._tray.quit)
            return Foundation.NO

        def applicationShouldHandleReopen_hasVisibleWindows_(  # noqa: N802
            self, app, has_visible_windows
        ):
            # 点 Dock 图标 / LaunchServices 再次打开时唤回窗口；pywebview 不实现。
            self._tray.show()
            return Foundation.YES

        def applicationSupportsSecureRestorableState_(self, app):  # noqa: N802
            return Foundation.YES


class SystemTray:
    """托盘门面：Windows 通知区域 / macOS 菜单栏，统一走 pystray。"""

    def __init__(self, window, on_quit: Callable[[], None]) -> None:
        self._window = window
        self._on_quit = on_quit
        self._icon = None            # pystray.Icon
        self._exiting = False
        self._stop_event = threading.Event()  # 退出信号（刷新线程等复用）
        self._mac_delegate = None    # TrayAppDelegate 实例（防释放）
        self._mac_observer = None    # (notification center, token)
        self._win_hook = None        # (form, FormClosing handler)

    # -- lifecycle ------------------------------------------------------- #
    def start(self) -> None:
        # macOS 上 pystray 会直接操作 NSStatusBar，必须在主线程建图标：
        # main() 里是在 webview.start() 之前调用，正好是主线程。
        try:
            from PIL import Image
            import pystray

            if sys.platform == "win32":
                _harden_pystray_win32()

            # 优先从 EXE_DIR/assets/（Inno 安装器维护的稳定路径，升级时最可靠）
            # 读图标；fallback 到 APP_DIR（PyInstaller onefile 临时解压目录）。
            # 背景：升级安装时 exe 可能被杀软/文件锁阻塞覆盖，但 assets 目录
            # 下的普通 png/ico 总能成功覆盖；若只从 APP_DIR 读就会拿到旧 exe
            # 内嵌的旧图标，托盘显示旧图而任务栏（PE 资源 + 快捷方式）显示新图。
            icon_path = (EXE_DIR / "assets" / "icon.png")
            if not icon_path.exists():
                icon_path = APP_DIR / "assets" / "icon.png"
                log.debug("tray icon: fallback to APP_DIR (%s)", icon_path)
            with Image.open(icon_path) as image:
                icon_image = image.convert("RGBA")
            self._icon = pystray.Icon(
                "ThinkBuddy",
                icon_image,
                APP_NAME,
                menu=pystray.Menu(
                    pystray.MenuItem("打开", self._on_open, default=True),
                    pystray.Menu.SEPARATOR,
                    # M3：文件隧道可访问目录（动态子菜单：勾选态每次打开时现读配置）
                    # 手机遥控管理已迁到 设置 → 个人 → 手机遥控（v2 起为「允许移动设备远程连接」开关）
                    pystray.MenuItem("可访问目录…", pystray.Menu(self._roots_menu)),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("退出", self.quit),
                ),
            )
            # 两端都是「寄生」到宿主主循环：macOS 是 pywebview 的
            # NSApplication，Windows 是自带的 win32 消息循环。
            self._icon.run_detached(self._setup)
        except Exception:  # noqa: BLE001
            log.exception("system tray unavailable; closing the window will exit")
            self.stop()

    def on_window_ready(self) -> None:
        """pywebview 建完原生窗口后安装平台钩子（见模块 docstring）。"""
        self._window.events.shown.wait(10)
        if sys.platform == "darwin":
            self._install_mac_hooks()
        elif sys.platform == "win32":
            self._install_windows_hooks()

    def _setup(self, icon) -> None:
        try:
            if not self._exiting:
                icon.visible = True
        except Exception:  # noqa: BLE001
            log.exception("could not show system tray icon")

    def _on_open(self, icon=None, item=None) -> None:
        """托盘「打开」：显示窗口，并顺带机会性拉起已停止的遥控 worker。"""
        self.show()
        try:
            from desktop import relay as relay_agent

            relay_agent.ensure_worker()
        except Exception as exc:  # noqa: BLE001  机会性检查，失败不影响打开窗口
            log.warning("托盘打开时检查遥控通道失败：%s: %s", type(exc).__name__, exc)

    # -- window events --------------------------------------------------- #
    def _can_restore(self) -> bool:
        """托盘当前是否真能把窗口叫回来（决定关窗是隐藏还是退出）。"""
        return self._icon is not None and self._icon.visible

    def on_closing(self) -> bool:
        if self._exiting or not self._can_restore():
            return True
        try:
            self._window.hide()
            return False
        except Exception:  # noqa: BLE001
            log.exception("could not hide window; allowing close")
            return True

    def show(self) -> None:
        if self._exiting:
            return
        try:
            self._window.show()
            self._window.restore()
        except Exception:  # noqa: BLE001
            log.exception("could not restore window from tray")

    def allow_exit(self) -> None:
        self._exiting = True

    def quit(self) -> None:
        self._stop_event.set()
        self.allow_exit()
        self._on_quit()

    def stop(self) -> None:
        self._stop_event.set()
        self.allow_exit()
        icon, self._icon = self._icon, None
        observer, self._mac_observer = self._mac_observer, None
        self._mac_delegate = None
        win_hook, self._win_hook = self._win_hook, None
        if observer is not None:
            try:
                observer[0].removeObserver_(observer[1])
            except Exception:  # noqa: BLE001
                log.exception("could not remove macOS activation observer")
        if win_hook is not None:
            try:
                win_hook[0].FormClosing -= win_hook[1]
            except Exception:  # noqa: BLE001
                log.exception("could not remove windows session-close hook")
        if icon is not None:
            try:
                icon.visible = False
                # pystray 的 darwin stop() 会调 NSApp.stop_()（它假设自己拥有
                # 主循环）。这里的主循环归 pywebview，退不退出由关窗链决定。
                if sys.platform != "darwin":
                    icon.stop()
            except Exception:  # noqa: BLE001
                log.exception("could not stop system tray")

    def _refresh_menu(self) -> None:
        """配置写入后立刻重建托盘菜单，让「可访问目录…」子菜单与勾选态生效。

        pystray 的 win32 后端把菜单（含动态子菜单展开后的条目和 ``checked`` 态）
        缓存在 HMENU 里，只有 ``update_menu()`` 才会重建；不调它的话，添加/勾选
        完目录后要等菜单因别的原因重建才看得到变化。Windows 上该方法已由
        ``_harden_pystray_win32`` 加固：后台线程调用会投递到托盘线程执行，
        菜单弹出期间则延迟到菜单关闭后重建，不会打断当前菜单。
        """
        icon = self._icon
        if icon is None:
            return
        try:
            icon.update_menu()
        except Exception:  # noqa: BLE001 刷新失败不影响配置生效，下次重建兜底
            log.exception("刷新托盘菜单失败")

    # -- 手机遥控：M3 可访问目录 ------------------------------------------ #
    def _roots_menu(self):
        """「可访问目录…」子菜单（生成器，pystray 每次展开时调用）。"""
        import pystray
        from desktop import relay as relay_agent

        store = relay_agent.root_store()
        if store.env_override():
            yield pystray.MenuItem(
                "由环境变量 RELAY_ALLOWED_ROOTS 接管", None, enabled=False
            )
            for path in relay_agent.allowed_roots():
                yield pystray.MenuItem(_menu_label(path), None, checked=lambda _item: True)
            return

        entries = store.known()
        for path, _enabled in entries:
            yield pystray.MenuItem(
                _menu_label(path),
                self._make_root_toggle(path),
                checked=self._make_root_checked(path),
            )
        if entries:
            yield pystray.Menu.SEPARATOR
        yield pystray.MenuItem("添加目录…", self._add_root)

    def _make_root_toggle(self, path: str) -> Callable:
        def _toggle(icon=None, item=None) -> None:
            self._toggle_root(path)

        return _toggle

    def _make_root_checked(self, path: str) -> Callable:
        def _checked(item=None) -> bool:
            from desktop import relay as relay_agent

            try:
                return relay_agent.root_store().is_enabled(path)
            except Exception:  # noqa: BLE001
                return False

        return _checked

    def _toggle_root(self, path: str) -> None:
        """勾选/取消勾选：写回 relay_config.json（不删条目），立即生效。"""
        from desktop import relay as relay_agent

        store = relay_agent.root_store()
        if store.env_override():
            log.info("可访问目录由环境变量接管，托盘勾选不改盘：%s", path)
            return
        try:
            new_state = not store.is_enabled(path)
            store.set_enabled(path, new_state)
        except Exception:  # noqa: BLE001
            log.exception("写可访问目录配置失败：%s", path)
            return
        # 菜单还开着（回调发生在 TrackPopupMenuEx 内）：加固钩子会把重建延后到
        # 菜单关闭之后，下次弹出即是新勾选态。
        self._refresh_menu()
        log.info(
            "可访问目录已%s：%s（当前生效：%s）",
            "启用" if new_state else "停用",
            path,
            relay_agent.allowed_roots(),
        )

    def _add_root(self, icon=None, item=None) -> None:
        threading.Thread(
            target=self._add_root_worker, daemon=True, name="dt-add-root"
        ).start()

    def _add_root_worker(self) -> None:
        from desktop import dialogs
        from desktop import relay as relay_agent

        store = relay_agent.root_store()
        if store.env_override():
            dialogs.message_box(
                APP_NAME,
                "当前由环境变量 RELAY_ALLOWED_ROOTS 指定可访问目录，"
                "托盘的修改不会生效。请改环境变量后重启。",
                0x30,
            )
            return
        chosen = dialogs.choose_folder("选择要开放给手机访问的目录")
        if not chosen:
            return
        try:
            added = store.add(chosen)
        except Exception as exc:  # noqa: BLE001
            log.exception("保存可访问目录失败：%s", chosen)
            dialogs.message_box(APP_NAME, f"保存可访问目录失败：\n{exc}", 0x10)
            return
        # 后台线程：加固钩子会投递到托盘线程重建菜单，否则新目录要等下次
        # 菜单因别的原因重建才会出现在子菜单里。
        self._refresh_menu()
        log.info(
            "可访问目录%s：%s（当前生效：%s）",
            "已添加" if added else "已存在（已启用）",
            chosen,
            relay_agent.allowed_roots(),
        )

    # -- macOS only ------------------------------------------------------ #
    def _install_mac_hooks(self) -> None:
        """替换 app delegate（Cmd+Q / Dock 唤回）+ 注册第二实例唤回通知。

        AppKit 不是线程安全的，整段派发到主线程执行；等过 ``events.shown``
        才调到这里，pywebview 自己的 delegate 已装完，不会被再覆盖。
        """
        try:
            from PyObjCTools import AppHelper

            def _install() -> None:
                delegate = TrayAppDelegate.alloc().init()
                delegate._tray = self
                AppKit.NSApplication.sharedApplication().setDelegate_(delegate)
                self._mac_delegate = delegate

                # 应用已在前台、窗口收着时，激活不会触发 DidBecomeActive，
                # 第二个实例改用显式通知（发送端见 single_instance）。
                center = Foundation.NSDistributedNotificationCenter.defaultCenter()
                token = center.addObserverForName_object_queue_usingBlock_(
                    SHOW_NOTIFICATION,
                    None,
                    Foundation.NSOperationQueue.mainQueue(),
                    lambda _note: self.show(),
                )
                self._mac_observer = (center, token)
                log.info("macOS app hooks installed")

            AppHelper.callAfter(_install)
        except Exception:  # noqa: BLE001
            log.exception("macOS app hooks unavailable; Cmd+Q will only hide the window")

    # -- Windows only ---------------------------------------------------- #
    def _install_windows_hooks(self) -> None:
        """关机/注销/Restart Manager 关窗（非 UserClosing）不收托盘，放行退出。

        pywebview 的 FormClosing 处理器先跑（一律 hide + Cancel）；本 handler
        追加在其后，把系统级关窗改回放行，走正常退出链（FormClosed ->
        events.closed -> 停后端进程树）。
        """
        try:
            from System.Windows.Forms import CloseReason

            def _pass_through(_sender, args) -> None:
                if args.CloseReason != CloseReason.UserClosing:
                    self.allow_exit()
                    args.Cancel = False

            form = self._window.native
            form.FormClosing += _pass_through
            self._win_hook = (form, _pass_through)
            log.info("windows session-close hook installed")
        except Exception:  # noqa: BLE001
            log.exception("windows session-close hook unavailable")


__all__ = ["SHOW_NOTIFICATION", "SystemTray"]
