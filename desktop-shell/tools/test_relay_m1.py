# -*- coding: utf-8 -*-
"""手机遥控 M1 · 桌面侧单元/契约测试。

运行：
    desktop-shell/.venv/Scripts/python.exe tools/test_relay_m1.py

覆盖 prompt-pc.md §7 的 2~5 条（第 1 条是 import 探针，第 6/7 条属打包与端到端）：
    2. 两次并发 ensure_fresh 只发出 1 个 refresh 请求
    3. normalize_relay 调用次数 == 0（设备中继与 LLM 网关两条解析链不串）
    4. subscribe_turn{after_seq:5} 的第一个回包 seq == 6（after_seq 是 exclusive）
    5. close code 分档：1001 立刻重连；1013 退避且拉长；4029/4001/4003/1008 不重连

不用 pytest：这个仓库的 desktop-shell 侧只有 ``tools/test_*.py`` 脚本式测试，
且 shell 的 venv 刻意不装 pytest（依赖面越小，打包越稳）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))  # _fake_ws.py（测试辅助，不是产品代码）

from desktop.auth import config as auth_config  # noqa: E402
from desktop.relay import config as relay_config  # noqa: E402
from desktop.relay.bridge import (  # noqa: E402
    AFTER_SEQ_EXCLUSIVE,
    RemoteActivityTracker,
    TurnBridge,
    prepare_for_backend,
)
from desktop.relay.connection import (  # noqa: E402
    CloseAction,
    next_backoff,
    plan_for_close,
)
from desktop.relay.credentials import RelayCredentialStore, RelayTicket  # noqa: E402
from desktop.relay.tickets import RelayAuthRequired, RelayTicketManager  # noqa: E402

# contract/stream-event.desktop.json 的原文（逐字拷贝，seq 特意是 6）。
# 若设置 TB_CONTRACT_DIR 指向交付目录的 contract/，会额外做一次"与权威样例逐字段一致"的校验，
# 防止这份内联副本悄悄漂移。
_CONTRACT_STREAM_EVENT = {
    "type": "content",
    "source": "assistant",
    "stage": "answer",
    "content": "最后一行是 2026-01-05 08:14:02 的 connection reset by peer。",
    "metadata": {},
    "session_id": "s_3b8d1f",
    "turn_id": "t_5c2a90",
    "seq": 6,
    "timestamp": 1767579244.812,
    "protocol_version": "2.0",
}


# --------------------------------------------------------------------------- #
# 2. 单飞：并发 ensure_fresh 只发一个 refresh 请求
# --------------------------------------------------------------------------- #
def test_single_flight_refresh() -> None:
    calls: list[tuple[str, dict]] = []
    lock = threading.Lock()

    def fake_post(url: str, body: dict, timeout: float):
        with lock:
            calls.append((url, dict(body)))
        time.sleep(0.25)  # 留出窗口，让第二个线程一定撞进来
        return 200, {
            "access_token": "relay-access-1",
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": "relay-refresh-1",
            "refresh_expires_in": 90 * 86400,
            "device_id": body["device_id"],  # 中继只是回显请求体里的 device_id
            "role": "desktop",
            "account_id": "acct-1",
        }

    with tempfile.TemporaryDirectory() as tmp:
        store = RelayCredentialStore(Path(tmp))
        mgr = RelayTicketManager(
            store,
            http_base_provider=lambda: "https://relay.test",
            platform_token_provider=lambda: "platform-token-1",
            post=fake_post,
        )
        results: list[RelayTicket] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                results.append(mgr.ensure_fresh())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)

        assert not errors, f"ensure_fresh 抛异常：{errors!r}"
        assert len(calls) == 1, f"期望只发 1 个换票请求，实际 {len(calls)}"
        url, body = calls[0]
        assert url == "https://relay.test/relay/token", url
        assert body["grant_type"] == "platform", body
        assert body["role"] == "desktop" and body["device_id"], body
        assert len(results) == 2 and {t.access_token for t in results} == {"relay-access-1"}
        # 票写盘了，且 device_id 稳定（同一个 store 再读一次还是它）
        assert store.load() is not None
        assert store.device_id() == body["device_id"], "device_id 必须稳定持久化"


def test_refresh_body_carries_device_and_role() -> None:
    """refresh 必须同时带 refresh_token + device_id + role（否则中继 403，故意的）。"""
    calls: list[dict] = []

    def fake_post(url: str, body: dict, timeout: float):
        calls.append(dict(body))
        if body["grant_type"] == "refresh":
            return 200, {
                "access_token": "relay-access-2",
                "expires_in": 3600,
                "refresh_token": "relay-refresh-2",
                "refresh_expires_in": 86400,
                "device_id": body["device_id"],
                "role": "desktop",
                "account_id": "acct-1",
            }
        return 200, {
            "access_token": "relay-access-1",
            "expires_in": 0,  # 立刻过期 ⇒ 逼出下一次 refresh
            "refresh_token": "relay-refresh-1",
            "refresh_expires_in": 86400,
            "device_id": body["device_id"],
            "role": "desktop",
            "account_id": "acct-1",
        }

    with tempfile.TemporaryDirectory() as tmp:
        mgr = RelayTicketManager(
            RelayCredentialStore(Path(tmp)),
            http_base_provider=lambda: "https://relay.test",
            platform_token_provider=lambda: "platform-token-1",
            post=fake_post,
        )
        mgr.ensure_fresh()
        mgr.ensure_fresh()
    assert [c["grant_type"] for c in calls] == ["platform", "refresh"], calls
    assert calls[1]["refresh_token"] == "relay-refresh-1", calls[1]
    assert calls[1]["device_id"] and calls[1]["role"] == "desktop", calls[1]


def test_missing_platform_token_raises_auth_required() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        mgr = RelayTicketManager(
            RelayCredentialStore(Path(tmp)),
            http_base_provider=lambda: "https://relay.test",
            platform_token_provider=lambda: "",
            post=lambda *a, **k: (200, {}),
        )
        try:
            mgr.ensure_fresh()
        except RelayAuthRequired:
            pass
        else:
            raise AssertionError("没有平台登录态时必须抛 RelayAuthRequired（等用户登录，不能重试风暴）")


# --------------------------------------------------------------------------- #
# 3. 命名隔离：normalize_relay 调用次数 == 0
# --------------------------------------------------------------------------- #
def test_normalize_relay_never_called() -> None:
    calls = {"n": 0}
    original = auth_config.normalize_relay

    def counting(value: str) -> str:
        calls["n"] += 1
        return original(value)

    auth_config.normalize_relay = counting  # type: ignore[assignment]
    try:
        # 各种写法都必须由设备中继自己的解析链处理
        for raw, expected in (
            ("relay.example.com", "wss://relay.example.com"),
            ("https://relay.example.com", "wss://relay.example.com"),
            ("wss://relay.example.com/ws/device", "wss://relay.example.com"),
            ("http://127.0.0.1:8080", "ws://127.0.0.1:8080"),
            ("ws://127.0.0.1:8080/", "ws://127.0.0.1:8080"),
        ):
            os.environ[auth_config.DEVICE_RELAY_ENV] = raw
            got = relay_config.resolve_device_relay()
            assert got == expected, f"{raw!r} -> {got!r}，期望 {expected!r}"
            http_base = relay_config.resolve_device_relay_http()
            assert http_base.startswith(("https://", "http://")), http_base
            assert "/v1" not in got and "/v1" not in http_base, "设备中继地址绝不能被补 /v1"

        # endpoints.json 的独立键也要能生效（且不污染 endpoints() 的返回）
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "endpoints.json").write_text(
                json.dumps(
                    {
                        "device_relay_base": "https://relay.file",
                        "relay_base": "http://127.0.0.1:3000/v1",
                    }
                ),
                encoding="utf-8",
            )
            os.environ.pop(auth_config.DEVICE_RELAY_ENV, None)
            assert auth_config.resolve_device_relay(Path(tmp)) == "wss://relay.file"
            assert "device_relay_base" not in auth_config.endpoints(Path(tmp)), (
                "device_relay_base 不能进 LLM 网关那条解析链"
            )
    finally:
        auth_config.normalize_relay = original  # type: ignore[assignment]
        os.environ.pop(auth_config.DEVICE_RELAY_ENV, None)

    assert calls["n"] == 0, f"normalize_relay 被调用了 {calls['n']} 次（必须为 0：两条链不能串）"


# --------------------------------------------------------------------------- #
# 4. after_seq 是 exclusive：after_seq=5 时第一个回包 seq == 6
# --------------------------------------------------------------------------- #
def test_after_seq_is_exclusive() -> None:
    from _fake_ws import FakeWSServer

    # 模拟后端的重放语义：sqlite_store 的 WHERE turn_id = ? AND seq > ?
    events = [dict(_CONTRACT_STREAM_EVENT, seq=n) for n in range(1, 7)]
    seen_subscribe: list[dict] = []
    forwarded: list[str] = []

    def on_text(conn, raw: str) -> None:
        frame = json.loads(raw)
        if frame.get("type") != "subscribe_turn":
            return
        seen_subscribe.append(frame)
        after = int(frame.get("after_seq") or 0)
        for event in events:
            if event["seq"] > after:  # exclusive
                conn.send_json(event)

    server = FakeWSServer(on_text).start()
    try:
        port = server.port
        bridge = TurnBridge(port_provider=lambda: port, send_to_relay=forwarded.append)
        bridge.start()
        try:
            deadline = time.monotonic() + 5
            while not bridge.connected and time.monotonic() < deadline:
                time.sleep(0.02)
            assert bridge.connected, "bridge 没连上本地假后端"

            bridge.offer(
                json.dumps(
                    {
                        "type": "subscribe_turn",
                        "turn_id": "t_5c2a90",
                        "after_seq": 5,
                        "protocol_version": "2.0",
                    }
                )
            )
            deadline = time.monotonic() + 5
            while not forwarded and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            bridge.stop()
    finally:
        server.stop()

    assert AFTER_SEQ_EXCLUSIVE is True
    assert seen_subscribe and seen_subscribe[0]["after_seq"] == 5, seen_subscribe
    assert forwarded, "没有收到任何回包"
    first = json.loads(forwarded[0])
    assert first["seq"] == 6, f"after_seq=5 的第一个回包必须是 seq=6，实际 {first['seq']}"
    assert [json.loads(x)["seq"] for x in forwarded] == [6], "exclusive 语义下只应补发 6"


def test_contract_fixture_matches_delivery() -> None:
    """若设置了 TB_CONTRACT_DIR，校验内联 fixture 与权威样例逐字段一致。"""
    contract_dir = os.environ.get("TB_CONTRACT_DIR") or ""
    if not contract_dir:
        print("    (跳过：未设置 TB_CONTRACT_DIR)")
        return
    path = Path(contract_dir) / "stream-event.desktop.json"
    if not path.is_file():
        print(f"    (跳过：{path} 不存在)")
        return
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk == _CONTRACT_STREAM_EVENT, "内联 fixture 与 contract/stream-event.desktop.json 已漂移"


# --------------------------------------------------------------------------- #
# 5. close code 分档 + 退避
# --------------------------------------------------------------------------- #
def test_close_code_policy() -> None:
    assert plan_for_close(1001) is CloseAction.RECONNECT_NOW, "1001 优雅停机必须立刻重连"
    assert plan_for_close(1013) is CloseAction.RECONNECT_BACKOFF
    assert plan_for_close(1011) is CloseAction.RECONNECT_BACKOFF
    assert plan_for_close(None) is CloseAction.RECONNECT_BACKOFF
    for code in (4029, 4001, 4003, 1008, 1000, 1002, 1009, 4008):
        assert plan_for_close(code) is CloseAction.STOP, f"{code} 不应该重连"

    # 1013 的退避必须比普通故障"更慢地回来"（立刻重连是二次自杀）
    overload = [next_backoff(next_backoff(next_backoff(1.0, 1013), 1013), 1013)]
    normal = [next_backoff(next_backoff(next_backoff(1.0, 1011), 1011), 1011)]
    assert overload[0] > normal[0], (overload, normal)
    assert overload[0] <= relay_config.BACKOFF_MAX_OVERLOAD
    assert anext_backoff_capped() == relay_config.BACKOFF_MAX


def anext_backoff_capped() -> float:
    delay = 1.0
    for _ in range(20):
        delay = next_backoff(delay, 1011)
    return delay


# --------------------------------------------------------------------------- #
# 附加：帧透传边界（铁律 1 / 铁律 3）
# --------------------------------------------------------------------------- #
def test_business_frame_passthrough() -> None:
    # 不落用户消息行的命令（如 subscribe_turn）已带 protocol_version ⇒ 原文返回（字节级不动）
    raw = json.dumps(
        {
            "type": "subscribe_turn",
            "protocol_version": "2.0",
            "turn_id": "turn-1",
            "after_seq": 3,
        },
        ensure_ascii=False,
    )
    assert prepare_for_backend(raw) == raw

    # 提交回合的命令（start_turn / message）来自手机：只补协议字段 client_source，
    # 其余字段一个不多一个不少
    full = json.dumps(
        {
            "type": "start_turn",
            "protocol_version": "2.0",
            "content": "你好",
            "session_id": None,
            "client_submission_id": "9f1c0a7e-3b2d-4c58-9a11-6d0e5b7c2f04",
            "capability": "chat",
        },
        ensure_ascii=False,
    )
    marked = json.loads(prepare_for_backend(full))
    assert marked == {
        "type": "start_turn",
        "protocol_version": "2.0",
        "content": "你好",
        "session_id": None,
        "client_submission_id": "9f1c0a7e-3b2d-4c58-9a11-6d0e5b7c2f04",
        "capability": "chat",
        "client_source": "phone",
    }, marked

    message = json.dumps(
        {"type": "message", "protocol_version": "2.0", "content": "继续"},
        ensure_ascii=False,
    )
    assert json.loads(prepare_for_backend(message)) == {
        "type": "message",
        "protocol_version": "2.0",
        "content": "继续",
        "client_source": "phone",
    }

    # 缺 protocol_version ⇒ 只补这两个协议字段，其余字段一个不多一个不少
    stripped = json.dumps({"type": "start_turn", "content": "你好"}, ensure_ascii=False)
    fixed = json.loads(prepare_for_backend(stripped))
    assert fixed == {
        "type": "start_turn",
        "content": "你好",
        "protocol_version": "2.0",
        "client_source": "phone",
    }, fixed

    # 已带来源标记的帧字节级原样；cancel_turn 不产用户消息行，不加标记
    already = json.dumps(
        {
            "type": "start_turn",
            "protocol_version": "2.0",
            "content": "hi",
            "client_source": "phone",
        },
        ensure_ascii=False,
    )
    assert prepare_for_backend(already) == already
    cancel = json.dumps(
        {
            "type": "cancel_turn",
            "protocol_version": "2.0",
            "turn_id": "turn-1",
            "command_id": "cancel-1",
        },
        ensure_ascii=False,
    )
    assert prepare_for_backend(cancel) == cancel

    # 保留命名空间不许进后端；非法 JSON 也不许
    assert prepare_for_backend('{"type":"relay.hello","pod":"p1"}') is None
    assert prepare_for_backend("not json") is None
    assert prepare_for_backend("[1,2,3]") is None


def test_credentials_survive_logout_but_keep_device_id() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = RelayCredentialStore(Path(tmp))
        device_id = store.device_id()
        assert device_id.startswith("m_") and len(device_id) > 3
        store.save(
            RelayTicket(
                access_token="a",
                refresh_token="r",
                device_id=device_id,
                account_id="acct",
                expires_at=time.time() + 3600,
                refresh_expires_at=time.time() + 86400,
            )
        )
        assert store.load() is not None
        # "退出登录"只清票，绝不换 device_id（换了就等于换了一台电脑）
        store.clear()
        assert store.load() is None
        assert store.device_id() == device_id, "clear() 后 device_id 必须不变"
        # 日志里只能出现 redacted，绝不能出现 token
        log_line = RelayTicket(access_token="secret-a", refresh_token="secret-r",
                               device_id=device_id).redacted()
        assert "secret" not in log_line, log_line


# --------------------------------------------------------------------------- #
# 附加：手机驱动活动 → 页面通知（thinkbuddy:remote-activity）
# --------------------------------------------------------------------------- #
def test_remote_activity_tracker() -> None:
    tracker = RemoteActivityTracker()

    def backend(**fields) -> str:
        return json.dumps(fields, ensure_ascii=False)

    def content(sid, tid, seq=1, **extra):
        frame = {"type": "content", "session_id": sid, "turn_id": tid, "seq": seq}
        frame.update(extra)
        return backend(**frame)

    # 同一 turn 的第一帧内容：通知（done=False）；第二帧：限流掉
    first = tracker.observe_backend(content("s1", "t1", 1))
    assert first == {"session_id": "s1", "turn_id": "t1", "type": "content", "done": False}, first
    assert tracker.observe_backend(content("s1", "t1", 2)) is None

    # done / session_meta 是语义节点：同一 turn 也要通知
    done = tracker.observe_backend(backend(type="done", session_id="s1", turn_id="t1", seq=3))
    assert done == {"session_id": "s1", "turn_id": "t1", "type": "done", "done": True}, done
    meta = tracker.observe_backend(
        backend(type="session_meta", session_id="s1", turn_id="t1", seq=4)
    )
    assert meta == {
        "session_id": "s1", "turn_id": "t1", "type": "session_meta", "done": False,
    }, meta

    # 终态 error（metadata.turn_terminal is True）→ done=True；非终态 error 不是语义节点
    terminal = tracker.observe_backend(
        backend(type="error", session_id="s1", turn_id="t1", seq=5,
                metadata={"turn_terminal": True})
    )
    assert terminal == {"session_id": "s1", "turn_id": "t1", "type": "error", "done": True}, terminal
    assert tracker.observe_backend(
        backend(type="error", session_id="s1", turn_id="t1", seq=6, metadata={})
    ) is None
    assert tracker.observe_backend(
        backend(type="error", session_id="s1", turn_id="t1", seq=7)
    ) is None
    # 非终态 error 若是该 turn 的第一帧，仍按"第一帧"通知（done=False）
    first_error = tracker.observe_backend(
        backend(type="error", session_id="s1", turn_id="t9", metadata={"turn_terminal": False})
    )
    assert first_error == {
        "session_id": "s1", "turn_id": "t9", "type": "error", "done": False,
    }, first_error

    # 新 turn t2 的第一帧照样通知
    t2 = tracker.observe_backend(content("s2", "t2", 1))
    assert t2 == {"session_id": "s2", "turn_id": "t2", "type": "content", "done": False}, t2
    assert tracker.observe_backend(content("s2", "t2", 2)) is None

    # 非法输入 / 缺 session_id / 无 turn_id 的非语义帧：一律 None
    assert tracker.observe_backend("not json") is None
    assert tracker.observe_backend("[1,2,3]") is None
    assert tracker.observe_backend(backend(type="content", turn_id="t3", seq=1)) is None
    assert tracker.observe_backend(backend(type="content", session_id="  ", turn_id="t3")) is None
    assert tracker.observe_backend(content("s1", None, 1)) is None  # 无 turn_id 且非语义
    assert tracker.observe_backend(backend(type="content", session_id=" s1 ", turn_id=" t3 ")) == {
        "session_id": "s1", "turn_id": "t3", "type": "content", "done": False,
    }

    # 命令方向：手机 start_turn/message 带 session_id 才通知；首条消息 session_id=null 不通知
    cmd = tracker.observe_command(
        json.dumps({"type": "start_turn", "session_id": "s1", "content": "你好"})
    )
    assert cmd == {"session_id": "s1", "turn_id": "", "type": "start_turn", "done": False}, cmd
    assert tracker.observe_command(
        json.dumps({"type": "start_turn", "session_id": None, "content": "你好"})
    ) is None
    assert tracker.observe_command(
        json.dumps({"type": "message", "session_id": "s2", "content": "继续"})
    ) == {"session_id": "s2", "turn_id": "", "type": "message", "done": False}
    assert tracker.observe_command(
        json.dumps({"type": "subscribe_turn", "session_id": "s1", "turn_id": "t1"})
    ) is None
    assert tracker.observe_command(
        json.dumps({"type": "cancel_turn", "session_id": "s1", "turn_id": "t1"})
    ) is None
    assert tracker.observe_command("not json") is None
    assert tracker.observe_command("[1]") is None


def test_bridge_emits_remote_activity() -> None:
    from _fake_ws import FakeWSServer

    forwarded: list[str] = []
    notified: list[dict] = []

    def on_activity(event: dict) -> None:
        # 记录后第一次故意抛异常：验证回调异常被吞掉、不影响转发与后续通知
        notified.append(event)
        if len(notified) == 1:
            raise RuntimeError("boom from activity callback")

    def on_text(conn, raw: str) -> None:
        frame = json.loads(raw)
        if frame.get("type") != "subscribe_turn":
            return
        conn.send_json({"type": "content", "session_id": "s1", "turn_id": "t1", "seq": 1})
        conn.send_json({"type": "content", "session_id": "s1", "turn_id": "t1", "seq": 2})
        conn.send_json({"type": "done", "session_id": "s1", "turn_id": "t1", "seq": 3})
        conn.send_json({"type": "session_meta", "session_id": "s1", "turn_id": "t1", "seq": 4})
        conn.send_json({"type": "content", "session_id": "s2", "turn_id": "t2", "seq": 1})
        conn.send_json(
            {
                "type": "error",
                "session_id": "s2",
                "turn_id": "t2",
                "seq": 2,
                "metadata": {"turn_terminal": True},
            }
        )

    server = FakeWSServer(on_text).start()
    try:
        port = server.port
        bridge = TurnBridge(
            port_provider=lambda: port,
            send_to_relay=forwarded.append,
            on_activity=on_activity,
        )
        bridge.start()
        try:
            deadline = time.monotonic() + 5
            while not bridge.connected and time.monotonic() < deadline:
                time.sleep(0.02)
            assert bridge.connected, "bridge 没连上本地假后端"

            bridge.offer(
                json.dumps(
                    {
                        "type": "subscribe_turn",
                        "turn_id": "t1",
                        "after_seq": 0,
                        "protocol_version": "2.0",
                    }
                )
            )
            deadline = time.monotonic() + 5
            while (
                len(notified) < 5 or len(forwarded) < 6
            ) and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(notified) >= 5, f"只收到 {len(notified)} 条通知：{notified!r}"
            assert len(forwarded) >= 6, f"只转发了 {len(forwarded)} 帧：{forwarded!r}"
        finally:
            bridge.stop()
    finally:
        server.stop()

    assert notified == [
        {"session_id": "s1", "turn_id": "t1", "type": "content", "done": False},
        {"session_id": "s1", "turn_id": "t1", "type": "done", "done": True},
        {"session_id": "s1", "turn_id": "t1", "type": "session_meta", "done": False},
        {"session_id": "s2", "turn_id": "t2", "type": "content", "done": False},
        {"session_id": "s2", "turn_id": "t2", "type": "error", "done": True},
    ], notified
    # 透传语义不变：后端 6 帧全部原样转发给中继（回调抛异常也没断）
    assert len(forwarded) == 6, forwarded
    assert [json.loads(x)["seq"] for x in forwarded] == [1, 2, 3, 4, 1, 2], forwarded


def test_main_notify_remote_activity() -> None:
    from desktop import main as main_mod

    orig = list(main_mod.webview_windows)
    bad_calls: list[str] = []
    good_calls: list[str] = []

    class _FakeWindow:
        def __init__(self, name: str) -> None:
            self.name = name

        def evaluate_js(self, js: str) -> None:
            if self.name == "bad":
                bad_calls.append(js)
                raise RuntimeError("window gone")
            good_calls.append(js)

    try:
        main_mod.webview_windows[:] = [_FakeWindow("bad"), _FakeWindow("good")]
        main_mod._notify_remote_activity(
            {"session_id": "s1", "turn_id": "t1", "type": "done", "done": True}
        )
        assert len(bad_calls) == 1, "坏窗口也要尝试推送"
        assert len(good_calls) == 1, f"好窗口应收到恰好 1 条 JS，实际 {len(good_calls)}"
        js = good_calls[0]
        assert "thinkbuddy:remote-activity" in js, js
        assert '"session_id": "s1"' in js, js
        assert js.startswith("window.dispatchEvent(new CustomEvent("), js
        assert '"done": true' in js, js

        # 非 dict 负载不崩，按 {} 处理
        main_mod._notify_remote_activity(None)  # type: ignore[arg-type]
        assert len(good_calls) == 2, good_calls
        assert "detail: {}" in good_calls[1], good_calls[1]
    finally:
        main_mod.webview_windows[:] = orig
    assert main_mod.REMOTE_ACTIVITY_EVENT == "thinkbuddy:remote-activity"


def test_start_worker_wiring_passes_on_remote_activity() -> None:
    from desktop import relay as relay_agent

    saved_worker = relay_agent._worker
    saved_last = relay_agent._last_kwargs
    saved_pairing = relay_agent._pairing
    saved_provider = relay_agent._platform_token_provider
    orig_cls = relay_agent.RelayWorker

    instances: list = []
    alive = {"v": True}

    class _FakeWorker:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            self.state = type("S", (), {"stopped_reason": ""})()
            instances.append(self)

        def start(self) -> bool:
            return True

        def is_alive(self) -> bool:
            return alive["v"]

    def cb(_event: dict) -> None:
        pass

    relay_agent.RelayWorker = _FakeWorker  # type: ignore[assignment]
    try:
        worker = relay_agent.start_worker(
            port_provider=lambda: 0,
            base_provider=lambda: "",
            on_remote_activity=cb,
        )
        assert worker is instances[0], "start_worker 应返回新构造的 worker"
        assert instances[0].kwargs["on_remote_activity"] is cb
        assert relay_agent._last_kwargs["on_remote_activity"] is cb
        assert relay_agent._worker is worker

        # worker 死后 ensure_worker 用 _last_kwargs 重建：回调必须跟着保留
        alive["v"] = False
        rebuilt = relay_agent.ensure_worker()
        assert rebuilt is not None and len(instances) == 2, instances
        assert rebuilt is not worker
        assert instances[1].kwargs["on_remote_activity"] is cb
        assert relay_agent._last_kwargs["on_remote_activity"] is cb
    finally:
        relay_agent.RelayWorker = orig_cls  # type: ignore[assignment]
        relay_agent._worker = saved_worker
        relay_agent._last_kwargs = saved_last
        relay_agent._pairing = saved_pairing
        relay_agent._platform_token_provider = saved_provider


# --------------------------------------------------------------------------- #
# runner
# --------------------------------------------------------------------------- #
def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for test in tests:
        started = time.monotonic()
        try:
            test()
        except Exception:  # noqa: BLE001
            failed += 1
            print(f"[FAIL] {test.__name__} ({time.monotonic() - started:.2f}s)")
            traceback.print_exc()
        else:
            print(f"[ok]   {test.__name__} ({time.monotonic() - started:.2f}s)")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
