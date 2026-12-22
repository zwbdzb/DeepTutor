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
# 手机驱动的回合有进展时，壳要主动通知页面刷新。但后端事件是逐 token 推送的，
# 每帧都推给页面等于用 evaluate_js 逐 token 轰炸 UI 线程 —— 所以这里做语义限流：
# 一个 turn 只推"第一帧 + done/session_meta/终态 error"，其余中间帧一律不推。
_REMOTE_ACTIVITY_TURN_MAX = 256
_REMOTE_ACTIVITY_TYPES = {"done", "session_meta"}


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


class RemoteActivityTracker:
    """把手机驱动的流量收敛成"值得通知页面刷新"的语义事件（纯状态机，不碰 IO）。

    背景：手机发的消息经中继直达本机后端，WebView 页面并不在监听那条链路，
    所以页面永远不知道有手机回合在跑，表现就是"手机发了消息，电脑界面半天不更新"。
    壳需要在有进展时推一个 ``thinkbuddy:remote-activity`` 事件给页面。

    但后端回合事件是逐 token 的 ``content`` 帧：每帧都推 = 用 evaluate_js 轰炸 UI
    线程，比不推还卡。因此只在语义节点通知：

    * 某个 ``turn_id`` 的**第一帧**（页面知道"有新回合了"，可以开始拉/订阅）；
    * ``done`` / ``session_meta``（回合收尾 / 会话元信息变化，页面应刷新落盘内容）；
    * 终态 ``error``（``metadata.turn_terminal is True``：回合以错误结束，不会再来了）。

    已见 ``turn_id`` 记在锁保护的 ``OrderedDict`` 里、上限 256 个（超出丢最旧），
    只为去重第一帧，不追求永久记忆。非线程安全场景不需要它，但后端读循环与命令
    发送线程都会调，所以加锁。
    """

    def __init__(self) -> None:
        self._seen_turns: "collections.OrderedDict[str, None]" = collections.OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _parse_object(raw: str) -> Optional[dict[str, Any]]:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        return payload

    def observe_backend(self, raw: str) -> Optional[dict[str, Any]]:
        """观察后端 → 中继的一帧；值得通知页面时返回事件 dict，否则 ``None``。"""
        payload = self._parse_object(raw)
        if payload is None:
            return None
        raw_sid = payload.get("session_id")
        if not isinstance(raw_sid, str) or not raw_sid.strip():
            # 没有会话 id 的事件页面定位不到会话，推了也没用
            return None
        session_id = raw_sid.strip()
        event_type = str(payload.get("type") or "")
        metadata = payload.get("metadata")
        terminal_error = (
            event_type == "error"
            and isinstance(metadata, dict)
            and metadata.get("turn_terminal") is True
        )
        raw_tid = payload.get("turn_id")
        turn_id = raw_tid.strip() if isinstance(raw_tid, str) else ""

        first_frame = False
        if turn_id:
            with self._lock:
                if turn_id not in self._seen_turns:
                    self._seen_turns[turn_id] = None
                    while len(self._seen_turns) > _REMOTE_ACTIVITY_TURN_MAX:
                        self._seen_turns.popitem(last=False)
                    first_frame = True
        if not (first_frame or event_type in _REMOTE_ACTIVITY_TYPES or terminal_error):
            return None
        return {
            "session_id": session_id,
            "turn_id": turn_id,
            "type": event_type,
            "done": event_type == "done" or terminal_error,
        }

    def observe_command(self, raw: str) -> Optional[dict[str, Any]]:
        """观察中继 → 后端的一帧命令；只有手机会话发起/续写消息时返回事件。"""
        payload = self._parse_object(raw)
        if payload is None:
            return None
        frame_type = str(payload.get("type") or "")
        if frame_type not in _PHONE_SOURCE_TYPES:
            return None
        raw_sid = payload.get("session_id")
        if not isinstance(raw_sid, str) or not raw_sid.strip():
            # 手机第一条消息的 session_id 是 null（会话还没建）：这里推不出会话，
            # 等后端第一帧事件带回真实 session_id 再通知页面。
            return None
        return {
            "session_id": raw_sid.strip(),
            "turn_id": "",
            "type": frame_type,
            "done": False,
        }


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
        on_activity: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self._port_provider = port_provider
        self._send_to_relay = send_to_relay
        self._stop = stop_event or threading.Event()
        self._token_provider = token_provider
        self._open_timeout = open_timeout
        # 手机驱动的活动回调（壳用它推 thinkbuddy:remote-activity 给页面）；纯旁路，
        # 为 None 或回调抛异常都不影响任何帧的转发。
        self._on_activity = on_activity
        self._activity = RemoteActivityTracker()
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
            # 帧已确认写给后端：属于"手机驱动且有进展"的命令再通知页面（旁路）
            self._emit_activity(self._activity.observe_command(raw))
        return True

    # -- 遥控活动通知辅助 --------------------------------------------------- #
    def _emit_activity(self, event: Optional[dict[str, Any]]) -> None:
        """把限流后的遥控活动事件交给壳回调；回调异常只记 debug，绝不打断转发。"""
        callback = self._on_activity
        if not event or callback is None:
            return
        try:
            callback(event)
        except Exception:  # noqa: BLE001  通知失败不能拖垮转发主链路
            log.debug("遥控活动回调异常（忽略，不影响转发）", exc_info=True)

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
                            # 旁路：先原样转发，再判断这帧是否值得通知页面刷新
                            self._emit_activity(self._activity.observe_backend(raw))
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
            # 发送成功才通知页面；重复命令上面已被 _remember 跳过，不会到这里
            self._emit_activity(self._activity.observe_command(raw))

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
