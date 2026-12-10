"""ThinkBuddy Desktop — 原生菜单栏（参考 WorkBuddy：关于 / 编辑 / 窗口 / 帮助）。

走 pywebview 的 ``Menu`` / ``MenuAction`` / ``MenuSeparator`` 通道：传给
``webview.start(menu=...)`` 后由 winforms 后端渲染成原生 ``MenuStrip``
（见 webview/platforms/winforms.py 的 ``set_window_menu``），点击动作在
独立线程执行。

关于「检查更新」：**真正的服务器检查更新** —— 拉取 ``latest.json`` 做版本
比对，有新版本就**后台静默下载**（SHA256 校验），下好后在标题栏账号区左侧
亮出角标「有新版本，点击重启」：点角标 → 静默安装（Inno /VERYSILENT）→
自退 → 安装器拉起新版窗口；点 ✕ → 收起，继续用旧版本（见 ADR-007）。
开发态（非 frozen）与更新服务器不可达时降级为本地 mtime 探测（比较 exe
修改时间与基线），保住旧版「重启生效」提示行为；服务器明确返回「已是最新」
时则稳定提示最新（并刷新 mtime 基线），不再走探测，避免「重装同版本包」
把 exe 覆盖误报成新版本。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import urllib.parse

import webview
from webview.menu import Menu, MenuAction, MenuSeparator

from desktop import APP_NAME, __version__, autostart, updater
from desktop.auth import config as auth_config
from desktop.runtime import ROOT, default_workspace

log = logging.getLogger("dt.menubar")

# 检查更新基线：进程首次运行时记下 exe 的修改时间，之后据此判断是否被更新覆盖。
# 跟随 ROOT（%LOCALAPPDATA%\ThinkBuddy），品牌迁移时随目录整体搬迁。
_BASELINE_FILE = str(ROOT / "update_baseline.txt")

# 已下载待安装的更新包：{version, path}。用户点标题栏角标「有新版本，点击
# 重启」时用它（ADR-007）。
_READY_UPDATE: dict = {}
# 本次会话被用户点 ✕ 忽略的版本：同版本不再自动下载（重启应用后重新提示）。
_DISMISSED_VERSION = ""


def _main_window():
    try:
        return webview.windows[0] if webview.windows else None
    except Exception:  # noqa: BLE001
        return None


def _toast(msg: str, kind: str = "info", duration_ms: int = 2000) -> None:
    """弹页面底部 toast（kind: 'info' | 'success' | 'error' 控制语义圆点色）。"""
    window = _main_window()
    if window is None:
        return
    try:
        window.evaluate_js(
            "window.__thinkbuddyToast && window.__thinkbuddyToast(%s, %d, %s)"
            % (
                json.dumps(str(msg), ensure_ascii=False),
                duration_ms,
                json.dumps(kind, ensure_ascii=False),
            )
        )
    except Exception:  # noqa: BLE001
        log.exception("toast failed")


# --------------------------------------------------------------------------- #
# 关于 ----------------------------------------------------------------------- #
def _menu_about(api) -> None:
    """原生菜单栏的「关于」：弹系统级信息框（复用 dialogs.message_box）。"""
    try:
        from desktop import dialogs

        info = api.about()
        lines = [
            f"{APP_NAME} 桌面端：v{info['app_version']}",
            f"ThinkBuddy 引擎：v{info['deeptutor_version']}",
        ]
        if info.get("relay"):
            lines.append(f"中继：{info['relay']}")
        dialogs.message_box(f"关于 {APP_NAME}", "\n".join(lines))
    except Exception:  # noqa: BLE001  菜单线程里兜底，别让异常炸进 winforms
        log.exception("about dialog failed")


# --------------------------------------------------------------------------- #
# 检查更新 ------------------------------------------------------------------- #
def _load_baseline() -> float:
    try:
        with open(_BASELINE_FILE, "r", encoding="utf-8") as fh:
            return float(fh.read().strip())
    except Exception:  # noqa: BLE001  无基线 → 以当前 exe 时间作为起点
        return 0.0


def _save_baseline(mtime: float) -> None:
    try:
        os.makedirs(os.path.dirname(_BASELINE_FILE), exist_ok=True)
        with open(_BASELINE_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(mtime))
    except Exception:  # noqa: BLE001
        pass


def _probe_local_overwrite() -> bool:
    """本地覆盖探测（旧「轻量探测」语义，降级兜底用）。

    exe 被安装器覆盖（mtime 明显变新）→ 提示重启生效并返回 True。
    仅打包版（PyInstaller frozen）可探测；开发态无覆盖，返回 False。
    """
    try:
        if getattr(sys, "frozen", False):
            exe = sys.executable
            mtime = os.path.getmtime(exe)
            baseline = _load_baseline()
            if baseline and mtime > baseline + 60:  # 允许 1 分钟误差
                _toast("发现新版本已就绪，重启 ThinkBuddy 后生效。",
                       kind="info", duration_ms=4000)
                return True
            if not baseline:
                _save_baseline(mtime)
    except Exception:  # noqa: BLE001
        log.exception("local overwrite probe failed")
    return False


def _download_progress(received: int, total: int) -> None:
    if total > 0:
        _toast(f"正在下载更新… {min(99, round(received * 100 / total))}%")
    else:
        _toast(f"正在下载更新…（{received // 1024 // 1024} MB）")


def _update_package_path(manifest: dict):
    """manifest 对应安装包在更新缓存目录里的落地路径（命名与下载保持一致）。"""
    filename = os.path.basename(urllib.parse.urlparse(manifest["url"]).path) \
        or "ThinkBuddySetup.exe"
    return ROOT / "updates" / filename


def _cached_update_package(manifest: dict):
    """磁盘上是否已有该版本的完整安装包；有则返回路径，否则 None。

    可安全复用的依据：``updater.download`` 只在长度与 SHA256 全部校验通过后
    才 ``os.replace`` 到目标路径，所以该路径只可能是「不存在」或「完整包」，
    中断只会留下 ``.part`` 残骸。这里额外比对清单里的 size 作为廉价兜底。
    """
    dest = _update_package_path(manifest)
    try:
        if not dest.is_file():
            return None
        expected = manifest.get("size")
        if isinstance(expected, int) and expected > 0 and dest.stat().st_size != expected:
            log.info("cached package size mismatch, will re-download: %s", dest)
            return None
        return dest
    except OSError:
        return None


def _download_and_verify(manifest: dict, notify: bool = True,
                         job: dict | None = None):
    """下载到 ROOT/updates 并做 SHA256 校验；失败返回 None。

    ``notify`` 只影响「用户主动检查」时的进度 toast 与失败弹框；启动后的
    自动下载全程静默（只写日志），下好由标题栏角标提示。

    ``job`` 非 None 时表示这是全局唯一下载任务（见 ``_start_update_download``）：
    是否显示进度 / 失败弹框改成**按 job["notify"] 动态判断**——自动检查先静默
    下载，用户中途点「确定」把 notify 置 True 后，同一份下载立刻开始报进度，
    不会出现第二份下载。
    """
    from desktop import dialogs

    def _should_notify() -> bool:
        return bool(job.get("notify")) if job is not None else notify

    def _on_progress(received: int, total: int) -> None:
        if _should_notify():
            _download_progress(received, total)

    dest_dir = ROOT / "updates"
    dest = _update_package_path(manifest)
    try:
        updater.download(
            manifest["url"],
            dest,
            expected_sha256=manifest.get("sha256"),
            on_progress=_on_progress if (job is not None or notify) else None,
        )
    except updater.UpdateError as exc:
        log.warning("update download failed: %s", exc)
        if _should_notify():
            dialogs.message_box("更新失败", str(exc), 0x10)  # MB_ICONERROR
        # 失败时不动缓存：已经下好并校验过的旧包要留着，下次启动可直接复用，
        # 不能因为这次没下成功就把用户手上「能装的包」清掉。
        return None
    # 仅下载成功才清理：新包已校验落盘，清掉目录里其余过期包。
    updater.cleanup_updates_dir(dest_dir, keep=dest)
    return dest


# --------------------------------------------------------------------------- #
# 更新下载任务：同一版本全局只下载一次
# --------------------------------------------------------------------------- #
_UPDATE_LOCK = threading.Lock()
# {
#   "version": str,
#   "dest": Path | None,      # 下载成功的安装包路径
#   "error": str | None,      # 失败原因
#   "done": threading.Event,  # 下载结束（成功或失败都会 set）
#   "notify": bool,           # 是否显示底部下载进度（手动点确定后置 True）
#   "suppress_pill": bool,    # 本次会话下完不亮黄色药丸（手动取消后置 True）
# }
_UPDATE_JOB: dict = {}


def _update_job_for(version: str) -> dict | None:
    """取该版本已有的下载任务（可能正在下载或已结束）。"""
    with _UPDATE_LOCK:
        return _UPDATE_JOB.get(version)


def _start_update_download(manifest: dict, version: str) -> dict:
    """启动（或复用）该版本的唯一下载任务。

    自动检查与手动「确定」共用同一份下载：已有进行中的任务直接复用；已成功
    下载过且安装包还在磁盘上也直接复用（不重复下）。只有失败或包被删掉才重下。
    """
    with _UPDATE_LOCK:
        job = _UPDATE_JOB.get(version)
        if job is not None:
            dest = job.get("dest")
            if not job["done"].is_set() or (dest and os.path.exists(str(dest))):
                return job
        job = {
            "version": version,
            "dest": None,
            "error": None,
            "done": threading.Event(),
            "notify": False,
            "suppress_pill": False,
        }
        _UPDATE_JOB.clear()
        _UPDATE_JOB[version] = job

    def _run() -> None:
        try:
            job["dest"] = _download_and_verify(manifest, job=job)
            if job["dest"] is None:
                job["error"] = "下载失败"
        except Exception as exc:  # noqa: BLE001  下载线程里兜底，别静默丢线程
            job["error"] = str(exc)
            log.exception("update download task failed")
        finally:
            job["done"].set()

    threading.Thread(target=_run, name=f"update-download-{version}",
                     daemon=True).start()
    return job


def _cancel_manual_update(version: str) -> None:
    """手动检查点「取消」：只影响本次会话（进程内），不做任何持久化。

    - 本次会话的自动检查不再下载该版本、也不再亮药丸；
    - 若后台下载正进行中，则下完不亮药丸（只标记 suppress_pill，不中断下载）；
    - **已经亮着的药丸保持不动**（用户要求：已下载好时取消，药丸继续亮）。
    """
    global _DISMISSED_VERSION
    _DISMISSED_VERSION = version
    job = _update_job_for(version)
    if job is not None and not job["done"].is_set():
        job["suppress_pill"] = True


def _check_updates(api, manual: bool = True) -> None:
    """更新链路（ADR-007）：检查 → 下载 → 标题栏角标提示。

    检查 / 下载 / SHA256 校验 / 安装的实现全部沿用原链路，不重复造轮子。

    manual=False 为启动自动检查：发现新版本 → 后台静默下载，下好账号区左侧
    亮出「有新版本，点击重启」（见 titlebar_account / AccountChip）；无更新 /
    网络失败 / 开发态一律静默。

    manual=True（文件菜单「检查更新...」）：发现新版本先弹「发现新版本」确认
    框。确定后：已下载好 → 直接安装重启；没下载好 → 复用/启动后台唯一下载并
    显示进度，下完直接安装。取消：只关弹框，本次会话不再下载、不再亮药丸
    （已亮的药丸保持不动，用户要求）。

    下载任务全局唯一（``_start_update_download``）：自动检查的后台下载与手动
    「确定」共用同一份，不会并发下两份。
    """
    global _READY_UPDATE, _DISMISSED_VERSION
    from desktop import titlebar_account

    if not getattr(sys, "frozen", False):
        # 开发态测试开关：设置环境变量 DEEPTUTOR_FAKE_UPDATE=版本号 可模拟更新就绪
        if os.environ.get("DEEPTUTOR_FAKE_UPDATE"):
            fake_ver = os.environ.get("DEEPTUTOR_FAKE_UPDATE", "1.9.9.99999999")
            log.info("dev mode: 模拟更新就绪 v%s", fake_ver)
            if manual:
                _prompt_restart_now(fake_ver, api)
            else:
                titlebar_account.set_update_ready(fake_ver)
            return
        if manual:
            _toast("已是最新版本", kind="success")
        return

    try:
        base = auth_config.update_base(ROOT)
    except Exception:  # noqa: BLE001
        base = ""
    if not base:
        if manual and not _probe_local_overwrite():
            _toast("已是最新版本", kind="success")
        return

    if manual:
        _toast("正在检查更新…")
    try:
        manifest = updater.check_latest(base)
    except updater.UpdateError as exc:
        log.warning("update check failed: %s", exc)
        if manual and not _probe_local_overwrite():
            _toast("检查更新失败，请检查网络后重试。",
                   kind="error", duration_ms=3500)
        return

    # 当前版本优先取正在运行的 exe 版本（与「关于」页同源）：更新是为了让
    # 运行中的程序变成最新，而注册表 DisplayVersion 只反映「最后一次通过
    # 安装器写入的版本」——直接运行新打包的免安装 exe 时两者会错位，导致
    # 关于页已是新版、检查更新却仍提示下载。
    installed = __version__ or updater.installed_version()
    version = str(manifest["version"])
    if not updater.is_newer(version, installed):
        # 服务器明确说没有更高的版本 → 稳定提示「已是最新」，不再走本地 mtime 兜底。
        # 原因：旧兜底在「用户重装同版本包后首查」场景会被误触发成
        #  「发现新版本已就绪」——那只说明 exe 被覆盖过，不代表服务器有新版本。
        # 顺手把 baseline 刷新为当前 exe 时间，消除陈旧基线带来的长期误报。
        if getattr(sys, "frozen", False):
            try:
                _save_baseline(os.path.getmtime(sys.executable))
            except Exception:  # noqa: BLE001  刷新失败不影响本次提示
                pass
        if manual:
            _toast("已是最新版本", kind="success")
        return

    # 用户本次会话已点 ✕ 忽略该版本：自动检查不重复下载/不显示角标（手动检查会重试）
    if not manual and version and version == _DISMISSED_VERSION:
        log.info("v%s 已被用户忽略，跳过自动下载", version)
        return

    # 已有可用安装包：内存记录（角标已亮 / 本次会话 ✕ 收起）或磁盘缓存
    # （上次运行下好、进程退出后安装包仍在 ROOT/updates）。命中即复用，
    # 不再重复下载 150MB —— 不进入下载任务也就不会触发缓存目录清理。
    cached = str(_READY_UPDATE.get("path") or "")
    if not (str(_READY_UPDATE.get("version") or "") == version
            and cached and os.path.exists(cached)):
        disk_cached = _cached_update_package(manifest)
        if disk_cached is not None:
            _READY_UPDATE = {"version": version, "path": str(disk_cached)}
            cached = str(disk_cached)
            log.info("reuse cached update package v%s: %s", version, disk_cached)
    if (str(_READY_UPDATE.get("version") or "") == version
            and cached and os.path.exists(cached)):
        if manual:
            if _prompt_download_install(version, installed, api):
                install_ready_update(api)
            else:
                _cancel_manual_update(version)  # 已亮的药丸保持不动
        else:
            titlebar_account.set_update_ready(version)
        return
    if version and version == titlebar_account.update_ready_version():
        if manual:
            if _prompt_download_install(version, installed, api):
                install_ready_update(api)
            else:
                _cancel_manual_update(version)  # 已亮的药丸保持不动
        return

    if manual:
        if not _prompt_download_install(version, installed, api):
            # 取消：本次会话不再下载/不再亮药丸；后台若正在下载，下完也不亮。
            _cancel_manual_update(version)
            return
        # 确定：复用（或启动）全局唯一下载任务；后台已在下载时只把进度显示
        # 打开并等它下完，绝不会再下第二份。
        job = _start_update_download(manifest, version)
        job["notify"] = True
        job["suppress_pill"] = False
        job["done"].wait()
        if job.get("dest") is None:
            return
        _READY_UPDATE = {"version": version, "path": str(job["dest"])}
        log.info("update v%s downloaded to %s", version, job["dest"])
        install_ready_update(api)
        return

    # 自动检查：后台静默下载（同版本复用已有下载，绝不并发下两份）。
    job = _start_update_download(manifest, version)
    job["done"].wait()
    if job.get("dest") is None:
        return
    _READY_UPDATE = {"version": version, "path": str(job["dest"])}
    log.info("update v%s downloaded to %s", version, job["dest"])
    if job.get("suppress_pill") or job.get("notify"):
        # 手动取消（suppress_pill）或手动「确定」已接管安装（notify）：
        # 下载完成也不亮黄色药丸。
        log.info("v%s 下载完成：手动流程接管/已取消，不亮药丸", version)
        return
    titlebar_account.set_update_ready(version)


def _prompt_download_install(version: str, installed: str, api) -> bool:
    """手动检查时弹框确认：发现新版本，是否立即下载并安装。

    返回 True 表示用户点「确定」（下载并安装）；False 表示点「取消」或 ✕。
    """
    from desktop import dialogs

    # MB_OKCANCEL | MB_ICONQUESTION == 0x21；IDOK == 1, IDCANCEL == 2
    # 用 OKCANCEL 而非 YESNO：YESNO 的 ✕ 按钮不可点，OKCANCEL 的 ✕ 等同取消。
    return dialogs.message_box(
        "发现新版本",
        f"发现新版本 v{version}\n"
        f"当前版本：v{installed}\n"
        f"是否立即下载并安装？",
        0x21,
    ) == 1


def _prompt_restart_now(version: str, api) -> None:
    """手动检查时弹框确认：新版本已下好，是否立即重启安装。

    用户选「确定」→ 静默安装 + 自退重启；选「取消」或点 ✕ → 不显示角标，
    记录到 _DISMISSED_VERSION 避免自动检查重复下载。
    """
    global _DISMISSED_VERSION
    from desktop import dialogs, titlebar_account
    # MB_OKCANCEL | MB_ICONQUESTION == 0x21；IDOK == 1, IDCANCEL == 2
    # 用 OKCANCEL 而非 YESNO：YESNO 的 ✕ 按钮不可点，OKCANCEL 的 ✕ 等同取消。
    if dialogs.message_box(
        "更新已就绪",
        f"新版本 v{version} 已下载完成。\n"
        f"是否立即重启并安装更新？",
        0x21,
    ) == 1:
        install_ready_update(api)
    else:
        # 取消 / ✕：不显示角标，记录已忽略版本
        _DISMISSED_VERSION = version


def install_ready_update(api) -> bool:
    """标题栏角标「有新版本，点击重启」：静默安装 + 自退重启。

    安装包已由 _check_updates 下好并校验过 SHA256（见 _READY_UPDATE）。
    安装器放出去后本进程必须立刻退场：壳若还活着，Windows Restart Manager
    关不掉 GUI 壳，Inno 静默模式会把「无法关闭应用」按「取消」处理直接
    中止——app 已被强杀、新版没装上、也不会重启。走与关窗一致的优雅退出
    （停后端进程树、释放单实例锁），安装器到场时已无进程可关，装完由
    [Run] 段自动拉起新版。

    返回 True 表示安装器已放出且本进程正在退出；False 表示包丢失或安装器
    启动失败（此时进程仍在运行，调用方可继续原流程）。
    """
    path = str(_READY_UPDATE.get("path") or "")
    if not path or not os.path.exists(path):
        _toast("更新包已丢失，请重新检查更新", kind="error", duration_ms=3000)
        return False
    _toast("正在安装更新…")
    try:
        # 版本号透传给更新进度窗标题（_READY_UPDATE 由 _check_updates 填充）。
        updater.run_installer(path, new_version=_READY_UPDATE.get("version"))
    except updater.UpdateError as exc:
        from desktop import dialogs
        dialogs.message_box("更新失败", str(exc), 0x10)  # MB_ICONERROR
        return False
    _graceful_exit_for_update(api)
    return True


def dismiss_ready_update() -> None:
    """账号区角标 ✕：收起提示，本次继续使用旧版本。

    只清「就绪标记」，安装包留在磁盘上——手动「检查更新」时可直接复用，
    不必重下。
    """
    global _DISMISSED_VERSION
    from desktop import titlebar_account

    _DISMISSED_VERSION = titlebar_account.update_ready_version()
    titlebar_account.clear_update_ready()
    log.info("user dismissed update: v%s", _DISMISSED_VERSION or "?")


def _graceful_exit_for_update(api) -> None:
    """更新安装前的自退：优先等价于用户关窗的完整优雅退出，超时硬退兜底。"""
    try:
        api.quit()
    except Exception:  # noqa: BLE001  跨线程销毁窗口失败则直接硬退
        log.exception("graceful quit for update failed; hard exit")
        os._exit(0)
    # 优雅退出链（webview 退出 → _on_closed → proc.stop → 释放单实例锁）
    # 正常几秒内结束进程；若 15s 后线程还在跑说明链路卡死，硬退兜底。遗留的
    # 后端进程交给安装器的 Restart Manager 关闭（实测 python/node 均可正常
    # 关闭），单实例锁是命名互斥体，随进程消亡由内核自动释放，无需清理。
    for _ in range(150):
        time.sleep(0.1)
    log.warning("graceful exit timed out; hard exit for update")
    os._exit(0)


# 启动强制更新闸门的清单检查超时：比普通检查更短——它挡在 bootstrap 之前，
# 服务器不可达时必须尽快放行，绝不能拖住启动。
_FORCED_CHECK_TIMEOUT = 3.0


def apply_forced_update(api) -> bool:
    """启动闸门：本机低于 min_version 且本地已有安装包 → 立刻装并自退。

    必须在 bootstrap 之前调用（见 ``main._on_window_ready``）。命中时用户看到
    的是「正在更新」而不是主界面：``run_installer`` 会拉起独立的 PowerShell
    进度窗，本进程随即优雅退出，装完由安装器拉起新版——即「点开就直接更新」。

    首次命中强制更新的用户本地还没有包，这里返回 False 正常启动，由启动后的
    静默检查在后台把包下好；**下次**启动时才由本闸门安装（方案 A）。

    返回 True 表示已接管启动流程（安装器已放出、本进程正在退出）；
    False 表示不强制 / 本地无包 / 断网，调用方继续正常启动。
    """
    global _READY_UPDATE

    if not getattr(sys, "frozen", False):
        return False
    try:
        base = auth_config.update_base(ROOT)
    except Exception:  # noqa: BLE001  更新源解析失败不该拦启动
        log.exception("forced update: resolve update base failed")
        return False
    if not base:
        return False

    api.set_status("boot", "正在检查更新…")
    try:
        manifest = updater.check_latest(base, timeout=_FORCED_CHECK_TIMEOUT)
    except updater.UpdateError as exc:
        # 断网 / 清单异常：放行进旧版，下次启动再试。
        log.warning("forced update check skipped: %s", exc)
        return False

    installed = __version__ or updater.installed_version()
    version = str(manifest["version"])
    min_version = str(manifest.get("min_version") or "")
    if not updater.forced_by_min_version(min_version, installed):
        return False
    if not updater.is_newer(version, installed):
        # 清单自身异常（min_version 高于 version）时不自装：否则每次启动都会
        # 把同一个版本重装一遍，形成死循环。
        log.warning(
            "forced update ignored: manifest version %s not newer than installed %s",
            version, installed,
        )
        return False

    cached = _cached_update_package(manifest)
    if cached is None:
        log.info(
            "forced update v%s required but no cached package; "
            "start normally and download in background", version,
        )
        return False

    _READY_UPDATE = {"version": version, "path": str(cached)}
    log.info("forced update v%s: installing cached package before bootstrap", version)
    api.set_status("boot", f"正在更新到 v{version}…")
    return install_ready_update(api)


# 启动自动检查的延迟：等窗口渲染、后端 bootstrap 与登录态就绪后再查，
# 避免下载抢在首屏渲染前占满带宽。
_AUTO_CHECK_DELAY_SECONDS = 8.0


def _auto_check_updates_on_startup(api) -> None:
    """启动后延迟静默检查一次更新（供 daemon 线程调用）。

    有新版本 → 后台直接下载（不弹框），下好由标题栏账号区左侧的角标提示。
    无更新 / 无更新源 / 网络失败 / 开发态 → 完全静默，不打扰用户。
    任何异常都不允许影响启动，这里整体兜底吞掉并记日志。
    """
    try:
        time.sleep(_AUTO_CHECK_DELAY_SECONDS)
        _check_updates(api, manual=False)
    except Exception:  # noqa: BLE001
        log.exception("startup auto update check failed")


# --------------------------------------------------------------------------- #
# macOS 应用菜单中文化 ---------------------------------------------------------- #
def localize_app_menu() -> None:
    """把 pywebview Cocoa 后端生成的英文应用菜单（第一项）替换为中文。

    必须在主线程调用（配合 AppHelper.callAfter）。动作选择器全部沿用
    系统标准（orderFrontStandardAboutPanel: / hide: / terminate: 等），
    仅替换标题文案；「服务」子菜单需 NSApp.setServicesMenu_ 挂回才能用。
    """
    if sys.platform != "darwin":
        return
    try:
        import AppKit

        app = AppKit.NSApplication.sharedApplication()
        main_menu = app.mainMenu()
        if main_menu is None or main_menu.numberOfItems() < 1:
            log.warning("app menu localize skipped: no main menu yet")
            return
        app_item = main_menu.itemAtIndex_(0)

        def _item(title: str, action: str | None, key: str = ""):
            it = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title,
                AppKit.NSSelectorFromString(action) if action else None,
                key,
            )
            return it

        sub = AppKit.NSMenu.alloc().initWithTitle_(app_item.title() or APP_NAME)
        sub.addItem_(_item(f"关于{APP_NAME}", "orderFrontStandardAboutPanel:"))
        sub.addItem_(AppKit.NSMenuItem.separatorItem())

        services_item = _item("服务", None)
        services_menu = AppKit.NSMenu.alloc().initWithTitle_("服务")
        services_item.setSubmenu_(services_menu)
        sub.addItem_(services_item)
        app.setServicesMenu_(services_menu)

        sub.addItem_(AppKit.NSMenuItem.separatorItem())
        hide = _item(f"隐藏{APP_NAME}", "hide:", "h")
        sub.addItem_(hide)
        hide_others = _item("隐藏其他", "hideOtherApplications:", "h")
        hide_others.setKeyEquivalentModifierMask_(
            AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagOption
        )
        sub.addItem_(hide_others)
        sub.addItem_(_item("全部显示", "unhideAllApplications:"))
        sub.addItem_(AppKit.NSMenuItem.separatorItem())
        sub.addItem_(_item(f"退出{APP_NAME}", "terminate:", "q"))

        app_item.setSubmenu_(sub)
        log.info("mac 应用菜单已中文化")
    except Exception:  # noqa: BLE001  菜单本地化失败不影响功能
        log.exception("app menu localize failed")


def _localize_app_menu_later() -> None:
    """后台线程等菜单建好后派发到主线程执行 localize_app_menu。"""
    time.sleep(3.0)
    try:
        from PyObjCTools import AppHelper  # type: ignore  (AppKit 不导出该名字)

        AppHelper.callAfter(localize_app_menu)
    except Exception:  # noqa: BLE001
        log.exception("app menu localize schedule failed")


# --------------------------------------------------------------------------- #
# 编辑：对页面做富文本操作（WebView2 网页里通常由应用自身处理，这里是兜底）----- #
def _exec_edit(command: str) -> None:
    window = _main_window()
    if window is None:
        return
    try:
        window.evaluate_js(
            "try { document.execCommand(%s) } catch (e) {}"
            % json.dumps(command)
        )
    except Exception:  # noqa: BLE001
        log.exception("edit command failed: %s", command)


def _reload_page() -> None:
    window = _main_window()
    if window is None:
        return
    try:
        window.evaluate_js("location.reload()")
    except Exception:  # noqa: BLE001
        log.exception("reload page failed")


# --------------------------------------------------------------------------- #
# 窗口：最小化 / 最大化 / 还原 / 关闭 ------------------------------------------ #
def _win_minimize() -> None:
    w = _main_window()
    if w is not None:
        try:
            w.minimize()
        except Exception:  # noqa: BLE001
            log.exception("minimize failed")


def _win_maximize() -> None:
    w = _main_window()
    if w is not None:
        try:
            w.maximize()
        except Exception:  # noqa: BLE001
            log.exception("maximize failed")


def _win_restore() -> None:
    w = _main_window()
    if w is not None:
        try:
            w.restore()
        except Exception:  # noqa: BLE001
            log.exception("restore failed")


def _win_close() -> None:
    w = _main_window()
    if w is not None:
        try:
            w.destroy()
        except Exception:  # noqa: BLE001
            log.exception("close failed")


# --------------------------------------------------------------------------- #
# 帮助：打开官网 / 配置使用指南 / 数据目录 / 日志目录 ------------------------------ #
def _open_website() -> None:
    """打开 ThinkBuddy 官网（文件菜单；URL 走 endpoints 覆盖链，默认官网首页）。"""
    try:
        import webbrowser

        from desktop.auth import config as auth_config

        url = auth_config.thinkbuddy_api_base(ROOT) or "https://thinkbuddy.hanyoai.com"
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        log.exception("open website failed")


def _open_docs() -> None:
    """打开 ThinkBuddy 配置使用指南（帮助菜单；官网域名 + ``/docs``）。"""
    try:
        import webbrowser

        from desktop.auth import config as auth_config

        base = auth_config.thinkbuddy_api_base(ROOT) or "https://thinkbuddy.hanyoai.com"
        webbrowser.open(f"{base}/docs")
    except Exception:  # noqa: BLE001
        log.exception("open docs failed")


def _reveal_dir(path: str) -> None:
    """在系统文件管理器中打开一个目录（三平台分支）。"""
    if sys.platform == "darwin":
        import subprocess

        subprocess.Popen(["open", path])
    elif os.name == "nt":
        os.startfile(path)  # noqa: S606  仅 Windows 可用
    else:
        import subprocess

        subprocess.Popen(["xdg-open", path])


def _open_data_dir() -> None:
    r"""在系统文件管理器中打开工作区根目录（帮助菜单）。

    打开 ``default_workspace()`` 本身（会话数据、上传附件、导出产物所在的
    工作区树顶），而不是它下面的 ``logs`` 子树——用户想自己翻数据、备份或
    清理时需要的入口就是树顶。目录不存在时先建出来，否则资源管理器会报
    「找不到路径」。
    """
    try:
        workspace = default_workspace()
        workspace.mkdir(parents=True, exist_ok=True)
        _reveal_dir(str(workspace))
    except Exception:  # noqa: BLE001
        log.exception("open data dir failed")


def _open_log_dir() -> None:
    r"""在系统文件管理器中打开日志目录（帮助菜单）。

    打开 <工作区>/logs（thinkbuddy.log 所在目录）而非壳日志目录
    %LOCALAPPDATA%\ThinkBuddy\logs：用户点本菜单的意图几乎总是排查
    后端问题，后端原样输出在工作区树内；且它与引擎结构化日志
    （<工作区>/data/user/logs）同属一棵目录树，资源管理器往上一级即可达。
    壳日志只在「窗口起不来」场景需要，而那时菜单本身也点不动。
    """
    try:
        log_dir = default_workspace() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        _reveal_dir(str(log_dir))
    except Exception:  # noqa: BLE001
        log.exception("open log dir failed")


class MenuCheck(MenuAction):
    """带勾选态的菜单项（仅 Windows 原生菜单渲染，见 native_menu_backend）。

    pywebview 的 MenuAction 没有勾选态，这里挂一个 state_provider（外部真相源，
    如注册表），Windows 后端在下拉展开时重读并给菜单文字加「✓ 」前缀。
    """

    def __init__(self, title, function, state_provider=None):
        super().__init__(title, function)
        self.state_provider = state_provider


def _menu_autostart() -> None:
    """「文件 → 开机自启动」：切换 HKCU Run 键并给 toast 反馈。

    勾选态由 state_provider（autostart.is_enabled）在下一次展开「文件」菜单时
    重读注册表刷新——下拉项点击即收起，收起重开即见最新勾选态，无需跨线程改 UI。
    """
    try:
        enabling = not autostart.is_enabled()
        if autostart.set_enabled(enabling):
            _toast("已开启开机自启动" if enabling else "已关闭开机自启动",
                   kind="success")
        else:
            _toast("设置开机自启动失败", kind="error", duration_ms=3500)
    except Exception:  # noqa: BLE001
        log.exception("toggle autostart failed")
        _toast("设置开机自启动失败", kind="error", duration_ms=3500)


def build_native_menu(api) -> list[Menu]:
    """构造常规桌面菜单栏：文件 / 编辑 / 视图 / 帮助。

    ``api`` 是 main.Api 实例；闭包捕获它来提供关于信息 / 平台跳转。
    """
    return [
        Menu(
            "文件",
            [
                MenuAction("打开ThinkBuddy网站", lambda: _open_website()),
                MenuSeparator(),
                # 仅 Windows：读写 HKCU Run 键，与安装器勾选同一来源；mac 暂无登录项支持
                *([MenuCheck("开机自启动", _menu_autostart, autostart.is_enabled)]
                  if os.name == "nt" else []),
                MenuAction("检查更新...", lambda: _check_updates(api)),
                MenuSeparator(),
                # 菜单文本不带快捷键提示：pywebview MenuAction 只有纯文本 label，
                # WinForms ToolStripMenuItem 不支持「\t快捷键」右对齐语法，会渲染成
                # 「退出ThinkBuddyAlt+F4」粘连（用户实测）。Alt+F4 是系统级关窗
                # 快捷键，与菜单文本无关，去掉提示零功能损失；mac 端同位置菜单
                # （_item(f"退出{APP_NAME}", "terminate:", "q")）本就是纯文本。
                MenuAction(f"退出{APP_NAME}", api.quit),
            ],
        ),
        Menu(
            "编辑",
            [
                MenuAction("撤销", lambda: _exec_edit("undo")),
                MenuAction("重做", lambda: _exec_edit("redo")),
                MenuSeparator(),
                MenuAction("剪切", lambda: _exec_edit("cut")),
                MenuAction("复制", lambda: _exec_edit("copy")),
                MenuAction("粘贴", lambda: _exec_edit("paste")),
                MenuAction("全选", lambda: _exec_edit("selectAll")),
            ],
        ),
        Menu(
            "视图",
            [
                MenuAction("重新加载", _reload_page),
                MenuSeparator(),
                MenuAction("最小化", _win_minimize),
                MenuAction("最大化", _win_maximize),
                MenuAction("还原", _win_restore),
                MenuSeparator(),
                MenuAction("关闭", _win_close),
            ],
        ),
        Menu(
            "帮助",
            [
                MenuAction("配置使用指南", lambda: _open_docs()),
                MenuAction("打开数据目录", lambda: _open_data_dir()),
                MenuAction("打开日志目录", lambda: _open_log_dir()),
                MenuSeparator(),
                MenuAction(f"关于{APP_NAME}", lambda: _menu_about(api)),
            ],
        ),
    ]
