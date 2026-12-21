"""业务帧桥接：中继 ⇄ 本机后端 ``/ws``（turn v2.0）。

三条边界（照契约卡与方案 §3.2/§3.3，这里不重新发明）：

1. **原样透传 + 一个来源标记**：业务帧的字段名、字段数默认一个都不改。桥接层只允许
   两处改动：缺 ``protocol_version`` 时补 ``2.0``——后端强制要求它，少了整帧被拒；
   给手机提交回合的两类命令（``start_turn`` / ``message``）补协议显式字段
   ``"client_source": "phone"``——后端据此把"这条用户消息来自手机"写进消息元数据，
   桌面端历史记录才画得出手机图标。除这两个协议字段外**不加任何自己的键**：后端
   ``extra="forbid"``，多一个未声明的字段整帧被拒，报的还是校验错误，看不出是自己
   的锅。
2. **``after_seq`` 是 exclusive**（``seq > after_seq``）：``after_seq=5`` 的意思是
   "5 我收到了，从 6 开始给我"。重放由**后端**执行
   （``sqlite_store.py:1899/1993`` 的 ``WHERE turn_id = ? AND seq > ?``），
   桥接只负责把 ``subscribe_turn`` 原样递过去，然后把它吐出来的事件原样递回去。
   写成本层 inclusive 的症状是"重连后同一句出现两遍"，不报错，只在用户眼里出现。
3. **不维护订阅状态机**：一次 ``subscribe_turn`` = 一次静态查表重放 + 继续推。
   手机重连后自己带 ``turn_id`` 与 ``lastSeq``，桌面侧不需要记住"这个手机在看哪个 turn"。

后端重启 → 本地 ``/ws`` 断 → 重建连接。重建的代价是手机侧重发
``subscribe_turn{after_seq}``，不是重放整段历史。
"""
from __future__ import annotations

import collections
import json
import logging
import queue
import threading
import time
from typing import Any, Callable, Optional

from . import config as relay_config

log = logging.getLogger("dt.relay.bridge")

NAMESPACE = "relay."
# 只做文档与单测锚点：after_seq 的语义是 exclusive，任何实现都不许写成 seq >= after_seq
AFTER_SEQ_EXCLUSIVE = True
# 中继 → 后端的排队上限。后端短暂卡顿时宁可丢帧（手机靠 after_seq 重放），
# 也不要把内存拖爆。
_INBOUND_MAX = 256

# M5-1 命令帧保底：断线期间缓存命令（start_turn/message/cancel_turn），连上后先发；
# 并用幂等键（client_submission_id / command_id）在时间窗内去重，避免重复重放被执行两次。
_PENDING_COMMAND_MAX = 64
_RECENT_ID_MAX = 1024
_RECENT_ID_TTL = 600.0
_COMMAND_TYPES = {"start_turn", "message", "cancel_turn"}
# 中继上送的这两类命令会在后端落一条用户消息行；它们带上手机来源标记。
_PHONE_SOURCE_TYPES = {"start_turn", "message"}


def _command_identity(raw: str) -> Optional[str]:
    """命令帧的幂等键；不是命令帧 / 没有幂等键时返回 ``None``（按普通帧处理）。"""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    frame_type = payload.get("type")
    if not isinstance(frame_type, str) or frame_type not in _COMMAND_TYPES:
        return None
    if frame_type in ("start_turn", "message"):
        cid = payload.get("client_submission_id")
    else:
        cid = payload.get("command_id")
    if isinstance(cid, str) and cid.strip():
        return cid
    return None


def prepare_for_backend(raw: str) -> Optional[str]:
    """把中继来的业务帧整理成后端能接受的样子。

    只补协议字段：缺 ``protocol_version`` 时补 ``2.0``；``start_turn`` / ``message``
    帧补 ``client_source="phone"``（后端 ``TurnRequest`` 的显式字段，用来在历史消息里
    标出"来自手机"）。其余字段原样保留。

    返回 ``None`` 表示这帧不该进后端：非法 JSON / 非对象 / ``relay.*`` 保留命名空间。
    """
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        log.warning("转发前发现非法 JSON（%d 字节），已丢弃", len(raw or ""))
        return None
    if not isinstance(payload, dict):
        log.warning("转发前发现非 JSON 对象，已丢弃")
        return None
    frame_type = str(payload.get("type") or "")
    if frame_type.startswith(NAMESPACE):
        # 手机侧白名单是空集（PHONE_MAY_SEND = Set.of()），上送 relay.* 会被中继 1008。
        # 走到这里说明链路有问题，记一条 warn，但不要塞给后端。
        log.warning("收到不该出现的保留帧 %s，已丢弃", frame_type)
        return None
    changed = False
    if not payload.get("protocol_version"):
        # 校验：缺失时补 2.0（后端只认 "2.0"）。
        payload["protocol_version"] = "2.0"
        changed = True
    if frame_type in _PHONE_SOURCE_TYPES and payload.get("client_source") != "phone":
        # 中继上送的业务帧都来自已配对的手机：给会落用户消息行的命令打来源标记。
        payload["client_source"] = "phone"
        changed = True
    if not changed:
        # 已经合规的帧直接回原文：不重新序列化 = 连键顺序/浮点格式都不动，
        # "原样透传"落到字节层面（手机发的 JSON 就是后端收到的 JSON）。
        return raw
    return json.dumps(payload, ensure_ascii=False)


class TurnBridge:
    """本机 ``ws://127.0.0.1:<backend_port>/ws`` 的客户端（后台线程）。

    只做两件事：把中继来的业务帧写进去、把后端吐出来的每一帧原样交给中继。
    """

    def __init__(
        self,
        *,
        port_provider: Callable[[], int],
        send_to_relay: Callable[[str], bool],
        stop_event: Optional[threading.Event] = None,
        token_provider: Optional[Callable[[], str]] = None,
        open_timeout: float = 3.0,
    ) -> None:
        self._port_provider = port_provider
        self._send_to_relay = send_to_relay
        self._stop = stop_event or threading.Event()
        self._token_provider = token_provider
        self._open_timeout = open_timeout
        self._outbox: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=_INBOUND_MAX)
        self._connected = threading.Event()
        self._ws = None
        self._thread: Optional[threading.Thread] = None
        self._dropped = 0
        self._pending_cmds: "collections.deque[str]" = collections.deque()
        self._recent_ids: "collections.OrderedDict[str, float]" = collections.OrderedDict()
        self._cmd_lock = threading.Lock()

    # -- 对外 -------------------------------------------------------------- #
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="dt-relay-bridge", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        with self._cmd_lock:
            self._pending_cmds.clear()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def offer(self, raw: str) -> bool:
        """中继来的业务帧入队。

        命令帧（带幂等键的 start_turn/message/cancel_turn）：已发过（TTL 内）直接
        返回 True 吞掉重复重放；否则入 ``_pending_cmds``（**不要求已连接**，断线期间
        先缓存，连上后由 :meth:`_pump_inbound` 依序补发）。
        普通帧：后端没连上时返回 False（丢弃并计数），行为保持不变。
        """
        cid = _command_identity(raw)
        if cid is not None:
            now = time.monotonic()
            with self._cmd_lock:
                self._purge_recent_locked(now)
                if cid in self._recent_ids:
                    log.debug("重复命令帧已忽略 cid=%s", cid)
                    return True
                while len(self._pending_cmds) >= _PENDING_COMMAND_MAX:
                    self._pending_cmds.popleft()
                    self._dropped += 1
                    log.warning("命令队列满，丢弃最旧一条")
                self._pending_cmds.append(raw)
            return True
        if not self._connected.is_set():
            self._dropped += 1
            return False
        try:
            self._outbox.put_nowait(raw)
            return True
        except queue.Full:
            self._dropped += 1
            return False

    # -- 命令幂等 / 保底队列辅助 ------------------------------------------- #
    def _purge_recent_locked(self, now: float) -> None:
        cutoff = now - _RECENT_ID_TTL
        while self._recent_ids:
            oldest_cid, ts = next(iter(self._recent_ids.items()))
            if ts < cutoff:
                self._recent_ids.popitem(last=False)
            else:
                break

    def _remember(self, cid: str) -> bool:
        """记下已发命令的幂等键；TTL 内已存在（重复）返回 False。"""
        now = time.monotonic()
        with self._cmd_lock:
            self._purge_recent_locked(now)
            if cid in self._recent_ids:
                return False
            self._recent_ids[cid] = now
            while len(self._recent_ids) > _RECENT_ID_MAX:
                self._recent_ids.popitem(last=False)
            return True

    def _is_recent(self, cid: Optional[str]) -> bool:
        if not cid:
            return False
        now = time.monotonic()
        with self._cmd_lock:
            self._purge_recent_locked(now)
            return cid in self._recent_ids

    def _flush_pending_commands(self, ws) -> bool:
        """把 ``_pending_cmds`` 依序发完；发送异常把当前条目放回队首并返回 False。"""
        while not self._stop.is_set():
            with self._cmd_lock:
                if not self._pending_cmds:
                    return True
                raw = self._pending_cmds.popleft()
            prepared = prepare_for_backend(raw)
            if prepared is None:
                continue  # 非法帧/保留命名空间：丢弃且不记幂等键
            cid = _command_identity(raw)
            if self._is_recent(cid):
                continue  # 同命令的重复待发条目：已发过，丢弃
            try:
                ws.send(prepared)
            except Exception:  # noqa: BLE001  发失败：放回队首，下次重连再发
                with self._cmd_lock:
                    self._pending_cmds.appendleft(raw)
                return False
            if cid is not None:
                self._remember(cid)
        return True

    # -- 内部 -------------------------------------------------------------- #
    def _run(self) -> None:
        delay = relay_config.LOOPBACK_RETRY
        while not self._stop.is_set():
            port = 0
            try:
                port = int(self._port_provider() or 0)
            except (TypeError, ValueError):
                port = 0
            if not port:
                self._stop.wait(1.0)
                continue

            token = ""
            if self._token_provider is not None:
                try:
                    token = self._token_provider() or ""
                except Exception:  # noqa: BLE001
                    token = ""
            url = relay_config.loopback_ws_url(port, token)

            try:
                ws_cm = self._open(url)
            except Exception as exc:  # noqa: BLE001  后端还在起/正在重启
                log.debug("本机 /ws 未就绪（%s），%.1fs 后重试", exc, delay)
                self._stop.wait(delay)
                delay = min(delay * 1.6, 10.0)
                continue

            delay = relay_config.LOOPBACK_RETRY
            sender: Optional[threading.Thread] = None
            try:
                # websockets 17.x：connect() 必须配合上下文管理器使用（清理路径受控）。
                with ws_cm as ws:
                    log.info("已连上本机 turn 通道：%s", url.split("?")[0])
                    self._ws = ws
                    self._connected.set()
                    sender = threading.Thread(
                        target=self._pump_inbound,
                        args=(ws,),
                        name="dt-relay-bridge-send",
                        daemon=True,
                    )
                    sender.start()
                    try:
                        for raw in ws:
                            # 后端 → 中继：原样转发，一个字段都不裁（手机与浏览器必须同构）
                            if isinstance(raw, (bytes, bytearray)):
                                log.warning("后端发来二进制帧，已丢弃（%d 字节）", len(raw))
                                continue
                            self._send_to_relay(raw)
                    except Exception as exc:  # noqa: BLE001
                        if not self._stop.is_set():
                            log.info("本机 turn 通道断开（%s），稍后重连", type(exc).__name__)
                            log.debug("本机 turn 通道断开详情", exc_info=True)
            except Exception as exc:  # noqa: BLE001  连接建立阶段
                if not self._stop.is_set():
                    log.debug("本机 turn 通道异常退出：%s", exc)
            finally:
                self._connected.clear()
                self._ws = None
                try:
                    self._outbox.put_nowait(None)
                except queue.Full:
                    pass
                if sender is not None:
                    sender.join(timeout=1.0)
                self._drain()

    def _open(self, url: str):
        from websockets.sync.client import connect

        return connect(
            url,
            # 回环地址绝不走代理：探测/本地请求被系统代理劫持是这台机器上踩过的坑
            # （desktop/process.py:43 的注释）。注意 17.4 的 proxy 不接受 False
            # （会抛 InvalidProxy），"关闭代理"的写法是 None。
            proxy=None,
            open_timeout=self._open_timeout,
            # 后端事件单帧远小于中继 1 MiB 上限；保持默认即可，不放大也不缩小。
            ping_interval=relay_config.PING_INTERVAL,
            ping_timeout=relay_config.PING_TIMEOUT,
        )

    def _pump_inbound(self, ws) -> None:
        while not self._stop.is_set():
            # 连上后先把断线期间缓存的命令帧依序发完（之后每轮也顺手清空新到的命令）
            if not self._flush_pending_commands(ws):
                if self._stop.is_set():
                    break
                return  # ws 发送失败：剩余命令留在 _pending_cmds，重连再发
            try:
                raw = self._outbox.get(timeout=0.2)
            except queue.Empty:
                continue
            if raw is None:
                break
            prepared = prepare_for_backend(raw)
            if prepared is None:
                continue
            cid = _command_identity(raw)
            if cid is not None and not self._remember(cid):
                continue  # 重复命令帧：跳过不发
            try:
                ws.send(prepared)
            except Exception:  # noqa: BLE001
                break

    def _drain(self) -> None:
        dropped = 0
        while True:
            try:
                self._outbox.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        if dropped:
            log.debug("本机通道断开，丢弃队列中 %d 帧", dropped)
