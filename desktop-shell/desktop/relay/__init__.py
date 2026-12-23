"""手机遥控中继接入层。

对外入口（包外只应调这几个，其余模块是实现细节）：

* :func:`start_worker` / :func:`stop_worker` / :func:`worker_status` — 长连接生命周期
* :func:`pairing_service` / :func:`current_pairing_code` — 配对服务（v2 起配对码入口已下线，仅保留只读查询与旧服务引用）
* :func:`allowed_roots` / :func:`root_store` — M3 文件隧道可访问目录（托盘「可访问目录…」用）
* :func:`get_remote_enabled` / :func:`set_remote_enabled` / :func:`sync_remote_enabled`
  — v2「允许移动设备远程连接」开关（设置 → 个人 → 手机遥控页用）
* :func:`list_paired_phones` / :func:`unpair_phone` — M4 已配对手机列表与按手机解绑
* :func:`resolve_device_relay` — 地址解析（日志/诊断）

M1 的范围（故意不做的见方案 §7.2）：只有一条链路
    手机 → 中继 → 本机 /ws → 后端跑 turn → stream_event 逐字回流
M2：申领配对码（v2 起下线：手机免码一键连接，PC 只保留远程连接开关）
M3：文件隧道（`relay.http.*` 帧，白名单目录 + Range + 列目录）
M4：已配对手机列表 + 解除某台手机的配对（底层保留，设置页不再暴露踢出入口）
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

from . import config as relay_config
from .connection import RelayWorker
from .pairing import (
    PairedPhone,
    PairingAuthError,
    PairingCode,
    PairingError,
    PairingService,
)

log = logging.getLogger("dt.relay")

_worker: Optional[RelayWorker] = None
_pairing: Optional[PairingService] = None
_platform_token_provider: Optional[Callable[[], str]] = None
# 最近一次 start_worker 的完整入参（stop 后保留），ensure_worker() 靠它重建 worker
_last_kwargs: Optional[dict[str, Any]] = None
# RLock：ensure_worker 持锁时会调 start_worker（同线程重入），仍保证并发只建一个
_lock = threading.RLock()

__all__ = [
    "PairedPhone",
    "PairingAuthError",
    "PairingCode",
    "PairingError",
    "PairingService",
    "allowed_roots",
    "current_pairing_code",
    "ensure_worker",
    "get_remote_enabled",
    "list_paired_phones",
    "pairing_service",
    "resolve_device_relay",
    "root_store",
    "set_remote_enabled",
    "start_worker",
    "stop_worker",
    "sync_remote_enabled",
    "unpair_phone",
    "worker_status",
]

# 地址解析是包内唯一"值得被外部直接调用一次"的东西（用于日志/诊断）
from .config import resolve_device_relay  # noqa: E402


def start_worker(
    *,
    port_provider: Callable[[], int],
    platform_token_provider: Optional[Callable[[], str]] = None,
    tickets=None,
    base_provider: Callable[[], str] = relay_config.resolve_device_relay,
    stop_event: Optional[threading.Event] = None,
    loopback_token_provider: Optional[Callable[[], str]] = None,
    roots_provider: Optional[Callable[[], list[str]]] = None,
    on_remote_activity: Optional[Callable[[dict[str, Any]], None]] = None,
) -> Optional[RelayWorker]:
    """启动遥控通道（幂等）。返回 ``None`` 表示没启用（地址未配置）。

    ``port_provider`` 必须是**每次调用都读当前端口**的可调用对象：后端端口在
    shell 托管模式下是 ephemeral 的，重启后可能变（``process.py:827`` 回读实际端口）。
    长连接不能吊在一个会变的数字上。

    幂等判定看 ``is_alive()`` 而不是 ``is not None``：M1 里 worker 收到
    4001/4003/4008/4029（或测试注入的 STOP）后线程会自己退出，但 ``_worker``
    仍指向那个死对象 —— 旧实现会让入口永远返回死 worker，遥控永久不可用。
    """
    global _worker, _platform_token_provider, _last_kwargs
    with _lock:
        if platform_token_provider is not None:
            _platform_token_provider = platform_token_provider
        provider = _platform_token_provider
        # 记住完整入参：stop 后 ensure_worker() 用它在同一套配置上重建 worker。
        # platform_token_provider 存归一化后的值（本次传 None 不能覆盖已保存的）。
        _last_kwargs = {
            "port_provider": port_provider,
            "platform_token_provider": provider,
            "tickets": tickets,
            "base_provider": base_provider,
            "stop_event": stop_event,
            "loopback_token_provider": loopback_token_provider,
            "roots_provider": roots_provider,
            "on_remote_activity": on_remote_activity,
        }
        if _worker is not None and _worker.is_alive():
            return _worker
        if _worker is not None:
            # 线程已结束的旧 worker：清掉引用，重建一个新实例
            log.info("遥控通道旧 worker 已停止（%s），重新拉起", _worker.state.stopped_reason or "线程退出")
            _worker = None
            # 旧 worker 的 bridge 若没被 STOP 分支收掉（如 push 了自定义 stop_event），补一次
            # 清理失败也不影响新建（daemon 线程 / 旧对象将被 GC）。
            # 注：旧对象已无引用，stop() 不能再调（会阻塞 join 已结束的线程但无害），略过。
        worker = RelayWorker(
            port_provider=port_provider,
            platform_token_provider=provider,
            tickets=tickets,
            base_provider=base_provider,
            stop_event=stop_event,
            loopback_token_provider=loopback_token_provider,
            roots_provider=roots_provider,
            on_remote_activity=on_remote_activity,
        )
        if not worker.start():
            return None
        _worker = worker
        _pairing_reset_locked()
        log.info("遥控通道已启动：%s", relay_config.describe_device_relay())
        return worker


def ensure_worker() -> Optional[RelayWorker]:
    """保证遥控通道 worker 活着：已死/不存在则按最近一次 ``start_worker`` 的入参重建。

    4003（配对失效）后 worker 线程按 STOP 退出；用户在设置页重新配对成功后调本函数
    即可恢复连接，不必重启 App。从未成功调用过 ``start_worker``（或地址未配置）时
    返回 ``None``。并发调用在锁内判活+创建，只会建一个实例。
    """
    with _lock:
        if _worker is not None and _worker.is_alive():
            return _worker
        if _last_kwargs is None:
            return None
        kwargs = dict(_last_kwargs)
        # 始终用已保存的平台票源（若本次入参为 None 绝不能把 provider 覆盖成 None）
        kwargs["platform_token_provider"] = _platform_token_provider
        try:
            return start_worker(**kwargs)
        except Exception:  # noqa: BLE001  页面/后台调用的兜底，不让异常打断调用方
            log.warning("重建遥控通道失败", exc_info=True)
            return None


def stop_worker() -> None:
    global _worker, _pairing
    with _lock:
        worker, _worker = _worker, None
        _pairing = None
    if worker is None:
        return
    try:
        worker.stop()
    except Exception:  # noqa: BLE001  退出路径不许抛
        log.exception("停止遥控通道失败（忽略）")
    log.info("遥控通道已停止")


def worker_status() -> str:
    """一行人类可读状态（可进日志 / 诊断）。若有未过期的配对码会附在末尾。"""
    worker = _worker
    if worker is None:
        text = "未启动"
    else:
        state = worker.state
        if state.stopped_reason:
            text = f"已停止（{state.stopped_reason}）"
        elif not worker.is_alive():
            text = "已停止（线程退出）"
        elif worker.pod:
            text = f"已连接 pod={worker.pod} attempts={state.attempts}"
        else:
            text = f"连接中 attempts={state.attempts} last_delay={state.last_delay:.1f}s"
    code = current_pairing_code()
    if code is not None:
        remaining = code.remaining()
        text = f"{text} | 配对码 {code.code}（剩 {remaining // 60}:{remaining % 60:02d}）"
    return text


# --------------------------------------------------------------------------- #
# M2 配对码
# --------------------------------------------------------------------------- #
def _pairing_reset_locked() -> None:
    """换了 worker（新的票管理器）后，旧配对服务引用的票管理器已过期 —— 重建。"""
    global _pairing
    _pairing = None


def pairing_service(
    *,
    platform_token_provider: Optional[Callable[[], str]] = None,
    tickets=None,
) -> PairingService:
    """配对码申领服务（单例）。默认复用 worker 的票管理器，避免两套 refresh 打架。"""
    global _pairing
    with _lock:
        if _pairing is None:
            provider = platform_token_provider or _platform_token_provider
            svc_tickets = tickets
            if svc_tickets is None and _worker is not None and _worker.is_alive():
                svc_tickets = _worker.tickets
            _pairing = PairingService(
                tickets=svc_tickets, platform_token_provider=provider
            )
        return _pairing


def current_pairing_code(now: Optional[float] = None) -> Optional[PairingCode]:
    """当前仍未过期的配对码（没有则 ``None``）。

    v2 起配对码入口已下线，这里恒为 ``None``；保留只读查询是为了滚动升级期间
    老前端/诊断脚本调用不抛 ``AttributeError``。
    """
    service = _pairing
    if service is None:
        return None
    return service.current_code(now)


# --------------------------------------------------------------------------- #
# v2 允许移动设备远程连接（开关）
# --------------------------------------------------------------------------- #
def get_remote_enabled() -> bool:
    """本地「允许移动设备远程连接」开关（缺省 True，不联网）。"""
    return pairing_service().remote_enabled()


def set_remote_enabled(enabled: bool) -> dict[str, Any]:
    """写本地开关并上报中继；上报失败抛 :class:`PairingError`（本地值不回滚）。"""
    return pairing_service().set_remote_enabled(bool(enabled))


def sync_remote_enabled() -> dict[str, Any]:
    """启动时把本地开关值重报一次（对齐中继状态）。"""
    return pairing_service().sync_remote_enabled()


# --------------------------------------------------------------------------- #
# M4 已配对手机列表 / 解绑
# --------------------------------------------------------------------------- #
def list_paired_phones() -> list[PairedPhone]:
    """本机已配对的手机列表（走 ``GET /relay/pairing``）。失败抛 :class:`PairingError`。"""
    return pairing_service().list_phones()


def unpair_phone(phone_id: str) -> dict[str, Any]:
    """解除某台手机的配对（走 ``DELETE /relay/pairing/{phone_id}``）。失败抛 :class:`PairingError`。"""
    return pairing_service().unpair_phone(phone_id)


# --------------------------------------------------------------------------- #
# M3 可访问目录
# --------------------------------------------------------------------------- #
def allowed_roots() -> list[str]:
    """当前生效的文件隧道白名单目录（空列表 = 文件隧道禁用）。"""
    return relay_config.resolve_allowed_roots()


def root_store(root: Optional[Any] = None) -> relay_config.RelayRootStore:
    """托盘「可访问目录…」的读写句柄（环境变量接管等由托盘入口检查）。"""
    return relay_config.RelayRootStore(root)
