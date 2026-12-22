"""中继长连接：``websockets`` 的 **sync** API，跑在后台线程里。

选型是硬约束，不要改成 asyncio：这个 shell 是线程模型（主循环被 pystray/pywebview
占着，``asyncio`` 在整个 desktop-shell 里只出现 1 处），选 asyncio-only 的库等于在主
循环旁再架一个事件循环 —— "两个循环 + 一个托盘"是最容易出偶发卡死、且无法复现的形态。

三个必传参数（默认值在这条链路上全是错的，见 ``_connect`` 的注释）：
``additional_headers``（14.0 改名，写 ``extra_headers`` 直接 TypeError）、
``subprotocols=["relay.v1"]``（不传也能连上，但丢掉唯一能正面确认协商结果的字段）、
``proxy=False``（库默认 True 会自己读环境变量，与换票走出的代理可能不是同一个）。

关闭码分档、退避策略都是**纯函数**（:func:`plan_for_close` / :func:`next_backoff`），
单测直接打桩验，不需要真的连一次中继。
"""
from __future__ import annotations

import json
import logging
import queue
import random
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional
from urllib.parse import quote

from . import config as relay_config
from .bridge import TurnBridge
from .file_tunnel import FileTunnel
from .tickets import RelayAuthRequired, RelayTicketError, RelayTicketManager

log = logging.getLogger("dt.relay.connection")

SUB_PROTOCOL = "relay.v1"
# relay.* 是中继的控制命名空间（hello/presence/error/slow_consumer），
# 其余一律是"业务帧"，原样转给本机 /ws（契约卡 §0 铁律 1）。
NAMESPACE = "relay."
# 发送队列上限：中继慢的时候宁可丢最旧的帧，也不要让内存无界增长。
# 丢帧不会丢语义 —— 手机重连后会带 after_seq 让后端从 turn_events 重放。
_OUTBOX_MAX = 512
# 不可丢弃帧（文件隧道 head/body/err 等）在队列满时的最长阻塞入队时间
_OUTBOX_PUT_TIMEOUT = 5.0


class CloseAction(str, Enum):
    STOP = "stop"                      # 不重连（用户主动、鉴权被拒、被顶号、协议错误）
    RECONNECT_NOW = "reconnect_now"    # 立刻重连，不退避（1001 优雅停机）
    RECONNECT_BACKOFF = "reconnect_backoff"  # 退避后重连


@dataclass
class CloseInfo:
    """一次连接的生命周期结论，供 :func:`plan_for_close` 决策与日志取证。"""

    code: Optional[int] = None
    reason: str = ""
    error: str = ""
    handshake_status: int = 0     # 握手期 HTTP 状态（401/403/429），非握手失败为 0
    hello_seen: bool = False
    frames_in: int = 0
    frames_out: int = 0
    subprotocol: str = ""

    def summary(self) -> str:
        parts = [f"close={self.code if self.code is not None else 'eof'}"]
        if self.reason:
            parts.append(f"reason={self.reason[:120]}")
        if self.handshake_status:
            parts.append(f"handshake={self.handshake_status}")
        if self.hello_seen:
            parts.append("hello=ok")
        if self.error:
            parts.append(f"error={self.error[:200]}")
        parts.append(f"in={self.frames_in} out={self.frames_out}")
        return " ".join(parts)


# --------------------------------------------------------------------------- #
# 关闭码 → 动作（契约卡 §6 的最简版，逐条对应）
# --------------------------------------------------------------------------- #
_STOP_CODES = {
    1000,  # 正常关闭（用户主动）
    1002,  # 协议错误
    1008,  # 策略违规（上送 relay.*／鉴权失败）—— 停了改代码/换票后重来
    1009,  # 单帧超 1 MiB —— 按本期的字段不可能触发，触发就是 bug
    4001,  # 同设备新连接顶掉旧连接
    4003,  # 配对已失效 —— 不换票，去重新配对
    4008,  # 子协议版本不认识（握手期 X-Relay-Close-Code）—— 升级客户端
    4029,  # 该电脑手机数已满
}
_RECONNECT_NOW_CODES = {1001}
_RECONNECT_BACKOFF_CODES = {1011, 1013}


def plan_for_close(code: Optional[int]) -> CloseAction:
    """关闭码分档。``None`` = 没收到 close 帧（EOF / 建连失败），按可恢复处理。"""
    if code in _STOP_CODES:
        return CloseAction.STOP
    if code in _RECONNECT_NOW_CODES:
        return CloseAction.RECONNECT_NOW
    # 1011 / 1013 / 未知码 / EOF：都退避重连。未知码按可恢复处理是保守选择：
    # 中继加新码时宁可多重连几次，也不要让用户的手机通道永久失效。
    return CloseAction.RECONNECT_BACKOFF


def next_backoff(current: float, code: Optional[int]) -> float:
    """下一次退避时长（不含 jitter）。

    ``1013``（过载/慢消费者）乘得更狠、上限更高：立刻重连是二次自杀，
    中继刚因为写不过来把我们踢掉，1 秒后回去只会再被踢一次。
    """
    delay = max(float(current or relay_config.BACKOFF_START), relay_config.BACKOFF_START)
    if code == 1013:
        return min(delay * 2.0, relay_config.BACKOFF_MAX_OVERLOAD)
    return min(delay * 1.7, relay_config.BACKOFF_MAX)


def _jitter(delay: float) -> float:
    """±20% 抖动：多台电脑/多 Pod 同时被踢时避免同一秒回来。"""
    if delay <= 0:
        return 0.0
    return delay * random.uniform(0.8, 1.2)


# --------------------------------------------------------------------------- #
# 握手失败时的关闭码（X-Relay-Close-Code）
# --------------------------------------------------------------------------- #
# 中继 ws/HandshakeGuardFilter.java 在拒绝握手时刻意加了响应头，目的就是让客户端的
# WS 错误处理能直接按关闭码分档：
#   * 准入限速超限 ⇒ HTTP 429 + X-Relay-Close-Code: 1013 + Retry-After: 1
#   * 子协议版本不认识 ⇒ HTTP 400 + X-Relay-Close-Code: 4008
# 只读 HTTP 状态码的话，4008 是"每 30s 空转一次"的死代码，1013 会走普通退避
# （1.7x/上限 30s）而不是过载退避（2x/上限 60s）。
def parse_close_code(value: object) -> Optional[int]:
    """把 ``X-Relay-Close-Code`` 头值解析成 int；非法/越界返回 ``None``。"""
    if value is None:
        return None
    try:
        code = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if code < 1000 or code > 4999:
        return None
    return code


def close_code_from_headers(headers: object) -> Optional[int]:
    """从握手失败响应的头里读 ``X-Relay-Close-Code``（拿不到返回 ``None``）。

    ``headers`` 是 ``websockets`` 的 ``Headers``（大小写不敏感），也容忍普通 dict。
    """
    if headers is None:
        return None
    raw = None
    try:
        raw = headers.get("X-Relay-Close-Code")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001  没有 .get 的怪对象直接当没有
        return None
    if raw is None:
        try:
            raw = headers.get("x-relay-close-code")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            return None
    return parse_close_code(raw)


# --------------------------------------------------------------------------- #
# 单次连接
# --------------------------------------------------------------------------- #
class RelaySubprotocolError(RuntimeError):
    """没协商到 relay.v1。

    中继在客户端完全没带 ``Sec-WebSocket-Protocol`` 时**静默按 v1 处理**，只打一条
    WARN（``ws/RelaySubProtocols.java:17``）。所以"能连上"证明不了头带对了 ——
    ``ws.subprotocol`` 是唯一能正面确认的东西，这里必须断言。
    """


class RelayConnection:
    """一次可用的中继连接（建连 → 等 hello → 转发 → 按关闭码收尾）。

    ``run_once()`` 只跑**一次**连接的生命周期，重连策略由 :class:`RelayWorker` 决定：
    把"连接"和"重连策略"分开，策略才能被单测直接验（不需要真连中继）。
    """

    def __init__(
        self,
        *,
        tickets: RelayTicketManager,
        base_provider: Callable[[], str] = relay_config.resolve_device_relay,
        on_business_frame: Optional[Callable[[str], None]] = None,
        on_tunnel_frame: Optional[Callable[[dict], bool]] = None,
        open_timeout: float = relay_config.CONNECT_OPEN_TIMEOUT,
        hello_timeout: float = relay_config.HELLO_TIMEOUT,
    ) -> None:
        self._tickets = tickets
        self._base_provider = base_provider
        self._on_business_frame = on_business_frame or (lambda _raw: None)
        # relay.http.* 帧（M3 文件隧道）交给它处理；None = 未启用（帧只记日志丢弃）
        self._on_tunnel_frame = on_tunnel_frame
        # websockets 17.4 的 proxy 只接受 str/True/None；False 会抛 InvalidProxy。
        # 这里统一走 config.proxy_arg()，保证与换票的 opener 同一个策略。
        self._proxy = relay_config.proxy_arg()
        self._open_timeout = open_timeout
        self._hello_timeout = hello_timeout
        self._outbox: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=_OUTBOX_MAX)
        self._ws = None
        self._stop = threading.Event()
        self._frames_out = 0
        self.hello_seen = False
        self.pod = ""
        self.conn_id = ""

    # -- 供 bridge / worker 调用的发送口 ----------------------------------- #
    def send_frame(self, text: str, *, droppable: bool = True) -> bool:
        """把一帧文本放进发送队列。未连接时返回 False。

        ``droppable=True``（业务/控制帧）：队列满时丢最旧一帧再塞最新，**塞成功
        返回 True**（旧实现塞成功后仍返回 False，让调用方误判为发送失败）。
        ``droppable=False``（文件隧道帧）：绝不能静默丢——队列满时带超时阻塞
        ``put``（最多 5s），仍失败才返回 False，让该流明确中止/报错。
        """
        if self._ws is None:
            return False
        if droppable:
            try:
                self._outbox.put_nowait(text)
                return True
            except queue.Full:
                # 慢消费者：丢掉最旧的一帧，把最新的塞进去。语义上安全——手机靠
                # after_seq 重放，不靠"桌面保证每一帧都送达"。
                try:
                    self._outbox.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._outbox.put_nowait(text)
                    log.debug("relay 发送队列已满，丢弃最旧一帧后已塞入最新帧")
                    return True
                except queue.Full:
                    log.debug("relay 发送队列已满且塞入最新帧失败")
                    return False
        try:
            self._outbox.put(text, timeout=_OUTBOX_PUT_TIMEOUT)
            return True
        except queue.Full:
            log.warning(
                "relay 发送队列已满，不可丢弃帧等待 %.1fs 仍未入队，判为失败",
                _OUTBOX_PUT_TIMEOUT,
            )
            return False

    def stop(self) -> None:
        """请求停止当前连接（关闭 ws，让 ``for raw in ws`` 立刻结束）。"""
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close(code=1000, reason="client shutdown")
            except Exception:  # noqa: BLE001
                pass

    # -- 单次连接 ---------------------------------------------------------- #
    def run_once(self) -> CloseInfo:
        info = CloseInfo()
        base = (self._base_provider() or "").rstrip("/")
        if not base:
            info.error = "device_relay_base 未配置"
            return info

        try:
            ticket = self._tickets.ensure_fresh()
        except (RelayAuthRequired, RelayTicketError) as exc:
            info.error = f"换票失败：{exc}"
            return info

        device_id = ticket.device_id or self._tickets.device_id
        url = f"{base}/ws/device?d={quote(device_id, safe='')}"
        self._stop.clear()
        self._drain_outbox()

        try:
            ws = self._connect(url, ticket.access_token)
        except _HandshakeRejected as exc:
            info.handshake_status = exc.status
            info.code = exc.close_code
            if exc.close_code is not None:
                info.error = (
                    f"握手被拒（HTTP {exc.status}，X-Relay-Close-Code={exc.close_code}）"
                )
                log.warning(
                    "中继握手被拒：HTTP %s X-Relay-Close-Code=%s → 按关闭码 %s 分档处理",
                    exc.status,
                    exc.close_code,
                    plan_for_close(exc.close_code).value,
                )
            else:
                info.error = f"握手被拒（HTTP {exc.status}）"
            if exc.status in (401, 403):
                # 票可能刚好过期/被撤销：标失效，下次连接前会重新换票
                self._tickets.invalidate_access()
            return info
        except Exception as exc:  # noqa: BLE001  网络类错误一律按"这次失败"处理
            info.error = f"{type(exc).__name__}: {exc}"
            log.debug("中继建连失败：%s", url, exc_info=True)
            return info

        info.subprotocol = ws.subprotocol or ""
        info.hello_seen = False
        pump: Optional[threading.Thread] = None
        try:
            # 用 with 管理连接：websockets 17.x 起 connect() 要求作为上下文管理器使用
            # （否则发 DeprecationWarning，且清理路径不受控）。
            with ws:
                if ws.subprotocol != SUB_PROTOCOL:
                    raise RelaySubprotocolError(
                        f"协商到的是 {ws.subprotocol!r}，期望 {SUB_PROTOCOL!r}"
                        "（多半是客户端没带 Sec-WebSocket-Protocol）"
                    )

                self._ws = ws
                if not self._await_hello(ws, info):
                    # hello 可能永远不来（dev 旁路/客户端没带子协议头）。5 秒没来就判
                    # 这次连接不可用，走退避重连；但**不**据此认为中继坏了。
                    info.error = info.error or f"{self._hello_timeout:.0f}s 内没等到 relay.hello"
                    return info

                pump = threading.Thread(
                    target=self._pump_outbox, args=(ws,), name="dt-relay-send", daemon=True
                )
                pump.start()

                try:
                    for raw in ws:  # 阻塞式迭代：与 shell 的线程模型同构
                        if isinstance(raw, (bytes, bytearray)):
                            log.warning("中继发来二进制帧，本期不支持，已丢弃（%d 字节）", len(raw))
                            continue
                        info.frames_in += 1
                        self._dispatch(raw)
                except Exception as exc:  # noqa: BLE001  ConnectionClosed 及其它
                    code = getattr(getattr(exc, "rcvd", None), "code", None)
                    if code is not None:
                        info.code = code
                        info.reason = str(getattr(getattr(exc, "rcvd", None), "reason", "") or "")
                    elif type(exc).__name__ != "ConnectionClosedOK":
                        info.error = info.error or f"{type(exc).__name__}: {exc}"
                    if type(exc).__name__ not in {"ConnectionClosed", "ConnectionClosedOK",
                                                  "ConnectionClosedError"}:
                        if not self._stop.is_set():
                            log.debug("中继接收循环异常", exc_info=True)
        finally:
            self._ws = None
            try:
                self._outbox.put_nowait(None)
            except queue.Full:
                pass
            if pump is not None:
                pump.join(timeout=1.0)
            self._drain_outbox()
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
            info.frames_out = self._frames_out
        return info

    # -- 内部 -------------------------------------------------------------- #
    def _connect(self, url: str, access_token: str):
        """建连。延迟导入 ``websockets``：打包漏了 hiddenimports 时，壳仍然能起来
        （只是遥控不可用并打一条日志），而不是 import 阶段整个桌面端崩掉。"""
        try:
            from websockets.exceptions import InvalidStatus
            from websockets.sync.client import connect
        except ImportError as exc:  # pragma: no cover - 打包缺依赖时的兜底
            raise RuntimeError(
                "缺少 websockets 依赖（检查 build/*.spec 的 hiddenimports 是否含 "
                "'websockets' 与 'websockets.sync.client'）"
            ) from exc

        try:
            return connect(
                url,
                # 名字是 additional_headers（14.0 起），不是 extra_headers，写错直接 TypeError。
                # 中继强制这个头（AccessTokenHandshakeAuthenticator），不放 query（网关日志会记 query）。
                additional_headers={"Authorization": f"Bearer {access_token}"},
                subprotocols=[SUB_PROTOCOL],
                # 默认 True 会自己读环境变量里的代理，与换票走出的代理可能不是同一个
                # → "票换到了、WS 连不上"。必须与 tickets.py 用同一个开关。
                # 注意 17.4 的 proxy 不接受 False（会抛 InvalidProxy），关代理要传 None。
                proxy=self._proxy,
                open_timeout=self._open_timeout,
                ping_interval=relay_config.PING_INTERVAL,
                ping_timeout=relay_config.PING_TIMEOUT,
                # max_size 保持默认 1048576：正好等于中继单帧上限。调小 = 自己触发 1009；
                # 调大 = 接受中继永远不会发的帧。
            )
        except InvalidStatus as exc:
            response = getattr(exc, "response", None)
            status = int(getattr(response, "status_code", 0) or 0)
            close_code = close_code_from_headers(getattr(response, "headers", None))
            raise _HandshakeRejected(status, close_code) from exc

    def _await_hello(self, ws, info: CloseInfo) -> bool:
        """等 ``relay.hello``（默认 5s）。期间到达的业务帧照常转发。"""
        deadline = time.monotonic() + self._hello_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                raw = ws.recv(timeout=remaining)
            except TimeoutError:
                return False
            if isinstance(raw, (bytes, bytearray)):
                continue
            info.frames_in += 1
            try:
                payload = json.loads(raw)
            except ValueError:
                log.warning("中继帧不是合法 JSON，已丢弃")
                continue
            if isinstance(payload, dict) and payload.get("type") == "relay.hello":
                self.hello_seen = True
                self.pod = str(payload.get("pod") or "")
                self.conn_id = str(payload.get("conn_id") or "")
                # pod 是本期唯一能拿到的"我在哪个中继节点"信息，必须进日志（M1 不做状态灯）
                log.info(
                    "中继已连通：pod=%s conn_id=%s server_time=%s",
                    self.pod or "-", self.conn_id or "-", payload.get("server_time"),
                )
                info.hello_seen = True
                return True
            self._dispatch_payload(raw, payload)

    def _dispatch(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except ValueError:
            log.warning("中继帧不是合法 JSON（%d 字节），已丢弃", len(raw))
            return
        self._dispatch_payload(raw, payload)

    def _dispatch_payload(self, raw: str, payload: object) -> None:
        if not isinstance(payload, dict):
            log.warning("中继帧不是 JSON 对象，已丢弃")
            return
        frame_type = str(payload.get("type") or "")
        if not frame_type.startswith(NAMESPACE):
            # 业务帧原样透传（不解析、不改写、不裁剪）
            self._on_business_frame(raw)
            return
        if frame_type == "relay.presence":
            log.info("presence: online=%s pod=%s", payload.get("online"), payload.get("pod"))
            return
        if frame_type == "relay.error":
            # 收到不要断连：它只表示"这一帧没送到"
            log.warning(
                "relay.error: code=%s detail=%s",
                payload.get("code"), str(payload.get("detail") or "")[:200],
            )
            return
        if frame_type == "relay.slow_consumer":
            # 预告别：紧接着就是 1013。退避由 plan_for_close 决定（1013 → 拉长退避）
            log.warning(
                "relay.slow_consumer: dropped_frames=%s dropped_bytes=%s（随后会 1013 关闭）",
                payload.get("dropped_frames"), payload.get("dropped_bytes"),
            )
            return
        if frame_type.startswith("relay.http."):
            # M3 文件隧道：只有这一段前缀投给 FileTunnel；其余 relay.*（hello/error/
            # slow_consumer/presence）行为不变，仍然只记日志。
            handler = self._on_tunnel_frame
            if handler is not None and handler(payload):
                return
            log.debug("收到无人处理的文件隧道帧：%s", frame_type)
            return
        log.debug("收到未处理的中继帧：%s", frame_type)

    def _pump_outbox(self, ws) -> None:
        while not self._stop.is_set():
            try:
                text = self._outbox.get(timeout=0.2)
            except queue.Empty:
                continue
            if text is None:
                break
            try:
                ws.send(text)
                self._frames_out += 1
            except Exception:  # noqa: BLE001  连接已断，交给主循环收尾
                break

    def _drain_outbox(self) -> None:
        while True:
            try:
                self._outbox.get_nowait()
            except queue.Empty:
                return


class _HandshakeRejected(Exception):
    def __init__(self, status: int, close_code: Optional[int] = None) -> None:
        super().__init__(f"handshake rejected: HTTP {status} close_code={close_code}")
        self.status = status
        # 中继在握手失败响应头 X-Relay-Close-Code 里给的语义关闭码（4008 / 1013）
        self.close_code = close_code


# --------------------------------------------------------------------------- #
# 重连策略 + 编排
# --------------------------------------------------------------------------- #
@dataclass
class RelayWorkerState:
    attempts: int = 0
    connected_once: bool = False
    last_close: Optional[CloseInfo] = None
    last_delay: float = 0.0
    stopped_reason: str = ""
    notes: list[str] = field(default_factory=list)


class RelayWorker:
    """把「换票 + 长连接 + 本地桥接」串起来，跑在一个后台线程里。

    生命周期要求（M1）：进程起来就尝试连；失败**不阻塞 UI**、按退避重试、
    **只打日志不弹窗**。地址没配置时直接退出线程（那是配置缺失，不是故障，
    反复重试只会刷日志）。
    """

    def __init__(
        self,
        *,
        port_provider: Callable[[], int],
        platform_token_provider: Optional[Callable[[], str]] = None,
        tickets: Optional[RelayTicketManager] = None,
        base_provider: Callable[[], str] = relay_config.resolve_device_relay,
        stop_event: Optional[threading.Event] = None,
        loopback_token_provider: Optional[Callable[[], str]] = None,
        roots_provider: Optional[Callable[[], list[str]]] = None,
        on_remote_activity: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self._tickets = tickets or RelayTicketManager(
            platform_token_provider=platform_token_provider
        )
        self._base_provider = base_provider
        self._stop = stop_event or threading.Event()
        # bridge 用**独立**的停止事件：STOP 分支里只停 bridge/tunnel，不污染 worker 自己的
        # _stop（否则同一个 worker 对象被复用/测试注入同一个 stop_event 时会立刻退出）。
        self._bridge_stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.state = RelayWorkerState()

        self._connection = RelayConnection(
            tickets=self._tickets,
            base_provider=base_provider,
            on_business_frame=self._on_relay_frame,
            on_tunnel_frame=self._on_tunnel_frame,
        )
        # M3 文件隧道：复用同一条 /ws/device 连接与同一份票管理器（同一份单飞闸门）。
        # 隧道帧走 droppable=False（队列满时阻塞入队而不是被丢弃，避免 seq_gap / 等 60s）。
        self._tunnel = FileTunnel(
            send_to_relay=self._send_tunnel_frame,
            tickets=self._tickets,
            roots_provider=roots_provider,
            stop_event=self._stop,
        )
        self._bridge = TurnBridge(
            port_provider=port_provider,
            send_to_relay=self._connection.send_frame,
            stop_event=self._bridge_stop,
            token_provider=loopback_token_provider,
            on_activity=on_remote_activity,
        )

    # -- 对外 -------------------------------------------------------------- #
    def start(self) -> bool:
        if self._thread is not None:
            return True
        base = (self._base_provider() or "").strip()
        if not base:
            log.warning(
                "device_relay_base 未配置：手机遥控通道未启用"
                "（设 %s 或 endpoints.json 的 %s）",
                relay_config.DEVICE_RELAY_ENV, relay_config.DEVICE_RELAY_KEY,
            )
            return False
        self._bridge.start()
        self._thread = threading.Thread(target=self._run, name="dt-relay", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        try:
            self._tunnel.stop(timeout=1.0)
        except Exception:  # noqa: BLE001  退出路径不许抛
            log.debug("停止文件隧道异常（忽略）", exc_info=True)
        self._connection.stop()
        self._bridge.stop()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        """后端线程还活着吗 —— ``start_worker`` 靠它识别"已 STOP 的死 worker"并重建。
        收到 4001/4003/4029/4008 后线程会 return，此时入口若只管 ``_worker is not None``
        就会永远返回这个死对象（遥控永久不可用，只能重启 App）。"""
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def pod(self) -> str:
        return self._connection.pod

    @property
    def tickets(self) -> RelayTicketManager:
        """与连接/文件隧道共用的票管理器（配对码申领也复用它，保持单飞换票）。"""
        return self._tickets

    @property
    def tunnel(self) -> FileTunnel:
        return self._tunnel

    def _send_tunnel_frame(self, text: str) -> bool:
        """文件隧道帧的发送口：不可丢弃语义（队列满时阻塞等待而非静默丢帧）。"""
        return self._connection.send_frame(text, droppable=False)

    # -- 内部 -------------------------------------------------------------- #
    def _on_relay_frame(self, raw: str) -> None:
        """中继 → 本机 /ws。业务帧原样交给 bridge（它只补/校验 protocol_version）。"""
        if not self._bridge.offer(raw):
            log.debug("本机后端未就绪，丢弃一帧（手机重连后会按 after_seq 重放）")

    def _on_tunnel_frame(self, payload: dict) -> bool:
        """``relay.http.*`` 帧交给文件隧道（非阻塞：只入队/改状态，不在读循环里做 IO）。"""
        return self._tunnel.handle_frame(payload)

    def _run(self) -> None:
        delay = relay_config.BACKOFF_START
        while not self._stop.is_set():
            try:
                info = self._connection.run_once()
            except RelayAuthRequired as exc:
                self.state.notes.append(f"auth: {exc}")
                log.info("遥控通道等待登录态：%s（%ds 后重试）", exc, int(relay_config.AUTH_WAIT))
                self._sleep(relay_config.AUTH_WAIT)
                continue
            except Exception as exc:  # noqa: BLE001  绝不让后台线程把进程带走
                log.warning("中继连接异常：%s: %s", type(exc).__name__, exc)
                log.debug("中继连接异常详情", exc_info=True)
                info = CloseInfo(error=f"{type(exc).__name__}: {exc}")

            self.state.last_close = info
            self.state.attempts += 1
            if info.hello_seen:
                self.state.connected_once = True

            # 无论接下来是 STOP / RECONNECT_NOW / BACKOFF，这条 WS 都已经结束了：
            # 中继的 relay.http.cancel 不会再到，在途文件流必须立刻中止并释放槽位，
            # 否则线程永远卡在等 ack，约 16 次后 too_many_streams 永久不可用。
            try:
                self._tunnel.abort_streams(
                    f"connection_closed:{info.code if info.code is not None else 'eof'}"
                )
            except Exception:  # noqa: BLE001  收尾路径不许抛
                log.debug("中止文件流异常（忽略）", exc_info=True)

            action = plan_for_close(info.code)
            if action is CloseAction.STOP:
                self.state.stopped_reason = info.summary()
                log.warning("中继连接结束且不重连：%s", info.summary())
                if info.code == 4003:
                    # 配对已失效：scopes 回落缓存必须清掉，否则重新配对后仍用旧授权
                    self._tunnel.invalidate_auth()
                    log.info("配对已失效（4003）：已清空 scopes 缓存，等待重新配对")
                # 连接已结束且不再重连：在途文件流与本地桥接一起收尾，别留悬空线程/句柄
                try:
                    self._tunnel.stop(timeout=1.0)
                except Exception:  # noqa: BLE001  收尾路径不许抛
                    log.debug("停止文件隧道异常（忽略）", exc_info=True)
                try:
                    self._bridge.stop()
                except Exception:  # noqa: BLE001
                    log.debug("停止桥接异常（忽略）", exc_info=True)
                return

            if action is CloseAction.RECONNECT_NOW:
                # 1001 = 服务端要去别处（优雅停机）：立刻重连，**不退避**
                delay = relay_config.BACKOFF_START
                self.state.last_delay = 0.0
                log.info("中继要求换节点（1001），立刻重连：%s", info.summary())
                continue

            wait = _jitter(delay)
            self.state.last_delay = wait
            log.info(
                "中继连接断开，%.1fs 后重连（第 %d 次）：%s",
                wait, self.state.attempts, info.summary(),
            )
            self._sleep(wait)
            delay = next_backoff(delay, info.code)

    def _sleep(self, seconds: float) -> None:
        """可被 stop() 打断的 sleep（不要用 time.sleep，否则退出要等满一个退避周期）。"""
        if seconds <= 0:
            return
        self._stop.wait(seconds)
