"""手机遥控中继接入层（M1：只做"打通"）。

对外只有两个入口：:func:`start_worker` / :func:`stop_worker`。
其余模块都是内部实现，包外不要直接 import —— 这一层的形状（线程、重连、状态）
随时会随 M2/M3 变化，收窄出口是为了以后能改。

M1 的范围（故意不做的见方案 §7.2）：只有一条链路
    手机 → 中继 → 本机 /ws → 后端跑 turn → stream_event 逐字回流
不做设备列表、不做文件隧道、不做托盘状态灯、不做多手机并发。
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from . import config as relay_config
from .connection import RelayWorker

log = logging.getLogger("dt.relay")

_worker: Optional[RelayWorker] = None
_lock = threading.Lock()

__all__ = ["start_worker", "stop_worker", "worker_status", "resolve_device_relay"]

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
) -> Optional[RelayWorker]:
    """启动遥控通道（幂等）。返回 ``None`` 表示没启用（地址未配置）。

    ``port_provider`` 必须是**每次调用都读当前端口**的可调用对象：后端端口在
    shell 托管模式下是 ephemeral 的，重启后可能变（``process.py:827`` 回读实际端口）。
    长连接不能吊在一个会变的数字上。
    """
    global _worker
    with _lock:
        if _worker is not None:
            return _worker
        worker = RelayWorker(
            port_provider=port_provider,
            platform_token_provider=platform_token_provider,
            tickets=tickets,
            base_provider=base_provider,
            stop_event=stop_event,
            loopback_token_provider=loopback_token_provider,
        )
        if not worker.start():
            return None
        _worker = worker
        log.info("遥控通道已启动：%s", relay_config.describe_device_relay())
        return worker


def stop_worker() -> None:
    global _worker
    with _lock:
        worker, _worker = _worker, None
    if worker is None:
        return
    try:
        worker.stop()
    except Exception:  # noqa: BLE001  退出路径不许抛
        log.exception("停止遥控通道失败（忽略）")
    log.info("遥控通道已停止")


def worker_status() -> str:
    """一行人类可读状态（M1 只进日志；M3 才接托盘状态灯）。"""
    worker = _worker
    if worker is None:
        return "未启动"
    state = worker.state
    if state.stopped_reason:
        return f"已停止（{state.stopped_reason}）"
    if worker.pod:
        return f"已连接 pod={worker.pod} attempts={state.attempts}"
    return f"连接中 attempts={state.attempts} last_delay={state.last_delay:.1f}s"
