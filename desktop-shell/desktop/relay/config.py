"""设备遥控中继（device relay）的运行时配置。

**命名隔离是硬要求**：``desktop/auth/config.py`` 里已有一个 ``relay_base``，它指的是
**LLM 网关**（默认 ``http://127.0.0.1:3000/v1``），配套的 ``normalize_relay()`` 会给地址
补 ``/v1``、做域名推导。设备遥控中继是另一回事（WS 长连接 + 换票），复用那个词会同时
触发三种故障：地址被改写（``https://host/v1`` → WS 打 ``/v1/ws/device`` 404）、本地覆盖
串到另一条通道、日志里的 source 撒谎。

所以本模块只做两件事：

1. 转出地址解析的**唯一实现** —— ``desktop/auth/config.py::resolve_device_relay()``，
   因为 ``endpoints.json`` 的读取逻辑在那一层，本模块不重复实现一套解析链；
2. 收拢中继运行时用到的其余开关（超时、退避、代理策略、本机回环地址），让业务代码
   不散落魔法数字。

配置优先级（高 → 低）：环境变量 ``DEVICE_RELAY_BASE`` > ``endpoints.json`` 的
``device_relay_base`` > 未配置（遥控通道不启用，只打一条日志，不弹窗）。
"""
from __future__ import annotations

from typing import Optional

from ..auth.config import (  # noqa: F401  转出给 relay 包内其他模块
    DEVICE_RELAY_ENV,
    DEVICE_RELAY_KEY,
    device_relay_base,
    resolve_device_relay,
    resolve_device_relay_http,
)

# --------------------------------------------------------------------------- #
# 代理策略：两条路必须一致
# --------------------------------------------------------------------------- #
# 换票走 urllib（受环境变量 HTTP(S)_PROXY 影响），长连接走 websockets（库默认
# proxy=True 也会读环境变量）。两条路各读一次、读到的可能不是同一个代理，症状是
# **"票换到了、WS 连不上"**——正是 desktop/process.py:43 记过的那个教训。
#
# M1 取 False：本机/内网中继直连，躲开 Clash 一类代理对 wss 的处理差异。
# 若将来要在企业代理后使用，只改这一个常量——换票的 opener 与 connect(proxy=...)
# 同时引用它，不允许任何一处单独写死。
USE_SYSTEM_PROXY = False


def proxy_arg():
    """``websockets.connect(proxy=...)`` 的取值。

    **实测坑（websockets 17.4）**：这个参数的类型是 ``str | True | None``，
    传 ``False`` 会抛 ``InvalidProxy: False isn't a valid proxy`` —— 文档/方案里写的
    ``proxy=False`` 在这个版本上是**建连直接失败**，不是"关闭代理"。关闭代理的正确
    写法是 ``None``。所以这里做一次翻译，让上层只认 ``USE_SYSTEM_PROXY`` 这一个布尔。
    """
    return True if USE_SYSTEM_PROXY else None

# --------------------------------------------------------------------------- #
# 时间参数（秒）
# --------------------------------------------------------------------------- #
# 建连握手超时。5s 与契约卡 §2.1 的 hello 超时同值：握手和 hello 都是一次网络往返
# 级别的事，超过 5s 基本可以判这次连接失败，退避重连比继续等更划算。
CONNECT_OPEN_TIMEOUT = 5.0
# relay.hello 等待上限。**可能永远不来**（中继在客户端没带 Sec-WebSocket-Protocol 时
# 静默放行、dev 旁路模式也可能省掉 hello），所以只把它当"这次连接是否可用"的判据，
# 不当"中继坏了"的判据。
HELLO_TIMEOUT = 5.0
# 心跳：中继侧 pong 超时会以 1011 关闭半开连接，客户端自己也要探活。
PING_INTERVAL = 20.0
PING_TIMEOUT = 20.0

# 换票 HTTP 超时（秒）。取 10s：换票是用户在等的一步，但不能因为平台抖一下就把
# 遥测/遥控线程永久挂住。
TICKET_TIMEOUT = 10.0

# access token 提前量（秒）：剩余寿命小于它就当过期，避免"发给中继时刚好过期"，
# 那种失败表现为握手 401，要多一次重连才能恢复。
ACCESS_SKEW = 120.0

# --------------------------------------------------------------------------- #
# 退避参数（秒）
# --------------------------------------------------------------------------- #
BACKOFF_START = 1.0
# 普通故障（1011 半开、网络抖动、EOF）的上限
BACKOFF_MAX = 30.0
# 过载（1013 慢消费者）的上限更高：立刻重连是二次自杀，必须比普通故障更慢地回来
BACKOFF_MAX_OVERLOAD = 60.0
# 没有平台登录态 / refresh 票也失效时，等用户登录的最长间隔
AUTH_WAIT = 60.0
# 本地 /ws 失联（后端重启中）时的重连间隔
LOOPBACK_RETRY = 1.0


def loopback_ws_url(port: int, token: str = "") -> str:
    """本机后端 turn v2.0 的 WS 地址。

    后端 ``unified_ws.py:44`` 的 ``@router.websocket("/ws")``；``AUTH_ENABLED=false``
    时免票（``api/routers/auth.py:619``），本地 shell 托管模式就是这个分支，所以默认
    不带 token。真的开了后端鉴权时，token 走 query（后端只认 query/cookie）。
    """
    base = f"ws://127.0.0.1:{int(port)}/ws"
    if token:
        from urllib.parse import quote

        return f"{base}?token={quote(token, safe='')}"
    return base


def describe_device_relay(root: Optional[object] = None) -> str:
    """给日志用的一句话描述（不含任何票据）。"""
    ws_base = resolve_device_relay(root)  # type: ignore[arg-type]
    if not ws_base:
        return f"未配置（{DEVICE_RELAY_ENV} / endpoints.json:{DEVICE_RELAY_KEY}）"
    return f"{ws_base}（proxy={USE_SYSTEM_PROXY}）"
