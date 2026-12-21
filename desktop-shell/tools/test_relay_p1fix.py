# -*- coding: utf-8 -*-
"""手机遥控 M2/M3 验收 P1/P2 修复 · 桌面侧回归测试。

运行：
    desktop-shell/.venv/Scripts/python.exe tools/test_relay_p1fix.py

脚本式测试（与 test_relay_m1.py / test_relay_m2m3.py 同款，不用 pytest）。
覆盖 prompt-pc-fix.md：

* P1-1：发送恒失败 → 流线程 1s 内退出且清理干净（句柄可删、槽位回收、后续可用）；
  等 ack 空闲超时（注入 0.2s） → 1s 内退出清理；``_run()`` BACKOFF 路径中止在途流；
  头帧发送失败（先 False 后 True）不再泵 body、不泄漏。
* P1-2：STOP（4001/4003/4029）后 ``ensure_worker()`` 重建新 worker 且幂等；
  ``platform_token_provider=None`` 二次调用仍保留已保存 provider；
  ``relay_request_pairing_code`` 桥接成功路径调用 ``ensure_worker``。
* P2：``send_frame`` droppable 语义 + 隧道帧不可丢弃；HEAD 列目录零字节 last:true；
  响应头控制字符清洗；``split_list_query`` 仅 hidden 不剥 query；req.body 有界执行器；
  ``sanitize_for_log`` 滤 C1 与 U+2028/U+2029。
"""
from __future__ import annotations

import base64
import json
import logging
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

from desktop import relay as relay_agent  # noqa: E402
from desktop.relay import config as relay_config  # noqa: E402
from desktop.relay import connection as connection_mod  # noqa: E402
from desktop.relay import credentials as credentials_mod  # noqa: E402
from desktop.relay import file_tunnel as tunnel_mod  # noqa: E402
from desktop.relay.connection import CloseInfo, RelayConnection, RelayWorker  # noqa: E402
from desktop.relay.credentials import RelayTicket  # noqa: E402
from desktop.relay.file_tunnel import (  # noqa: E402
    LIST_CONTENT_TYPE,
    FileTunnel,
    split_list_query,
)
from desktop.relay.pairing import PairingAuthError, PairingCode, sanitize_for_log  # noqa: E402
from _fake_ws import FakeWSServer  # noqa: E402


# --------------------------------------------------------------------------- #
# 测试辅助
# --------------------------------------------------------------------------- #
class Capture(logging.Handler):
    def __init__(self, name: str = "dt.relay") -> None:
        super().__init__(level=logging.DEBUG)
        self._logger = logging.getLogger(name)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def __enter__(self) -> "Capture":
        self._old_level = self._logger.level
        self._logger.setLevel(logging.DEBUG)
        self._logger.addHandler(self)
        return self

    def __exit__(self, *exc_info) -> None:
        self._logger.removeHandler(self)
        self._logger.setLevel(self._old_level)

    def messages(self) -> list[str]:
        return [r.getMessage() for r in self.records]

    def text(self) -> str:
        return "\n".join(self.messages())


class StubTickets:
    def __init__(self, tokens=("tok-1",), device_id: str = "m_0123456789ab") -> None:
        self._tokens = list(tokens)
        self.device_id = device_id
        self.ensure_calls = 0
        self.invalidations = 0

    def ensure_fresh(self) -> RelayTicket:
        self.ensure_calls += 1
        idx = min(self.ensure_calls - 1, len(self._tokens) - 1)
        return RelayTicket(
            access_token=self._tokens[idx],
            device_id=self.device_id,
            expires_at=time.time() + 3600,
            refresh_expires_at=time.time() + 86400,
        )

    def invalidate_access(self) -> None:
        self.invalidations += 1


class _AllowAll:
    def allowed(self, actor) -> bool:
        return True

    def invalidate(self) -> None:
        pass


class Sink:
    """可切换成功/失败的 send_to_relay 桩；记录每次尝试（含失败的）与已入队帧。"""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.fail_first = 0
        self.calls = 0
        self.attempts: list[dict] = []
        self.frames: list[dict] = []
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)

    def send(self, text: str) -> bool:
        frame = json.loads(text)
        with self.cond:
            self.calls += 1
            self.attempts.append(frame)
            if self.fail_first > 0:
                self.fail_first -= 1
                return False
            if not self.ok:
                return False
            self.frames.append(frame)
            self.cond.notify_all()
            return True

    def wait_for(self, pred, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                for frame in self.frames:
                    if pred(frame):
                        return frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(
                        f"等帧超时（已有 {len(self.frames)} 帧）：{self.frames[-2:]}"
                    )
                self.cond.wait(remaining)

    def send_frame(self, frame: dict) -> None:
        # 直接投递到隧道（handle_frame 是入口）
        self.tunnel.handle_frame(frame)


def _req(sid: str, path: str, *, method: str = "GET", headers=None, actor=None) -> dict:
    return {
        "type": "relay.http.req",
        "sid": sid,
        "seq": 1,
        "method": method,
        "path": path,
        "headers": headers or {},
        "bodyLen": 0,
        "actor": actor if actor is not None else {"account": "acct", "role": "phone"},
    }


def _make_tunnel(root: str, sink: Sink, *, idle_timeout=None, chunk_size=None) -> FileTunnel:
    kwargs: dict = {}
    if idle_timeout is not None:
        kwargs["idle_timeout"] = idle_timeout
    if chunk_size is not None:
        kwargs["chunk_size"] = chunk_size
    tunnel = FileTunnel(
        send_to_relay=sink.send,
        tickets=StubTickets(),
        roots_provider=lambda: [root],
        http_base_provider=lambda: "http://127.0.0.1:1",
        authorizer=_AllowAll(),
        **kwargs,
    )
    sink.tunnel = tunnel  # type: ignore[attr-defined]
    return tunnel


def _wait_stream_gone(tunnel: FileTunnel, sid: str, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with tunnel._lock:
            if sid not in tunnel._streams:
                return
        time.sleep(0.01)
    raise AssertionError(f"流 {sid} 在 {timeout}s 内没有结束")


def _live_tunnel_threads() -> list[str]:
    """在途文件流线程（不含常驻的 req.body 有界池 worker）。"""
    return [
        t.name
        for t in threading.enumerate()
        if t.name.startswith("dt-tunnel-")
        and not t.name.startswith("dt-tunnel-reqbody")
        and t.is_alive()
    ]


def _wait_threads_gone(timeout: float = 1.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        live = _live_tunnel_threads()
        if not live:
            return []
        time.sleep(0.01)
    return _live_tunnel_threads()


def _decode(frame: dict) -> bytes:
    return base64.b64decode(frame["data"])


# --------------------------------------------------------------------------- #
# P1-1
# --------------------------------------------------------------------------- #
def test_send_failure_cleans_stream_and_recycles_slot() -> None:
    """桩 send_to_relay 恒 False：流线程退出、_streams 空、Windows 文件可删、新请求可用。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "a.bin"
        path.write_bytes(b"x" * 2048)
        sink = Sink(ok=False)
        with Capture() as cap:
            tunnel = _make_tunnel(str(root), sink)
            tunnel.handle_frame(_req("s1", str(path)))
            _wait_stream_gone(tunnel, "s1", timeout=1.0)
            assert not tunnel._streams, tunnel._streams
            threads = _wait_threads_gone(1.0)
            assert not threads, f"流线程未退出：{threads}"
            # Windows 下句柄必须已关，否则 os.remove 抛 PermissionError
            os.remove(path)
            assert not path.exists()
            # 槽位回收：可再开满 _MAX_STREAMS 条不会立刻 too_many_streams
            assert len(tunnel._streams) == 0

            # 随后新请求能正常发出（sink 恢复成功 + ack 驱动）
            sink.ok = True
            path2 = root / "b.bin"
            path2.write_bytes(b"hello world")
            tunnel.handle_frame(_req("s2", str(path2)))
            head = sink.wait_for(
                lambda f: f.get("sid") == "s2" and f.get("type") == "relay.http.res"
            )
            assert head["status"] == 200, head
            tunnel.handle_frame({"type": "relay.http.ack", "sid": "s2", "bytes": 262144})
            body = sink.wait_for(
                lambda f: f.get("sid") == "s2"
                and f.get("type") == "relay.http.res.body"
                and f.get("last")
            )
            assert _decode(body) == b"hello world", body
            _wait_stream_gone(tunnel, "s2", timeout=1.0)
        log_text = cap.text()
        assert "响应头发送失败" in log_text or "发送失败" in log_text, log_text


def test_idle_timeout_releases_waiting_stream() -> None:
    """停掉 ack + 空闲超时 0.2s：线程 1s 内退出并清理。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "big.bin"
        path.write_bytes(b"z" * 4096)
        sink = Sink(ok=True)
        with Capture() as cap:
            tunnel = _make_tunnel(str(root), sink, idle_timeout=0.2, chunk_size=512)
            tunnel.handle_frame(_req("s3", str(path)))
            sink.wait_for(lambda f: f.get("type") == "relay.http.res" and f.get("sid") == "s3")
            # 只给一块额度（512）→ 发完第一块后 credit 归零，不再 ack
            tunnel.handle_frame({"type": "relay.http.ack", "sid": "s3", "bytes": 512})
            sink.wait_for(
                lambda f: f.get("type") == "relay.http.res.body" and f.get("sid") == "s3"
            )
            started = time.monotonic()
            _wait_stream_gone(tunnel, "s3", timeout=1.0)
            elapsed = time.monotonic() - started
            assert elapsed < 1.0, f"空闲超时清理过慢：{elapsed:.2f}s"
            assert not tunnel._streams, tunnel._streams
            threads = _wait_threads_gone(1.0)
            assert not threads, f"流线程未退出：{threads}"
            os.remove(path)
        assert "空闲超时" in cap.text(), cap.text()


def test_head_send_failure_does_not_pump_body() -> None:
    """send_to_relay 第一次 False（头帧）之后 True：不再泵 body、不泄漏。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "c.bin"
        path.write_bytes(b"q" * 1024)
        sink = Sink(ok=True)
        sink.fail_first = 1
        with Capture() as cap:
            tunnel = _make_tunnel(str(root), sink, chunk_size=256)
            tunnel.handle_frame(_req("s4", str(path)))
            _wait_stream_gone(tunnel, "s4", timeout=1.0)
            # 只尝试发了头帧一次，之后即使 sink 已恢复也不应再发 body
            assert sink.calls == 1, f"头帧失败后仍在发送：{sink.attempts}"
            assert not any(
                f.get("type") == "relay.http.res.body" for f in sink.attempts
            ), sink.attempts
            assert not tunnel._streams
            threads = _wait_threads_gone(1.0)
            assert not threads, threads
            os.remove(path)

            # 列目录 HEAD 路径的头帧失败同样不继续（也不发零字节 last:true）
            sink2 = Sink(ok=True)
            sink2.fail_first = 1
            tunnel2 = _make_tunnel(str(root), sink2)
            tunnel2.handle_frame(_req("s5", str(root) + "?__tb_list=1", method="HEAD"))
            _wait_stream_gone(tunnel2, "s5", timeout=1.0)
            assert sink2.calls == 1, sink2.attempts
            assert not tunnel2._streams
        assert "响应头发送失败" in cap.text(), cap.text()


def test_run_backoff_aborts_inflight_streams() -> None:
    """_run() 收到 1011（BACKOFF）前必须中止在途文件流并释放槽位。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "d.bin"
        path.write_bytes(b"w" * 4096)
        tickets = StubTickets()
        worker = RelayWorker(
            port_provider=lambda: 0,
            tickets=tickets,
            base_provider=lambda: "ws://127.0.0.1:1",
            roots_provider=lambda: [str(root)],
        )
        # 伪造"已连接"：send_frame 入队即成功（不需要真 WS 泵线程）
        worker._connection._ws = object()
        gate = threading.Event()
        calls = {"n": 0}

        def fake_run_once() -> CloseInfo:
            calls["n"] += 1
            if calls["n"] == 1:
                gate.wait(3.0)
                return CloseInfo(code=1011, reason="server error")
            return CloseInfo(code=1000, reason="stop-test")

        worker._connection.run_once = fake_run_once  # type: ignore[method-assign]
        worker._sleep = lambda _s: None  # type: ignore[method-assign]
        with Capture() as cap:
            runner = threading.Thread(target=worker._run, daemon=True, name="dt-test-run")
            runner.start()
            worker.tunnel.handle_frame(
                _req(
                    "b1",
                    str(path),
                    actor={"account": "acct", "role": "phone", "scopes": ["remote.file"]},
                )
            )
            # 等流确实进入 _streams（此时它在等 credit）
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with worker.tunnel._lock:
                    if "b1" in worker.tunnel._streams:
                        break
                time.sleep(0.01)
            with worker.tunnel._lock:
                stream = worker.tunnel._streams.get("b1")
            assert stream is not None, "测试准备失败：流未进入 _streams"
            gate.set()
            runner.join(timeout=3.0)
            assert not runner.is_alive(), "_run() 线程未结束"
            with worker.tunnel._lock:
                assert not worker.tunnel._streams, worker.tunnel._streams
            assert stream.cancelled is True, "在途流应被标 cancelled"
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and not stream.done:
                time.sleep(0.01)
            assert stream.done, "流线程未退出"
            threads = _wait_threads_gone(1.0)
            assert not threads, f"流线程残留：{threads}"
            os.remove(path)
        # 1011 → 退避路径应在日志里看到"中止 1 条在途流"
        assert "中止 1 条在途流" in cap.text(), cap.text()
        assert "connection_closed:1011" in cap.text(), cap.text()


# --------------------------------------------------------------------------- #
# P1-2
# --------------------------------------------------------------------------- #
def test_ensure_worker_rebuilds_after_stop_codes() -> None:
    """4001 / 4003 / 4029 → STOP → ensure_worker() 重建新实例且幂等。"""
    for code in (4001, 4003, 4029):
        opened = {"n": 0}

        def on_open(conn, _code=code) -> None:
            opened["n"] += 1
            conn.send_json({"type": "relay.hello", "pod": "p-test", "conn_id": f"c{opened['n']}"})
            if opened["n"] == 1:
                time.sleep(0.05)
                conn.close(_code)

        server = FakeWSServer(lambda conn, text: None, on_open=on_open).start()
        base = f"ws://127.0.0.1:{server.port}"
        try:
            worker1 = relay_agent.start_worker(
                port_provider=lambda: 0,
                tickets=StubTickets(),
                base_provider=lambda: base,
            )
            assert worker1 is not None
            deadline = time.monotonic() + 5
            while worker1.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert not worker1.is_alive(), f"收到 {code} 后 worker 线程应结束（STOP）"
            assert worker1.state.stopped_reason, "STOP 必须记录原因"
            status = relay_agent.worker_status()
            assert "已停止（" in status and f"close={code}" in status, status

            worker2 = relay_agent.ensure_worker()
            assert worker2 is not None and worker2 is not worker1, "ensure_worker 应重建新 worker"
            assert worker2.is_alive(), f"{code} 后 ensure_worker 得到的新 worker 必须活着"
            assert relay_agent.ensure_worker() is worker2, "已活着时 ensure_worker 应返回同一实例"
            # 新 worker 应真的重新连上中继
            deadline = time.monotonic() + 5
            while opened["n"] < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert opened["n"] == 2, f"{code} 后新 worker 应重新连上中继，实际连接数 {opened['n']}"
        finally:
            relay_agent.stop_worker()
            server.stop()


def test_ensure_worker_keeps_saved_platform_token_provider() -> None:
    """platform_token_provider=None 的二次 start_worker / ensure_worker 仍保留已保存 provider。"""
    saved_env = os.environ.pop(relay_config.DEVICE_RELAY_ENV, None)
    old_rt_root = credentials_mod.rt.ROOT
    with tempfile.TemporaryDirectory() as tmp:
        credentials_mod.rt.ROOT = Path(tmp)
        provider = lambda: "plat-saved-123"  # noqa: E731
        try:
            worker1 = relay_agent.start_worker(
                port_provider=lambda: 0,
                platform_token_provider=provider,
                tickets=None,
                base_provider=lambda: "ws://127.0.0.1:1",
            )
            assert worker1 is not None
            assert worker1.tickets._platform_token() == "plat-saved-123"
            relay_agent.stop_worker()

            # 第二次显式 start_worker：platform_token_provider=None 不能覆盖已保存值
            worker2 = relay_agent.start_worker(
                port_provider=lambda: 0,
                platform_token_provider=None,
                tickets=None,
                base_provider=lambda: "ws://127.0.0.1:1",
            )
            assert worker2 is not None and worker2 is not worker1
            assert worker2.tickets._platform_token() == "plat-saved-123", \
                "二次 start_worker(provider=None) 丢失了已保存的 platform_token_provider"
            relay_agent.stop_worker()

            # ensure_worker() 重建同样使用已保存 provider
            worker3 = relay_agent.ensure_worker()
            assert worker3 is not None and worker3.is_alive()
            assert worker3.tickets._platform_token() == "plat-saved-123", \
                "ensure_worker 重建的 worker 丢失了已保存的 platform_token_provider"
        finally:
            relay_agent.stop_worker()
            credentials_mod.rt.ROOT = old_rt_root
            if saved_env is None:
                os.environ.pop(relay_config.DEVICE_RELAY_ENV, None)
            else:
                os.environ[relay_config.DEVICE_RELAY_ENV] = saved_env


def test_request_pairing_code_bridge_calls_ensure_worker() -> None:
    """设置页桥接 relay_request_pairing_code 成功路径调用 ensure_worker（异常只 warning 不打断）。"""
    from desktop import main as main_mod

    api = main_mod.Api.__new__(main_mod.Api)
    calls = {"ensure": 0}
    orig_code = relay_agent.request_pairing_code
    orig_ensure = relay_agent.ensure_worker
    relay_agent.request_pairing_code = lambda **kw: PairingCode(  # type: ignore[assignment]
        code="123456", expires_in=300, device_id="m_test", issued_at=time.time()
    )
    relay_agent.ensure_worker = lambda: calls.__setitem__("ensure", calls["ensure"] + 1)  # type: ignore[assignment]
    try:
        res = api.relay_request_pairing_code()
        assert calls["ensure"] == 1, calls
        assert res["ok"] is True, res
        assert res["code"]["code"] == "123456", res
        assert res["code"]["expires_in"] == 300, res
        assert res["code"]["remaining"] > 0, res
        assert res["code"]["device_id"] == "m_test", res

        # ensure_worker 抛异常：只 warning，配对码照常返回
        def boom():
            raise RuntimeError("boom")

        relay_agent.ensure_worker = boom  # type: ignore[assignment]
        with Capture("dt.main") as cap:
            res2 = api.relay_request_pairing_code()
        assert res2["ok"] is True, res2
        assert res2["code"]["code"] == "123456", res2
        assert "拉起遥控通道失败" in cap.text(), cap.text()

        # 申领失败：返回结构化失败 dict，不再拉 worker
        calls["ensure"] = 0
        relay_agent.ensure_worker = lambda: calls.__setitem__("ensure", calls["ensure"] + 1)  # type: ignore[assignment]

        def fail(**kw):
            raise PairingAuthError("HTTP 403", status=403, code="forbidden")

        relay_agent.request_pairing_code = fail  # type: ignore[assignment]
        res3 = api.relay_request_pairing_code()
        assert res3["ok"] is False, res3
        assert res3["status"] == 403 and res3["error_code"] == "forbidden", res3
        assert "HTTP 403" in res3["error"], res3
        assert calls["ensure"] == 0, calls
    finally:
        relay_agent.request_pairing_code = orig_code  # type: ignore[assignment]
        relay_agent.ensure_worker = orig_ensure  # type: ignore[assignment]


# --------------------------------------------------------------------------- #
# P2
# --------------------------------------------------------------------------- #
def test_send_frame_droppable_semantics() -> None:
    conn = RelayConnection(tickets=StubTickets(), base_provider=lambda: "ws://127.0.0.1:1")
    assert conn.send_frame("x") is False, "未连接必须返回 False"
    conn._ws = object()

    for i in range(connection_mod._OUTBOX_MAX):
        assert conn.send_frame(f"m{i}") is True
    assert conn._outbox.full()
    # droppable=True：丢最旧塞最新成功 → 返回 True
    assert conn.send_frame("newest") is True
    drained = []
    while True:
        try:
            drained.append(conn._outbox.get_nowait())
        except Exception:  # noqa: BLE001
            break
    assert len(drained) == connection_mod._OUTBOX_MAX, len(drained)
    assert drained[0] == "m1" and drained[-1] == "newest", (drained[0], drained[-1])

    # droppable=False：队列满 → 阻塞到超时后返回 False
    for i in range(connection_mod._OUTBOX_MAX):
        conn._outbox.put_nowait(f"f{i}")
    old_timeout = connection_mod._OUTBOX_PUT_TIMEOUT
    connection_mod._OUTBOX_PUT_TIMEOUT = 0.15
    try:
        started = time.monotonic()
        res = conn.send_frame("tunnel-frame", droppable=False)
        elapsed = time.monotonic() - started
        assert res is False, "队列满且超时应返回 False"
        assert elapsed >= 0.10, f"不可丢弃帧应阻塞等待（实际 {elapsed:.3f}s）"

        # 阻塞期间有人腾出位置 → 返回 True
        def drain_one() -> None:
            time.sleep(0.1)
            conn._outbox.get_nowait()

        threading.Thread(target=drain_one, daemon=True).start()
        connection_mod._OUTBOX_PUT_TIMEOUT = 2.0
        assert conn.send_frame("tunnel-frame-2", droppable=False) is True
    finally:
        connection_mod._OUTBOX_PUT_TIMEOUT = old_timeout


def test_head_listing_zero_body_last_true() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "a.txt").write_bytes(b"abc")
        sink = Sink(ok=True)
        with Capture():
            tunnel = _make_tunnel(str(root), sink)
            tunnel.handle_frame(_req("lh1", str(root) + "?__tb_list=1", method="HEAD"))
            head = sink.wait_for(
                lambda f: f.get("sid") == "lh1" and f.get("type") == "relay.http.res"
            )
            assert head["status"] == 200, head
            assert head["headers"]["content-type"] == LIST_CONTENT_TYPE, head["headers"]
            assert int(head["headers"]["content-length"]) > 0, head["headers"]
            last = sink.wait_for(
                lambda f: f.get("sid") == "lh1" and f.get("type") == "relay.http.res.body"
            )
            assert last["seq"] == 2, last
            assert last["bytes"] == 0 and last["last"] is True and last["data"] == "", last
            time.sleep(0.1)
            bodies = [
                f
                for f in sink.frames
                if f.get("sid") == "lh1" and f.get("type") == "relay.http.res.body"
            ]
            assert len(bodies) == 1, f"HEAD 列目录不应发目录项 body：{bodies}"
            _wait_stream_gone(tunnel, "lh1", timeout=1.0)


def test_clean_headers_rejects_control_chars() -> None:
    out = tunnel_mod._clean_headers(
        {
            "Content-Type": "text/plain\r\nX-Injected: 1",
            "etag": 'ok-"1"',
            "content-length": "12",
            "x-not-allowed": "whatever",
            "content-disposition": "inline\x00evil",
            "last-modified": "Mon, 01 Jan 2024 00:00:00 GMT\r",
        }
    )
    assert "content-type" not in out, out
    assert "content-disposition" not in out, out
    assert "last-modified" not in out, out
    assert "x-not-allowed" not in out, out
    assert out == {"etag": 'ok-"1"', "content-length": "12"}, out


def test_split_list_query_hidden_only_is_plain_path() -> None:
    assert split_list_query("/data/dir?__tb_hidden=1") == (
        "/data/dir?__tb_hidden=1",
        False,
        False,
    )
    # 既有语义不变
    assert split_list_query("/data/dir?__tb_list=0") == ("/data/dir", False, False)
    assert split_list_query("/data/dir?__tb_list=1&__tb_hidden=1") == (
        "/data/dir",
        True,
        True,
    )


def test_sanitize_for_log_filters_c1_and_line_separators() -> None:
    raw = "a\x85b\x9fc\u2028d\u2029e\x7f\n"
    cleaned = sanitize_for_log(raw, 100)
    assert "\x85" not in cleaned and "\x9f" not in cleaned, repr(cleaned)
    assert "\u2028" not in cleaned and "\u2029" not in cleaned, repr(cleaned)
    assert "\n" not in cleaned and "\x7f" not in cleaned, repr(cleaned)
    assert cleaned.startswith("a b c d e"), repr(cleaned)


def test_request_body_uses_bounded_workers() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sink = Sink(ok=True)
        with Capture():
            tunnel = _make_tunnel(str(root), sink)
            for i in range(24):
                sid = f"rb{i:02d}"
                tunnel.handle_frame(
                    {
                        "type": "relay.http.req.body",
                        "sid": sid,
                        "seq": 2,
                        "bytes": 3,
                        "data": base64.b64encode(b"abc").decode("ascii"),
                        "last": True,
                    }
                )
            for i in range(24):
                sid = f"rb{i:02d}"
                sink.wait_for(
                    lambda f, s=sid: f.get("sid") == s and f.get("type") == "relay.http.err"
                )
            workers = [
                t.name
                for t in threading.enumerate()
                if t.name.startswith("dt-tunnel-reqbody") and t.is_alive()
            ]
            assert len(workers) <= tunnel_mod._BODY_WORKERS, workers
            assert tunnel._body_workers_started is True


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
