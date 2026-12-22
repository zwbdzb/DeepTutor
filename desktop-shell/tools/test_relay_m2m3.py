# -*- coding: utf-8 -*-
"""手机遥控 M2（配对码出口）+ M3（文件隧道接收端）· 桌面侧测试。

运行：
    desktop-shell/.venv/Scripts/python.exe tools/test_relay_m2m3.py

脚本式测试（与 test_relay_m1.py 同款，不用 pytest）。
覆盖 prompt-pc-m2m3.md 里可自动化的部分：

* §1.1 配对码：URL/头/体字段、name/platform 截断、401 重试一次、403 放弃、
  5xx 退避 1s/3s/9s、日志清 CR/LF、托盘弹框展示 + 倒计时
* §1.2 STOP 后 ``start_worker`` 重新拉起
* §1.3 握手期 ``X-Relay-Close-Code``（4008 → 永久停止；1013 → 过载退避）
* §3.2 可访问目录优先级（env > relay_config.json > 空=禁用）与托盘勾选持久化
* §3.3 remote.file 授权 + phoneId→scopes 缓存（10 分钟过期 / 4003 失效）
* §3.4 列目录协议（query 拆分、排序、隐藏项、截断、错误码）
* §3.5/§5/§6 FileTunnel 帧契约：seq、credit/ack、Range 206/416、HEAD、空文件、
  取消即停、response 头白名单、错误码与 message 不泄露路径
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))  # _fake_ws.py（测试辅助，不是产品代码）

from desktop import relay as relay_agent  # noqa: E402
from desktop.relay import config as relay_config  # noqa: E402
from desktop.relay import file_tunnel as tunnel_mod  # noqa: E402
from desktop.relay import pairing as pairing_mod  # noqa: E402
from desktop.relay.connection import (  # noqa: E402
    CloseAction,
    RelayConnection,
    close_code_from_headers,
    next_backoff,
    parse_close_code,
    plan_for_close,
)
from desktop.relay.credentials import RelayTicket  # noqa: E402
from desktop.relay.file_tunnel import (  # noqa: E402
    LIST_CONTENT_TYPE,
    MAX_CHUNK_BYTES,
    RESPONSE_HEADER_WHITELIST,
    FileTunnel,
    ScopeAuthorizer,
    TunnelError,
    build_directory_listing,
    fetch_pair_scopes,
    parse_range,
    resolve_within_roots,
    split_list_query,
)
from desktop.relay.pairing import (  # noqa: E402
    PairingAuthError,
    PairingCode,
    PairingError,
    PairingService,
    detect_platform,
    sanitize_for_log,
)
from _fake_ws import FakeWSServer  # noqa: E402


# --------------------------------------------------------------------------- #
# 测试辅助
# --------------------------------------------------------------------------- #
class Capture(logging.Handler):
    """挂到 ``dt.relay`` 上收所有子 logger 的日志（INFO 级）。"""

    def __init__(self, name: str = "dt.relay") -> None:
        super().__init__(level=logging.DEBUG)
        self._logger = logging.getLogger(name)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def __enter__(self) -> "Capture":
        self._old_level = self._logger.level
        self._old_propagate = self._logger.propagate
        self._logger.setLevel(logging.DEBUG)
        self._logger.addHandler(self)
        return self

    def __exit__(self, *exc_info) -> None:
        self._logger.removeHandler(self)
        self._logger.setLevel(self._old_level)
        self._logger.propagate = self._old_propagate

    def messages(self) -> list[str]:
        return [r.getMessage() for r in self.records]

    def text(self) -> str:
        return "\n".join(self.messages())


class StubTickets:
    """最小票管理器替身：只实现 RelayConnection / PairingService / ScopeAuthorizer 用到的面。"""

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
            refresh_token="",
            device_id=self.device_id,
            account_id="acct-test",
            expires_at=time.time() + 3600,
            refresh_expires_at=time.time() + 86400,
        )

    def invalidate_access(self) -> None:
        self.invalidations += 1


class OneShotHTTP:
    """本地临时 HTTP 服务：``responder(method, path, headers, body) -> (status, headers|None, payload)``。"""

    def __init__(self, responder) -> None:
        self.responder = responder
        self.requests: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:  # noqa: D401  静音测试日志
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                owner.requests.append(
                    {"method": self.command, "path": self.path, "headers": headers, "body": raw}
                )
                status, extra, payload = owner.responder(self.command, self.path, headers, raw)
                if isinstance(payload, (dict, list)):
                    payload = json.dumps(payload).encode("utf-8")
                elif isinstance(payload, str):
                    payload = payload.encode("utf-8")
                self.send_response(int(status))
                out = {"Content-Type": "application/json", "Content-Length": str(len(payload))}
                out.update(extra or {})
                for k, v in out.items():
                    self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        try:
            self._server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._server.server_close()
        except Exception:  # noqa: BLE001
            pass
        self._thread.join(timeout=2)

    def __enter__(self) -> "OneShotHTTP":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


class _AllowAll:
    def allowed(self, actor) -> bool:
        return True

    def invalidate(self) -> None:
        pass


class TunnelHarness:
    """捕获 FileTunnel 发出的帧，并驱动 ack / cancel。"""

    def __init__(
        self,
        roots,
        *,
        chunk_size: int = MAX_CHUNK_BYTES,
        authorizer=None,
        tickets=None,
    ) -> None:
        self.frames: list[dict] = []
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.tickets = tickets or StubTickets()
        roots_provider = roots if callable(roots) else (lambda: list(roots))
        self.tunnel = FileTunnel(
            send_to_relay=self._send,
            tickets=self.tickets,
            roots_provider=roots_provider,
            http_base_provider=lambda: "http://127.0.0.1:1",
            authorizer=authorizer or _AllowAll(),
            chunk_size=chunk_size,
        )

    def _send(self, text: str) -> bool:
        frame = json.loads(text)
        with self.cond:
            self.frames.append(frame)
            self.cond.notify_all()
        return True

    def send(self, frame: dict) -> bool:
        return self.tunnel.handle_frame(frame)

    def req(self, sid: str, path: str, *, method: str = "GET", headers=None, actor=None) -> bool:
        return self.send(
            {
                "type": "relay.http.req",
                "sid": sid,
                "seq": 1,
                "method": method,
                "path": path,
                "headers": headers or {},
                "bodyLen": 0,
                "actor": actor if actor is not None else {"account": "acct", "role": "phone"},
            }
        )

    def ack(self, sid: str, n: int = MAX_CHUNK_BYTES) -> bool:
        return self.send({"type": "relay.http.ack", "sid": sid, "bytes": n})

    def cancel(self, sid: str, reason: str = "user_cancel") -> bool:
        return self.send({"type": "relay.http.cancel", "sid": sid, "reason": reason})

    def wait_count(self, n: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        with self.cond:
            while len(self.frames) < n:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(
                        f"等帧超时：期望 >= {n} 帧，实际 {len(self.frames)}：{self.frames[-2:]}"
                    )
                self.cond.wait(remaining)

    def wait_for(self, pred, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                for frame in self.frames:
                    if pred(frame):
                        return frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"等帧超时（已有 {len(self.frames)} 帧）：{self.frames[-2:]}")
                self.cond.wait(remaining)

    def assert_no_new_frames(self, count_before: int, seconds: float = 0.25) -> None:
        time.sleep(seconds)
        with self.lock:
            extra = self.frames[count_before:]
        assert not extra, f"期望期间没有新帧，实际多了 {len(extra)} 帧：{extra[:2]}"

    def wait_done(self, sid: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.tunnel._lock:
                if sid not in self.tunnel._streams:
                    return
            time.sleep(0.01)
        raise AssertionError(f"流 {sid} 线程没有结束")


def _decode(frame: dict) -> bytes:
    return base64.b64decode(frame["data"])


def _read_until_last(harness: TunnelHarness, sid: str, *, max_acks: int = 200) -> list[dict]:
    """顺序发 ack 直到收到 ``last:true`` 的 body 帧；返回这期间的所有 body 帧。"""
    start = len(harness.frames)
    body_frames: list[dict] = []
    for _ in range(max_acks):
        harness.ack(sid, MAX_CHUNK_BYTES)
        deadline = time.monotonic() + 5.0
        with harness.cond:
            while True:
                for frame in harness.frames[start:]:
                    if frame.get("sid") == sid and frame.get("type") == "relay.http.res.body":
                        if frame not in body_frames:
                            body_frames.append(frame)
                        if frame.get("last"):
                            return body_frames
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"没等到 last:true（已有 {len(body_frames)} 个 body 帧）")
                harness.cond.wait(remaining)
    raise AssertionError("ack 次数超上限仍未结束")


def _collect_body(harness: TunnelHarness, sid: str) -> tuple[dict, bytes]:
    """读一条已完成的小响应：返回 (res 头帧, 完整 body 字节)。"""
    head = harness.wait_for(lambda f: f.get("sid") == sid and f.get("type") == "relay.http.res")
    frames = _read_until_last(harness, sid)
    return head, b"".join(_decode(f) for f in frames)


# --------------------------------------------------------------------------- #
# §1.1 配对码
# --------------------------------------------------------------------------- #
def test_pairing_request_contract() -> None:
    def responder(method, path, headers, body):
        return 200, None, {"code": "654321", "expires_in": 300, "device_id": "m_0123456789ab"}

    with OneShotHTTP(responder) as srv:
        tickets = StubTickets(tokens=("desk-access-token",))
        service = PairingService(
            tickets=tickets,
            http_base_provider=lambda: srv.base,
            name_provider=lambda: "PC-TEST",
            platform_provider=lambda: "windows",
            post=pairing_mod.post_pairing,
        )
        with Capture() as cap:
            code = service.request_code()

        assert len(srv.requests) == 1, srv.requests
        req = srv.requests[0]
        # 地址是 /relay/pairing，不是 /v1/relay/pairing
        assert req["method"] == "POST" and req["path"] == "/relay/pairing", req
        assert req["headers"].get("authorization") == "Bearer desk-access-token", req["headers"]
        assert req["headers"].get("content-type", "").startswith("application/json"), req["headers"]
        body = json.loads(req["body"].decode("utf-8"))
        assert body == {"name": "PC-TEST", "platform": "windows"}, body
        assert set(body) == {"name", "platform"}, "请求体字段一个不能多一个不能少"

        assert isinstance(code, PairingCode)
        assert code.code == "654321" and code.expires_in == 300
        assert code.device_id == "m_0123456789ab"  # 不自己生成 device_id
        assert code.remaining(now=code.issued_at + 10) == 290
        assert code.expired(now=code.issued_at + 300)
        assert "654321" not in code.redacted()

        text = cap.text()
        assert "已申领配对码 code=654321 expires_in=300s device=m_0123456789ab" in text, text
        assert "name=PC-TEST platform=windows" in text, text


def test_pairing_name_platform_truncation_and_platform_map() -> None:
    payloads: list[dict] = []

    def fake_post(url, token, payload, timeout):
        payloads.append(dict(payload))
        return 200, {"code": "111222", "expires_in": 300, "device_id": "m_0123456789ab"}

    service = PairingService(
        tickets=StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        post=fake_post,
        name_provider=lambda: "N" * 300,
        platform_provider=lambda: "windows",
        sleep=lambda _s: None,
    )
    service.request_code()
    assert len(payloads) == 1
    assert payloads[0]["name"] == "N" * 128, len(payloads[0]["name"])

    assert detect_platform("win32") == "windows"
    assert detect_platform("darwin") == "macos"
    assert detect_platform("linux") == "linux"
    assert detect_platform("freebsd13") == "unknown"
    assert detect_platform("") == "unknown"
    # 默认名来自 socket.gethostname() 且 ≤ 128
    name = pairing_mod.machine_name()
    assert isinstance(name, str) and len(name) <= 128


def test_pairing_401_retries_once_with_new_ticket() -> None:
    calls: list[str] = []

    def fake_post(url, token, payload, timeout):
        calls.append(token)
        if len(calls) == 1:
            return 401, {}
        return 200, {"code": "222333", "expires_in": 300, "device_id": "m_0123456789ab"}

    tickets = StubTickets(tokens=("t1", "t2"))
    service = PairingService(
        tickets=tickets,
        http_base_provider=lambda: "https://relay.test",
        post=fake_post,
        sleep=lambda _s: None,
    )
    with Capture() as cap:
        code = service.request_code()
    assert code.code == "222333"
    assert calls == ["t1", "t2"], calls
    assert tickets.invalidations == 1
    assert "重新换票后重试一次" in cap.text()

    # 连续两次 401 → 放弃（只重试一次）
    calls2: list[str] = []

    def always_401(url, token, payload, timeout):
        calls2.append(token)
        return 401, {}

    tickets2 = StubTickets(tokens=("a1", "a2", "a3"))
    service2 = PairingService(
        tickets=tickets2,
        http_base_provider=lambda: "https://relay.test",
        post=always_401,
        sleep=lambda _s: None,
    )
    with Capture() as cap:
        try:
            service2.request_code()
        except PairingAuthError as exc:
            assert exc.status == 401
        else:
            raise AssertionError("两次 401 应抛 PairingAuthError")
    assert len(calls2) == 2, calls2
    assert tickets2.invalidations == 1
    assert "HTTP 401" in cap.text()


def test_pairing_403_gives_up_without_retry() -> None:
    posts: list[int] = []
    sleeps: list[float] = []

    def fake_post(url, token, payload, timeout):
        posts.append(1)
        return 403, {}

    service = PairingService(
        tickets=StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        post=fake_post,
        sleep=sleeps.append,
    )
    with Capture() as cap:
        try:
            service.request_code()
        except PairingAuthError as exc:
            assert exc.status == 403 and not exc.retryable
        else:
            raise AssertionError("403 应抛 PairingAuthError")
    assert len(posts) == 1, "403 不允许重试"
    assert sleeps == [], "403 不允许退避重试"
    assert "放弃" in cap.text()


def test_pairing_5xx_backoff() -> None:
    # 3 次 503 后成功 → 退避 1s / 3s / 9s
    sleeps: list[float] = []
    seq = iter([503, 503, 503, 200])

    def fake_post(url, token, payload, timeout):
        status = next(seq)
        if status == 200:
            return 200, {"code": "333444", "expires_in": 300, "device_id": "m_0123456789ab"}
        return status, {}

    service = PairingService(
        tickets=StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        post=fake_post,
        sleep=sleeps.append,
    )
    with Capture() as cap:
        code = service.request_code()
    assert code.code == "333444"
    assert sleeps == [1.0, 3.0, 9.0], sleeps
    assert "503" in cap.text()

    # 一直 500 → 共 4 次尝试后放弃，异常 retryable=True
    sleeps2: list[float] = []
    posts2: list[int] = []

    def always_500(url, token, payload, timeout):
        posts2.append(1)
        return 500, {}

    service2 = PairingService(
        tickets=StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        post=always_500,
        sleep=sleeps2.append,
    )
    try:
        service2.request_code()
    except PairingError as exc:
        assert not isinstance(exc, PairingAuthError)
        assert exc.status == 500 and exc.retryable
    else:
        raise AssertionError("持续 500 应抛 PairingError")
    assert len(posts2) == 4, posts2
    assert sleeps2 == [1.0, 3.0, 9.0], sleeps2

    # 网络异常同样退避重试 3 次
    sleeps3: list[float] = []
    posts3: list[int] = []

    def net_error(url, token, payload, timeout):
        posts3.append(1)
        raise OSError("connection reset")

    service3 = PairingService(
        tickets=StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        post=net_error,
        sleep=sleeps3.append,
    )
    try:
        service3.request_code()
    except PairingError as exc:
        assert exc.retryable and exc.status == 0
    else:
        raise AssertionError("网络错误应抛 PairingError")
    assert len(posts3) == 4 and sleeps3 == [1.0, 3.0, 9.0], (posts3, sleeps3)


def test_pairing_log_sanitizes_newlines() -> None:
    raw_name = "PC\nEvil\r\nINFO forged line"
    payloads: list[dict] = []

    def fake_post(url, token, payload, timeout):
        payloads.append(dict(payload))
        return 200, {"code": "444555", "expires_in": 300, "device_id": "m_0123456789ab"}

    service = PairingService(
        tickets=StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        post=fake_post,
        name_provider=lambda: raw_name,
        platform_provider=lambda: "windows",
        sleep=lambda _s: None,
    )
    with Capture() as cap:
        service.request_code()
    # 发给中继的原值可保留（入库，不进我们日志）
    assert payloads[0]["name"] == raw_name
    # 日志里绝不能出现裸换行 / 伪造的第二行
    for message in cap.messages():
        assert "\n" not in message and "\r" not in message, repr(message)
    assert any("name=PC Evil  INFO forged line" in m for m in cap.messages()), cap.messages()
    assert not any(m.startswith("INFO forged") for m in cap.messages())

    assert sanitize_for_log("a\nb\rc\x00d\x7f") == "a b c d"
    cleaned = sanitize_for_log("x" * 50, 10)
    assert len(cleaned) <= 10 and cleaned.endswith("…")


def test_pairing_uses_device_relay_http_base() -> None:
    """默认地址解析走 resolve_device_relay_http（同源同 host，不补 /v1）。"""
    saved = os.environ.get("DEVICE_RELAY_BASE")
    urls: list[str] = []

    def fake_post(url, token, payload, timeout):
        urls.append(url)
        return 200, {"code": "555666", "expires_in": 300, "device_id": "m_0123456789ab"}

    try:
        os.environ["DEVICE_RELAY_BASE"] = "https://relay.example.test/some/path"
        expected_base = relay_config.resolve_device_relay_http()
        assert expected_base == "https://relay.example.test", expected_base
        service = PairingService(
            tickets=StubTickets(),
            post=fake_post,
            sleep=lambda _s: None,
        )
        service.request_code()
        assert urls == ["https://relay.example.test/relay/pairing"], urls

        # 未配置环境变量/endpoints.json：回落到内置生产域名（wss → https 同 host）
        os.environ.pop("DEVICE_RELAY_BASE", None)
        assert (
            relay_config.resolve_device_relay_http()
            == "https://thinkbuddy-relay.hanyoai.com"
        ), relay_config.resolve_device_relay_http()
        service_default = PairingService(
            tickets=StubTickets(),
            post=fake_post,
            sleep=lambda _s: None,
        )
        service_default.request_code()
        assert urls[-1] == "https://thinkbuddy-relay.hanyoai.com/relay/pairing", urls

        # 地址显式为空（provider 返回空串）：不发请求，直接报 device_relay_unset
        service2 = PairingService(
            tickets=StubTickets(),
            post=fake_post,
            http_base_provider=lambda: "",
            sleep=lambda _s: None,
        )
        try:
            service2.request_code()
        except PairingError as exc:
            assert exc.code == "device_relay_unset"
        else:
            raise AssertionError("device_relay_base 为空应抛 PairingError")
    finally:
        if saved is None:
            os.environ.pop("DEVICE_RELAY_BASE", None)
        else:
            os.environ["DEVICE_RELAY_BASE"] = saved


# --------------------------------------------------------------------------- #
# §1.2 STOP 后 start_worker 能重新拉起
# --------------------------------------------------------------------------- #
def test_start_worker_rebuilds_after_stop() -> None:
    conns = {"n": 0}

    def on_open(conn) -> None:
        conns["n"] += 1
        conn.send_json({"type": "relay.hello", "pod": "p-test", "conn_id": f"c{conns['n']}"})
        if conns["n"] == 1:
            time.sleep(0.05)
            conn.close(4001)  # 同设备新连接顶掉旧连接 → STOP（不重连）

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
        assert not worker1.is_alive(), "收到 4001 后 worker 线程应结束（STOP）"
        assert worker1.state.stopped_reason, "STOP 必须记录原因"
        assert conns["n"] == 1, conns

        # 入口里还留着死 worker；再调 start_worker 必须新建一个活实例
        assert relay_agent._worker is worker1
        worker2 = relay_agent.start_worker(
            port_provider=lambda: 0,
            tickets=StubTickets(),
            base_provider=lambda: base,
        )
        assert worker2 is not None and worker2 is not worker1, "应重建新 worker"
        assert worker2.is_alive(), "新 worker 必须活着"
        deadline = time.monotonic() + 5
        while conns["n"] < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert conns["n"] == 2, "新 worker 应重新连上中继"
    finally:
        relay_agent.stop_worker()
        server.stop()


# --------------------------------------------------------------------------- #
# §1.3 握手期关闭码
# --------------------------------------------------------------------------- #
def test_handshake_close_code_from_headers() -> None:
    assert parse_close_code("4008") == 4008
    assert parse_close_code(" 1013 ") == 1013
    assert parse_close_code("abc") is None
    assert parse_close_code(None) is None
    assert parse_close_code("999") is None
    assert parse_close_code("5000") is None
    assert close_code_from_headers({"X-Relay-Close-Code": "4008"}) == 4008
    assert close_code_from_headers({"x-relay-close-code": "1013"}) == 1013
    assert close_code_from_headers({}) is None
    assert close_code_from_headers(None) is None

    class _Headers:
        def __init__(self, data):
            self._data = data

        def get(self, key):
            return self._data.get(key.lower())

    assert close_code_from_headers(_Headers({"x-relay-close-code": "4008"})) == 4008


def test_handshake_reject_4008_is_permanent_stop() -> None:
    reject = (400, {"X-Relay-Close-Code": "4008"})
    server = FakeWSServer(lambda conn, text: None, handshake_reject=reject).start()
    try:
        conn = RelayConnection(
            tickets=StubTickets(),
            base_provider=lambda: f"ws://127.0.0.1:{server.port}",
        )
        with Capture() as cap:
            info = conn.run_once()
        assert info.handshake_status == 400, info
        assert info.code == 4008, info
        assert plan_for_close(info.code) is CloseAction.STOP, plan_for_close(info.code)
        text = cap.text()
        assert "X-Relay-Close-Code=4008" in text, text
        assert "4008" in info.error, info.error
    finally:
        server.stop()


def test_handshake_reject_1013_uses_overload_backoff() -> None:
    reject = (429, {"X-Relay-Close-Code": "1013", "Retry-After": "1"})
    server = FakeWSServer(lambda conn, text: None, handshake_reject=reject).start()
    try:
        conn = RelayConnection(
            tickets=StubTickets(),
            base_provider=lambda: f"ws://127.0.0.1:{server.port}",
        )
        with Capture() as cap:
            info = conn.run_once()
        assert info.handshake_status == 429, info
        assert info.code == 1013, info
        assert plan_for_close(info.code) is CloseAction.RECONNECT_BACKOFF
        # 1013 退避更狠（×2.0 / 上限 60s）且不立刻重连（1001 才立刻）
        assert plan_for_close(1013) is not CloseAction.RECONNECT_NOW
        assert next_backoff(1.0, 1013) > next_backoff(1.0, None)
        assert "X-Relay-Close-Code=1013" in cap.text()
    finally:
        server.stop()


# --------------------------------------------------------------------------- #
# §3.2 可访问目录白名单
# --------------------------------------------------------------------------- #
def test_allowed_roots_priority_and_empty_disables() -> None:
    saved_env = os.environ.get(relay_config.ROOTS_ENV)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d1 = str(root / "d1")
            d2 = str(root / "d2")
            d3 = str(root / "d3")
            for d in (d1, d2, d3):
                os.makedirs(d, exist_ok=True)

            # 没配置 → 空列表（= 文件隧道整体禁用，绝不回落到用户目录）
            os.environ.pop(relay_config.ROOTS_ENV, None)
            assert relay_config.resolve_allowed_roots(root) == []

            # 环境变量优先级最高（os.pathsep 分隔）
            os.environ[relay_config.ROOTS_ENV] = os.pathsep.join([d1, d2])
            (root / relay_config.RELAY_CONFIG_FILE).write_text(
                json.dumps({"roots": [{"path": d3, "enabled": True}]}), encoding="utf-8"
            )
            assert relay_config.resolve_allowed_roots(root) == [d1, d2]

            # 环境变量设了但为空：也算覆盖 → 禁用（不能回落到配置文件）
            os.environ[relay_config.ROOTS_ENV] = ""
            assert relay_config.resolve_allowed_roots(root) == []
            os.environ.pop(relay_config.ROOTS_ENV, None)

            # 新形态 roots（只取 enabled）
            assert relay_config.resolve_allowed_roots(root) == [d3]

            # 手写 allowed_roots 旧形态（全部启用），并验证托盘读写迁移
            (root / relay_config.RELAY_CONFIG_FILE).write_text(
                json.dumps({"allowed_roots": [d1, d2, "  " + d1 + "  "]}), encoding="utf-8"
            )
            assert relay_config.resolve_allowed_roots(root) == [d1, d2]

            store = relay_config.RelayRootStore(root)
            assert store.env_override() is False
            assert store.known() == [(d1, True), (d2, True)], store.known()
            assert store.is_enabled(d1) is True

            # 取消勾选：写 enabled=false，但条目保留（否则勾不回来）
            store.set_enabled(d2, False)
            raw = json.loads((root / relay_config.RELAY_CONFIG_FILE).read_text(encoding="utf-8"))
            assert "allowed_roots" not in raw, "旧字段应迁移为 roots"
            assert {e["path"]: e["enabled"] for e in raw["roots"]} == {d1: True, d2: False}
            assert relay_config.resolve_allowed_roots(root) == [d1]
            assert store.known() == [(d1, True), (d2, False)]

            # 添加目录：已存在返回 False 但会置启用
            assert store.add(d3) is True
            assert store.add(d3) is False
            assert store.add(d2) is False
            assert store.is_enabled(d2) is True
            assert set(relay_config.resolve_allowed_roots(root)) == {d1, d2, d3}

            # 环境变量生效时 env_override 为 True
            os.environ[relay_config.ROOTS_ENV] = d1
            assert store.env_override() is True
    finally:
        if saved_env is None:
            os.environ.pop(relay_config.ROOTS_ENV, None)
        else:
            os.environ[relay_config.ROOTS_ENV] = saved_env


def test_tunnel_startup_logs_allowed_roots() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d1 = str(Path(tmp) / "one")
        d2 = str(Path(tmp) / "two")
        os.makedirs(d1)
        os.makedirs(d2)
        with Capture() as cap:
            FileTunnel(
                send_to_relay=lambda _text: True,
                tickets=StubTickets(),
                roots_provider=lambda: [d1, d2],
                http_base_provider=lambda: "http://127.0.0.1:1",
                authorizer=_AllowAll(),
            )
        text = cap.text()
        assert "文件隧道可访问目录 2 个" in text, text
        assert os.path.realpath(d1) in text and os.path.realpath(d2) in text, text

        with Capture() as cap2:
            FileTunnel(
                send_to_relay=lambda _text: True,
                tickets=StubTickets(),
                roots_provider=lambda: [],
                http_base_provider=lambda: "http://127.0.0.1:1",
                authorizer=_AllowAll(),
            )
        assert "文件隧道整体禁用" in cap2.text(), cap2.text()


# --------------------------------------------------------------------------- #
# §3.3 授权与路径安全
# --------------------------------------------------------------------------- #
def test_resolve_within_roots_security() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "allowed"
        evil = Path(tmp) / "allowed_evil"
        root.mkdir()
        evil.mkdir()
        inside = root / "a.txt"
        inside.write_text("ok", encoding="utf-8")
        outside = evil / "b.txt"
        outside.write_text("no", encoding="utf-8")
        secret = Path(tmp) / "secret.txt"
        secret.write_text("no", encoding="utf-8")

        roots = [str(root)]
        real_inside = resolve_within_roots(str(inside), roots)
        assert os.path.normcase(real_inside) == os.path.normcase(os.path.realpath(inside))

        # 同前缀兄弟目录（/a/bc vs /a/b）不能被当成子路径
        for bad in (str(outside), str(secret), str(root) + os.sep + ".." + os.sep + "secret.txt"):
            try:
                resolve_within_roots(bad, roots)
            except TunnelError as exc:
                assert exc.code == "path_not_allowed", exc
                assert str(root) not in exc.message and "secret.txt" not in exc.message
            else:
                raise AssertionError(f"不应放行：{bad}")

        # 空白名单 = 禁用
        try:
            resolve_within_roots(str(inside), [])
        except TunnelError as exc:
            assert exc.code == "path_not_allowed" and "未配置可访问目录" in exc.message
        else:
            raise AssertionError("空白名单应拒绝")

        # 相对路径 / 控制字符
        for bad in ("relative.txt", str(inside) + "\x00", "a\nb"):
            try:
                resolve_within_roots(bad, roots)
            except TunnelError as exc:
                assert exc.code == "path_not_allowed", exc
            else:
                raise AssertionError(f"不应放行：{bad!r}")

        # 软链逃逸：指向白名单外的软链必须被 realpath 拦下
        link = root / "link_out"
        try:
            os.symlink(str(secret), str(link), target_is_directory=False)
        except (OSError, NotImplementedError):
            link = None  # Windows 无权限创建软链时跳过这一段
        if link is not None:
            try:
                resolve_within_roots(str(link), roots)
            except TunnelError as exc:
                assert exc.code == "path_not_allowed", exc
            else:
                raise AssertionError("指向白名单外的软链不应放行")

        # 中继转发形态：百分号编码 + Windows 盘符前导斜杠（/C:/...）
        spaced = root / "a b.txt"
        spaced.write_text("sp", encoding="utf-8")
        encoded = str(spaced).replace("%", "%25").replace(" ", "%20")
        if os.name == "nt":
            encoded = "/" + encoded.replace("\\", "/")
        real_spaced = resolve_within_roots(encoded, roots)
        assert os.path.normcase(real_spaced) == os.path.normcase(
            os.path.realpath(spaced)
        ), real_spaced

        # %2e%2e 解码后仍逃不出白名单（归一后 realpath + commonpath 拦下）
        trap = str(root) + os.sep + "%2e%2e" + os.sep + "secret.txt"
        if os.name == "nt":
            trap = "/" + trap.replace("\\", "/")
        try:
            resolve_within_roots(trap, roots)
        except TunnelError as exc:
            assert exc.code == "path_not_allowed", exc
        else:
            raise AssertionError("编码穿越不应放行")


def test_scope_authorizer_cache_and_actor_forms() -> None:
    clock = {"now": 1000.0}
    calls: list[tuple[str, str]] = []
    pairs = {
        "p1": frozenset({"remote.file"}),
        "p2": frozenset({"chat"}),
    }

    def fetch(base, token, timeout):
        calls.append((base, token))
        return dict(pairs)

    auth = ScopeAuthorizer(
        StubTickets(tokens=("scope-token",)),
        http_base_provider=lambda: "https://relay.test",
        fetch=fetch,
        clock=lambda: clock["now"],
        ttl=600.0,
    )
    # actor 自带 scopes：直接用，不拉配对列表
    assert auth.allowed({"scopes": ["remote.file"], "phoneId": "p2"}) is True
    assert auth.allowed({"scopes": ("remote.file",), "phoneId": "p2"}) is True
    assert auth.allowed({"scopes": [], "phoneId": "p1"}) is False
    assert calls == [], "带 scopes 时不应触发回落拉取"

    # 没有 scopes：回落到 GET /relay/pairing 缓存
    assert auth.allowed({"phoneId": "p1"}) is True
    assert auth.allowed({"phoneId": "p2"}) is False
    assert auth.allowed({"phone_id": "p1"}) is True
    assert auth.allowed({"phoneId": "unknown"}) is False
    assert auth.allowed({}) is False, "多于一条配对且缺 phoneId 必须拒绝（不猜）"
    assert auth.allowed(None) is False
    assert len(calls) == 1, calls
    assert calls[0] == ("https://relay.test", "scope-token")

    # 10 分钟过期后重新拉取
    clock["now"] += 599
    assert auth.allowed({"phoneId": "p1"}) is True and len(calls) == 1
    clock["now"] += 2
    assert auth.allowed({"phoneId": "p1"}) is True and len(calls) == 2

    # invalidate（配对变化 / 4003）后重新拉取
    auth.invalidate()
    assert auth.allowed({"phoneId": "p1"}) is True and len(calls) == 3

    # 只有一条配对 + 缺 phoneId → 就用那一条
    single = ScopeAuthorizer(
        StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        fetch=lambda b, t, to: {"only": frozenset({"remote.file"})},
        clock=lambda: clock["now"],
    )
    assert single.allowed({}) is True
    assert single.allowed({"phoneId": "other"}) is False

    # 拉取失败 → fail closed
    def broken(base, token, timeout):
        raise RuntimeError("network down")

    failing = ScopeAuthorizer(
        StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        fetch=broken,
        clock=lambda: clock["now"],
    )
    with Capture() as cap:
        assert failing.allowed({"phoneId": "p1"}) is False
    assert "按无权限处理" in cap.text()

    # scopes 不是 list/tuple/set（如单个字符串）→ 视为没带，走回落（绝不能把字符串当列表遍历）
    string_calls: list[int] = []

    def fetch_string_scope(base, token, timeout):
        string_calls.append(1)
        return {"p1": frozenset({"remote.file"})}

    string_auth = ScopeAuthorizer(
        StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        fetch=fetch_string_scope,
        clock=lambda: clock["now"],
    )
    assert string_auth.allowed({"scopes": "remote.file", "phoneId": "p2"}) is False
    assert string_calls == [1]


def test_fetch_pair_scopes_http_contract() -> None:
    def responder(method, path, headers, body):
        assert method == "GET"
        return 200, None, {
            "pairs": [
                {
                    "phone_id": "p1",
                    "phone_label": "Mate 60",
                    "scopes": ["remote.file", "remote.chat"],
                    "created_at": "2026-01-01T00:00:00Z",
                },
                {"phone_id": "p2", "phone_label": "Old", "scopes": [], "created_at": "x"},
            ]
        }

    with OneShotHTTP(responder) as srv:
        mapping = fetch_pair_scopes(srv.base, "desk-token", 5.0)
        assert len(srv.requests) == 1
        req = srv.requests[0]
        assert req["method"] == "GET" and req["path"] == "/relay/pairing", req
        assert req["headers"].get("authorization") == "Bearer desk-token", req["headers"]
        assert mapping == {
            "p1": frozenset({"remote.file", "remote.chat"}),
            "p2": frozenset(),
        }, mapping


# --------------------------------------------------------------------------- #
# §3.4 列目录（纯函数 + 协议）
# --------------------------------------------------------------------------- #
def test_split_list_query() -> None:
    assert split_list_query("") == ("", False, False)
    assert split_list_query("/data/dir") == ("/data/dir", False, False)
    assert split_list_query("/data/dir?__tb_list=1") == ("/data/dir", True, False)
    assert split_list_query("/data/dir?__tb_hidden=1&__tb_list=1") == ("/data/dir", True, True)
    assert split_list_query("/data/dir?__tb_list=0") == ("/data/dir", False, False)
    # 不含这两个参数的查询串：整个字符串当路径（不吞字符）
    assert split_list_query("/data/a?b=1") == ("/data/a?b=1", False, False)


def test_build_directory_listing_rules() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "b.txt").write_bytes(b"abc")
        (root / "A.txt").write_bytes(b"12345")
        (root / "zdir").mkdir()
        (root / "adir").mkdir()
        (root / ".hidden").write_bytes(b"x")
        (root / ".hdir").mkdir()

        data, total, truncated = build_directory_listing(str(root), include_hidden=False)
        payload = json.loads(data.decode("utf-8"))
        assert set(payload) == {"path", "truncated", "entries"}, payload
        entries = payload["entries"]
        assert [e["name"] for e in entries] == ["adir", "zdir", "A.txt", "b.txt"], entries
        assert all(e["type"] == "dir" and e["size"] == 0 for e in entries[:2])
        assert [e["size"] for e in entries[2:]] == [5, 3]
        assert all(isinstance(e["mtime"], int) and e["mtime"] > 0 for e in entries)
        assert all(set(e) == {"name", "type", "size", "mtime"} for e in entries)
        assert payload["truncated"] is False
        assert total == 4 and truncated is False

        data_h, _, _ = build_directory_listing(str(root), include_hidden=True)
        names_h = [e["name"] for e in json.loads(data_h.decode("utf-8"))["entries"]]
        assert names_h == [".hdir", "adir", "zdir", ".hidden", "A.txt", "b.txt"], names_h

        # 截断：超过 limit 置 truncated=True
        data_t, total_t, truncated_t = build_directory_listing(
            str(root), include_hidden=False, limit=2
        )
        payload_t = json.loads(data_t.decode("utf-8"))
        assert payload_t["truncated"] is True and truncated_t is True
        assert len(payload_t["entries"]) == 2 and total_t == 4
        assert tunnel_mod.LIST_ENTRY_LIMIT == 2000


def test_parse_range_rules() -> None:
    size = 10 * 1024 * 1024
    assert parse_range("", size) == ("full", 0, size)
    assert parse_range(None, size) == ("full", 0, size)
    assert parse_range("bytes=1024-2047", size) == ("partial", 1024, 2047)
    assert parse_range("bytes=1024-", 4096) == ("partial", 1024, 4095)
    assert parse_range("bytes=0-999999", 4096) == ("partial", 0, 4095)
    assert parse_range("bytes=-100", 4096) == ("partial", 3996, 4095)
    assert parse_range("bytes=-999999", 4096) == ("partial", 0, 4095)
    # 越界 / 空文件 → 416
    assert parse_range("bytes=4096-", 4096) == ("unsatisfiable", 0, 0)
    assert parse_range("bytes=999999-1000000", 4096) == ("unsatisfiable", 0, 0)
    assert parse_range("bytes=0-0", 0) == ("unsatisfiable", 0, 0)
    assert parse_range("bytes=-0", 4096) == ("unsatisfiable", 0, 0)
    # 多区间 / 非法语法 / last<first → 忽略 Range 回整份
    assert parse_range("bytes=0-10,20-30", 4096) == ("full", 0, 4096)
    assert parse_range("bytes=10-5", 4096) == ("full", 0, 4096)
    assert parse_range("items=0-10", 4096) == ("full", 0, 4096)
    assert parse_range("bytes=abc-def", 4096) == ("full", 0, 4096)


# --------------------------------------------------------------------------- #
# §3.5 / §5 / §6 FileTunnel 协议行为
# --------------------------------------------------------------------------- #
def test_tunnel_full_download_credit_and_frames() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data = os.urandom(10 * 1024 * 1024)  # 10 MiB，恰好 40 块 × 256 KiB
        path = root / "big.bin"
        path.write_bytes(data)
        expected_md5 = hashlib.md5(data).hexdigest()
        sid = "a1b2c3d4e5f60718"

        with Capture() as cap:
            h = TunnelHarness([str(root)])
            h.req(sid, str(path))
            h.wait_count(1)  # res 头帧
            head = h.frames[0]
            assert head["type"] == "relay.http.res" and head["sid"] == sid, head
            assert head["seq"] == 1 and head["status"] == 200, head
            headers = head["headers"]
            assert all(k == k.lower() for k in headers), headers
            assert set(headers) <= set(RESPONSE_HEADER_WHITELIST), headers
            assert not any(k.startswith("x-") or k == "authorization" for k in headers)
            assert headers["content-length"] == str(len(data)), headers
            assert headers["accept-ranges"] == "bytes"
            assert headers.get("content-type")

            # credit 从 0 开始：没收到 ack 之前一帧 body 都不许发
            h.assert_no_new_frames(1, 0.3)
            assert "暂停发送，等待 relay.http.ack" in cap.text(), cap.text()

            # 每发一次 256 KiB ack 恰好放行一块 256 KiB
            for i in range(40):
                before = len(h.frames)
                h.ack(sid, MAX_CHUNK_BYTES)
                h.wait_count(before + 1)
                expect_seq = 2 + i
                body = h.frames[-1]
                assert body["type"] == "relay.http.res.body" and body["sid"] == sid, body
                assert body["seq"] == expect_seq, (body["seq"], expect_seq)
                raw = _decode(body)
                assert body["bytes"] == len(raw), "bytes 必须是 base64 解码后的原始字节数"
                assert len(raw) <= MAX_CHUNK_BYTES, len(raw)
                assert body["last"] is (i == 39), body["last"]
                if i == 0:
                    # 下一块必须再等一次 ack
                    h.assert_no_new_frames(len(h.frames), 0.15)

            h.assert_no_new_frames(len(h.frames), 0.2)
            h.wait_done(sid)

            bodies = [f for f in h.frames if f["type"] == "relay.http.res.body"]
            assert len(bodies) == 40, len(bodies)
            rejoined = b"".join(_decode(f) for f in bodies)
            assert len(rejoined) == len(data)
            assert hashlib.md5(rejoined).hexdigest() == expected_md5, "拼接后的内容 md5 必须一致"
            logs = cap.text()
            assert "发出 body seq=2 bytes=262144 last=False" in logs, logs[:2000]
            assert "发出 body seq=41 bytes=262144 last=True" in logs, logs[-2000:]


def test_tunnel_range_partial_416_and_head() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data = bytes((i * 31 + 7) % 256 for i in range(4096))
        path = root / "range.bin"
        path.write_bytes(data)

        with Capture():
            h = TunnelHarness([str(root)])

            # 206 Partial Content
            sid1 = "1111111111111111"
            h.req(sid1, str(path), headers={"Range": "bytes=1024-2047"})
            head, body = _collect_body(h, sid1)
            assert head["status"] == 206, head
            assert head["headers"]["content-range"] == "bytes 1024-2047/4096", head["headers"]
            assert head["headers"]["content-length"] == "1024", head["headers"]
            assert body == data[1024:2048], "206 返回字节必须与区间一致"
            bodies = [f for f in h.frames if f["sid"] == sid1 and f["type"] == "relay.http.res.body"]
            assert len(bodies) == 1 and bodies[0]["seq"] == 2 and bodies[0]["last"] is True
            h.wait_done(sid1)

            # 416 Range Not Satisfiable
            sid2 = "2222222222222222"
            h.req(sid2, str(path), headers={"range": "bytes=99999-"})
            head2 = h.wait_for(lambda f: f.get("sid") == sid2 and f.get("type") == "relay.http.res")
            assert head2["status"] == 416, head2
            assert head2["headers"]["content-range"] == "bytes */4096", head2["headers"]
            assert head2["headers"]["content-length"] == "0", head2["headers"]
            last2 = h.wait_for(lambda f: f.get("sid") == sid2 and f.get("type") == "relay.http.res.body")
            assert last2["seq"] == 2 and last2["bytes"] == 0 and last2["last"] is True, last2
            h.wait_done(sid2)

            # 后缀区间
            sid3 = "3333333333333333"
            h.req(sid3, str(path), headers={"Range": "bytes=-100"})
            head3, body3 = _collect_body(h, sid3)
            assert head3["status"] == 206
            assert head3["headers"]["content-range"] == "bytes 3996-4095/4096"
            assert body3 == data[3996:] and len(body3) == 100
            h.wait_done(sid3)

            # HEAD：200 + 完整 content-length，立刻空 body last:true
            sid4 = "4444444444444444"
            h.req(sid4, str(path), method="HEAD")
            head4 = h.wait_for(lambda f: f.get("sid") == sid4 and f.get("type") == "relay.http.res")
            assert head4["status"] == 200 and head4["headers"]["content-length"] == "4096"
            last4 = h.wait_for(lambda f: f.get("sid") == sid4 and f.get("type") == "relay.http.res.body")
            assert last4["seq"] == 2 and last4["bytes"] == 0 and last4["last"] is True, last4
            h.assert_no_new_frames(len(h.frames), 0.2)
            h.wait_done(sid4)


def test_tunnel_empty_file_sends_last_true_zero_bytes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "empty.txt"
        path.write_bytes(b"")
        with Capture():
            h = TunnelHarness([str(root)])
            sid = "5555555555555555"
            h.req(sid, str(path))
            head = h.wait_for(lambda f: f.get("sid") == sid and f.get("type") == "relay.http.res")
            assert head["status"] == 200, head
            assert head["headers"]["content-length"] == "0", head["headers"]
            last = h.wait_for(lambda f: f.get("sid") == sid and f.get("type") == "relay.http.res.body")
            assert last["seq"] == 2 and last["bytes"] == 0 and last["last"] is True, last
            assert last["data"] == ""
            h.assert_no_new_frames(len(h.frames), 0.2)
            h.wait_done(sid)

            # 空文件 + 任何 Range → 416（bytes */0）
            sid2 = "5555555555555556"
            h.req(sid2, str(path), headers={"Range": "bytes=0-0"})
            head2 = h.wait_for(lambda f: f.get("sid") == sid2 and f.get("type") == "relay.http.res")
            assert head2["status"] == 416, head2
            assert head2["headers"]["content-range"] == "bytes */0", head2["headers"]
            last2 = h.wait_for(lambda f: f.get("sid") == sid2 and f.get("type") == "relay.http.res.body")
            assert last2["bytes"] == 0 and last2["last"] is True, last2
            h.wait_done(sid2)


def test_tunnel_listing_protocol() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "b.txt").write_bytes(b"abc")
        (root / "A.txt").write_bytes(b"12345")
        (root / "zdir").mkdir()
        (root / "adir").mkdir()
        (root / ".hidden").write_bytes(b"x")
        (root / ".hdir").mkdir()

        with Capture():
            h = TunnelHarness([str(root)])

            def listing(path_param: str, sid: str) -> dict:
                h.req(sid, path_param)
                head, body = _collect_body(h, sid)
                assert head["status"] == 200, head
                assert (
                    head["headers"]["content-type"] == LIST_CONTENT_TYPE
                ), head["headers"]
                assert head["headers"]["content-length"] == str(len(body))
                assert set(head["headers"]) <= set(RESPONSE_HEADER_WHITELIST), head["headers"]
                h.wait_done(sid)
                return json.loads(body.decode("utf-8"))

            payload = listing(str(root) + "?__tb_list=1", "6666666666666661")
            assert set(payload) == {"path", "truncated", "entries"}, payload
            assert os.path.normcase(payload["path"]) == os.path.normcase(os.path.realpath(root))
            assert payload["truncated"] is False
            assert [e["name"] for e in payload["entries"]] == ["adir", "zdir", "A.txt", "b.txt"]

            payload_h = listing(
                str(root) + "?__tb_list=1&__tb_hidden=1", "6666666666666662"
            )
            assert [e["name"] for e in payload_h["entries"]] == [
                ".hdir", "adir", "zdir", ".hidden", "A.txt", "b.txt",
            ]

            # 列目录授权规则同样适用：白名单外目录 → path_not_allowed
            sid3 = "6666666666666663"
            h.req(sid3, str(Path(tmp).parent) + "?__tb_list=1")
            err3 = h.wait_for(lambda f: f.get("sid") == sid3 and f.get("type") == "relay.http.err")
            assert err3["code"] == "path_not_allowed", err3
            h.wait_done(sid3)

            # 列目录错误码
            sid4 = "6666666666666664"
            h.req(sid4, str(root / "b.txt") + "?__tb_list=1")
            err4 = h.wait_for(lambda f: f.get("sid") == sid4 and f.get("type") == "relay.http.err")
            assert err4["code"] == "path_not_a_directory", err4
            h.wait_done(sid4)

            sid5 = "6666666666666665"
            h.req(sid5, str(root / "nope") + "?__tb_list=1")
            err5 = h.wait_for(lambda f: f.get("sid") == sid5 and f.get("type") == "relay.http.err")
            assert err5["code"] == "path_not_found", err5
            h.wait_done(sid5)


def test_tunnel_errors_scope_and_no_leak() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        allowed = base / "allowed"
        outside_dir = base / "outside"
        allowed.mkdir()
        outside_dir.mkdir()
        allowed_file = allowed / "ok.txt"
        allowed_file.write_text("hello-from-allowed", encoding="utf-8")
        outside_file = outside_dir / "passwd"
        secret_text = "TOP_SECRET_FILE_CONTENT_DO_NOT_LOG"
        outside_file.write_text(secret_text, encoding="utf-8")

        with Capture() as cap:
            # 1) 白名单外文件 → path_not_allowed；message / 日志都不能泄露路径与内容
            h = TunnelHarness([str(allowed)])
            sid = "7777777777777771"
            h.req(sid, str(outside_file))
            err = h.wait_for(lambda f: f.get("sid") == sid and f.get("type") == "relay.http.err")
            assert err["code"] == "path_not_allowed", err
            assert "不在可访问目录内" in err["message"], err["message"]
            assert secret_text not in err["message"]
            assert str(outside_file) not in err["message"] and str(base) not in err["message"]
            assert not any(f.get("type") == "relay.http.res" for f in h.frames)
            h.wait_done(sid)

            # 2) 不存在 / 目录被当文件读
            sid2 = "7777777777777772"
            h.req(sid2, str(allowed / "missing.txt"))
            err2 = h.wait_for(lambda f: f.get("sid") == sid2 and f.get("type") == "relay.http.err")
            assert err2["code"] == "path_not_found", err2
            h.wait_done(sid2)

            sid3 = "7777777777777773"
            h.req(sid3, str(allowed))
            err3 = h.wait_for(lambda f: f.get("sid") == sid3 and f.get("type") == "relay.http.err")
            assert err3["code"] == "not_a_file", err3
            h.wait_done(sid3)

            # 3) 方法不在 GET/HEAD
            sid4 = "7777777777777774"
            h.req(sid4, str(allowed_file), method="POST")
            err4 = h.wait_for(lambda f: f.get("sid") == sid4 and f.get("type") == "relay.http.err")
            assert err4["code"] == "internal_error" and err4["message"] == "method_not_allowed", err4
            h.wait_done(sid4)

            logs = cap.text()
            assert secret_text not in logs, "文件内容绝不能进日志"
            assert str(outside_file) not in logs, "被拒路径的绝对路径不应进日志"

            # 4) 无 remote.file 授权：actor.scopes 明确没有 / 回落配对列表没有
            fetched = {"n": 0}

            def fetch_denied(base_url, token, timeout):
                fetched["n"] += 1
                return {"p9": frozenset({"chat"})}

            tickets = StubTickets()
            denied_auth = ScopeAuthorizer(
                tickets, http_base_provider=lambda: "https://relay.test", fetch=fetch_denied
            )
            h2 = TunnelHarness([str(allowed)], tickets=tickets, authorizer=denied_auth)
            sid5 = "7777777777777775"
            h2.req(sid5, str(allowed_file), actor={"account": "a", "role": "phone", "phoneId": "p9"})
            err5 = h2.wait_for(lambda f: f.get("sid") == sid5 and f.get("type") == "relay.http.err")
            assert err5["code"] == "path_not_allowed", err5
            assert "remote.file" in err5["message"]
            assert h2.frames and fetched["n"] >= 1
            h2.wait_done(sid5)

            # 无 scopes 且 phoneId 命中 → 正常放行
            def fetch_allowed(base_url, token, timeout):
                return {"p1": frozenset({"remote.file"})}

            auth_ok = ScopeAuthorizer(
                StubTickets(), http_base_provider=lambda: "https://relay.test", fetch=fetch_allowed
            )
            h3 = TunnelHarness([str(allowed)], authorizer=auth_ok)
            sid6 = "7777777777777776"
            h3.req(sid6, str(allowed_file), actor={"account": "a", "role": "phone", "phoneId": "p1"})
            head6, body6 = _collect_body(h3, sid6)
            assert head6["status"] == 200 and body6 == b"hello-from-allowed"
            h3.wait_done(sid6)

            # 5) 空白名单 → 一律 path_not_allowed（即使是用户自己的文件）
            h4 = TunnelHarness([])
            sid7 = "7777777777777777"
            h4.req(sid7, str(allowed_file))
            err7 = h4.wait_for(lambda f: f.get("sid") == sid7 and f.get("type") == "relay.http.err")
            assert err7["code"] == "path_not_allowed", err7
            h4.wait_done(sid7)


def test_tunnel_request_body_validation() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with Capture():
            h = TunnelHarness([str(root)])
            # bytes 声明与 base64 解码长度不一致 → body_length_mismatch
            sid = "8888888888888881"
            h.send(
                {
                    "type": "relay.http.req.body",
                    "sid": sid,
                    "seq": 2,
                    "bytes": 5,
                    "data": base64.b64encode(b"abc").decode("ascii"),
                    "last": True,
                }
            )
            err = h.wait_for(lambda f: f.get("sid") == sid and f.get("type") == "relay.http.err")
            assert err["code"] == "body_length_mismatch", err
            assert str(root) not in err["message"]

            # 非法 base64
            sid2 = "8888888888888882"
            h.send(
                {
                    "type": "relay.http.req.body",
                    "sid": sid2,
                    "seq": 2,
                    "bytes": 3,
                    "data": "!!!not-base64!!!",
                }
            )
            err2 = h.wait_for(lambda f: f.get("sid") == sid2 and f.get("type") == "relay.http.err")
            assert err2["code"] == "body_length_mismatch", err2

            # 自洽但 v1 不做上行 → internal_error（明确拒绝，不假装收下）
            sid3 = "8888888888888883"
            h.send(
                {
                    "type": "relay.http.req.body",
                    "sid": sid3,
                    "seq": 2,
                    "bytes": 3,
                    "data": base64.b64encode(b"abc").decode("ascii"),
                    "last": True,
                }
            )
            err3 = h.wait_for(lambda f: f.get("sid") == sid3 and f.get("type") == "relay.http.err")
            assert err3["code"] == "internal_error" and "uploads_not_supported" in err3["message"]
            assert str(root) not in err3["message"]

            # 非 relay.http 帧不认领；未知 relay.http 帧认领但忽略
            assert h.send({"type": "content", "seq": 1}) is False
            assert h.send({"type": "relay.http.unknown", "sid": "x"}) is True
            assert h.send({"type": "relay.http.ack", "sid": "nonexistent", "bytes": 10}) is True


def test_tunnel_internal_error_message_is_type_name_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        secret_path = str(Path(tmp) / "very-secret-dir")
        original = tunnel_mod.build_directory_listing

        def explode(_path, **_kwargs):
            raise RuntimeError(f"boom at {secret_path}")

        with Capture() as cap:
            h = TunnelHarness([str(root)])
            tunnel_mod.build_directory_listing = explode
            try:
                sid = "9999999999999991"
                h.req(sid, str(root) + "?__tb_list=1")
                err = h.wait_for(lambda f: f.get("sid") == sid and f.get("type") == "relay.http.err")
            finally:
                tunnel_mod.build_directory_listing = original
            h.wait_done(sid)
        assert err["code"] == "internal_error", err
        assert err["message"] == "RuntimeError", f"message 只能是异常类型名：{err['message']!r}"
        assert "very-secret-dir" not in err["message"]
        # 日志里也不应出现异常消息里的绝对路径（log.exception 的堆栈属本地调试日志，但 message 不泄露）
        assert "very-secret-dir" not in json.dumps(err, ensure_ascii=False)


def test_tunnel_cancel_stops_reading_and_releases_handles() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data = os.urandom(4 * 1024 * 1024)
        path = root / "cancel.bin"
        path.write_bytes(data)
        sid = "aaaaaaaaaaaaaaaa"

        with Capture() as cap:
            h = TunnelHarness([str(root)])
            h.req(sid, str(path))
            h.wait_count(1)  # res 头
            h.ack(sid, MAX_CHUNK_BYTES)
            h.wait_count(2)  # 第一块 body
            assert h.frames[1]["last"] is False

            h.cancel(sid, "user_cancel")
            h.wait_done(sid)

            count_after_cancel = len(h.frames)
            # 流已结束：后续 ack 忽略、不再有 body 帧
            h.ack(sid, MAX_CHUNK_BYTES)
            h.assert_no_new_frames(count_after_cancel, 0.3)
            assert all(
                f.get("type") == "relay.http.res" and f["seq"] == 1
                or f.get("type") == "relay.http.res.body" and f["seq"] <= 2
                for f in h.frames
            ), "取消后不应再有 body 帧发出"
            logs = cap.text()
            assert "立即停止读文件" in logs, logs
            assert "已取消，停止读取" in logs, logs

            # 没有残留线程
            alive = [t.name for t in threading.enumerate() if t.name == "dt-tunnel-" + sid[:8]]
            assert not alive, alive
            # 文件句柄已释放（Windows 下句柄未关会删不掉）
            try:
                os.remove(path)
            except OSError as exc:
                raise AssertionError(f"取消后文件句柄未释放：{exc}") from exc

            # 流还没开始就收到 cancel：记下 sid，req 到达时直接放弃，不发任何帧
            sid2 = "bbbbbbbbbbbbbbbb"
            before = len(h.frames)
            h.cancel(sid2, "too_early")
            h.req(sid2, str(root / "whatever.bin"))
            h.assert_no_new_frames(before, 0.3)
            with h.tunnel._lock:
                assert sid2 not in h.tunnel._streams
            assert "开始前已被取消" in cap.text()


def test_tunnel_concurrent_streams_and_stream_limit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        p1 = root / "one.txt"
        p2 = root / "two.txt"
        p1.write_bytes(b"1" * 1000)
        p2.write_bytes(b"2" * 2000)
        with Capture():
            h = TunnelHarness([str(root)])
            sid1, sid2 = "ccccccccccccccc1", "ccccccccccccccc2"
            h.req(sid1, str(p1))
            h.req(sid2, str(p2))
            h.ack(sid1, MAX_CHUNK_BYTES)
            h.ack(sid2, MAX_CHUNK_BYTES)
            h.wait_done(sid1)
            h.wait_done(sid2)
            bodies = {
                sid: b"".join(
                    _decode(f)
                    for f in h.frames
                    if f.get("sid") == sid and f.get("type") == "relay.http.res.body"
                )
                for sid in (sid1, sid2)
            }
            assert bodies[sid1] == b"1" * 1000
            assert bodies[sid2] == b"2" * 2000

        # 响应头白名单清洗：x- 头与 Authorization 必须被剥掉
        cleaned = tunnel_mod._clean_headers(
            {
                "Authorization": "Bearer secret",
                "X-Secret": "1",
                "Content-Type": "text/plain",
                "Content-Length": "5",
            }
        )
        assert cleaned == {"content-type": "text/plain", "content-length": "5"}, cleaned


# --------------------------------------------------------------------------- #
# 托盘接线（可访问目录勾选持久化；配对码/已配对手机已迁至 设置 → 个人 → 手机遥控）
# --------------------------------------------------------------------------- #
def test_tray_roots_toggle() -> None:
    from desktop import tray as tray_mod

    # 可访问目录：勾选写回配置（注入临时 ROOT，不碰真实用户配置）
    saved_env = os.environ.pop(relay_config.ROOTS_ENV, None)
    orig_store = relay_agent.root_store
    with tempfile.TemporaryDirectory() as tmp:
        shared = str(Path(tmp) / "shared")
        os.makedirs(shared)
        relay_agent.root_store = lambda root=None: relay_config.RelayRootStore(tmp)  # type: ignore[assignment]
        try:
            tray = tray_mod.SystemTray(None, lambda: None)
            tray._toggle_root(shared)  # 新路径 → 以启用态写入
            store = relay_config.RelayRootStore(tmp)
            assert store.known() == [(shared, True)], store.known()
            assert relay_agent.root_store().is_enabled(shared) is True
            assert tray._make_root_checked(shared)(None) is True

            tray._toggle_root(shared)  # 取消勾选：条目保留、enabled=False
            assert store.known() == [(shared, False)], store.known()
            assert relay_config.resolve_allowed_roots(tmp) == []
            assert tray._make_root_checked(shared)(None) is False

            # 子菜单能生成（含已有条目的勾选项 + 添加目录…）
            items = list(tray._roots_menu())
            assert len(items) >= 2, items
        finally:
            relay_agent.root_store = orig_store  # type: ignore[assignment]
            if saved_env is None:
                os.environ.pop(relay_config.ROOTS_ENV, None)
            else:
                os.environ[relay_config.ROOTS_ENV] = saved_env


def test_tray_roots_change_refreshes_menu() -> None:
    """添加/勾选目录后必须立刻重建托盘菜单。

    回归：pystray win32 后端把菜单（含 ``_roots_menu`` 展开后的条目与 checked 态）
    缓存在 HMENU 里，只有 ``icon.update_menu()`` 才会重建；此前写入配置后没有调用
    它，表现为「添加目录后子菜单不刷新，再次操作才看到上次的目录」。
    """
    from unittest.mock import Mock, patch
    from desktop import tray as tray_mod

    saved_env = os.environ.pop(relay_config.ROOTS_ENV, None)
    orig_store = relay_agent.root_store
    with tempfile.TemporaryDirectory() as tmp:
        first = str(Path(tmp) / "first")
        second = str(Path(tmp) / "second")
        os.makedirs(first)
        os.makedirs(second)
        relay_agent.root_store = lambda root=None: relay_config.RelayRootStore(tmp)  # type: ignore[assignment]
        try:
            tray = tray_mod.SystemTray(None, lambda: None)
            tray._icon = Mock()

            # 勾选/取消勾选：写盘后立刻重建（已在菜单内回调，加固钩子延迟到关闭后执行）
            tray._toggle_root(first)
            assert tray._icon.update_menu.call_count == 1
            assert relay_config.RelayRootStore(tmp).known() == [(first, True)]

            # 添加目录（后台线程路径）：写盘后立刻重建
            with patch("desktop.dialogs.choose_folder", return_value=second):
                tray._add_root_worker()
            assert tray._icon.update_menu.call_count == 2
            assert relay_config.RelayRootStore(tmp).known() == [
                (first, True),
                (second, True),
            ]

            # 菜单已销毁/刷新抛异常：不得影响保存结果，也不能把异常抛给托盘线程
            tray._icon.update_menu.side_effect = RuntimeError("menu gone")
            with patch("desktop.dialogs.choose_folder", return_value=second):
                tray._add_root_worker()
            assert tray._icon.update_menu.call_count == 3
            assert relay_config.RelayRootStore(tmp).known() == [
                (first, True),
                (second, True),
            ]
        finally:
            relay_agent.root_store = orig_store  # type: ignore[assignment]
            if saved_env is None:
                os.environ.pop(relay_config.ROOTS_ENV, None)
            else:
                os.environ[relay_config.ROOTS_ENV] = saved_env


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
