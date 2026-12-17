# -*- coding: utf-8 -*-
"""手机遥控 M4/M5 · 桌面侧单元/契约测试。

运行：
    desktop-shell/.venv/Scripts/python.exe tools/test_relay_m4m5.py

脚本式测试（与 test_relay_m1.py / test_relay_m2m3.py / test_relay_p1fix.py 同款，不用 pytest）。
覆盖 prompt-pc-m4m5.md：

* §2 M4-b：``GET /relay/pairing`` 列表（顺序/归空/逐行容错/鉴权头/401 换票只重试一次/
  500 与网络错映射/token 不进日志）；``DELETE /relay/pairing/{phone_id}``（无 body、
  幂等、``revoked:false`` ⇒ malformed_response、非法 id 零请求、percent-encoding）；
  托盘「已配对手机…」子菜单四种状态 + 解除配对确认/成功/失败三条路径。
* §3 M5-1：桥接命令帧保底队列（未连缓存、连上先发、幂等键去重、64 上限丢最旧、
  ``ws.send`` 异常放回队首重试、普通帧在断开时仍丢弃/已连照常转发）。
* §4 M5-2：换票退避（429/5xx 最多重试 3 次 + Retry-After ≤ 10s + 网络异常退避；
  400 立即失败不重试；日志不含票）。
* §5 M5-3：posix 票据权限（创建即 0600 + save/clear 后 chmod 0600/目录 0700；
  chmod 失败只警告不拦保存/读取；非 posix 跳过 chmod 且真机 save/load 往返正常）。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))  # _fake_ws.py（测试辅助，不是产品代码）

from desktop import relay as relay_agent  # noqa: E402
from desktop import tray as tray_mod  # noqa: E402
from desktop.relay import credentials as credentials_mod  # noqa: E402
from desktop.relay.bridge import TurnBridge, _command_identity  # noqa: E402
from desktop.relay.credentials import RelayCredentialStore, RelayTicket  # noqa: E402
from desktop.relay.pairing import (  # noqa: E402
    PairedPhone,
    PairingAuthError,
    PairingError,
    PairingService,
)
from desktop.relay.tickets import (  # noqa: E402
    RETRY_AFTER_MAX,
    RETRY_DELAYS,
    RETRY_STATUS,
    RelayTicketError,
    RelayTicketManager,
)
from _fake_ws import FakeWSServer  # noqa: E402


# --------------------------------------------------------------------------- #
# 测试辅助
# --------------------------------------------------------------------------- #
class Capture(logging.Handler):
    """挂到指定 logger 上收日志（DEBUG 级）。"""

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
    """最小票管理器替身：只实现 PairingService 用到的面。"""

    def __init__(self, tokens=("t0",), device_id: str = "m_0123456789ab") -> None:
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


class PairingHTTP:
    """本地临时 HTTP 服务：支持 GET/POST/DELETE，记录 method/path/headers/body。

    ``responder(method, path, headers_lower, body) -> (status, extra_headers|None, payload)``
    """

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
                status, extra, payload = owner.responder(
                    self.command, self.path, headers, raw
                )
                if isinstance(payload, (dict, list)):
                    data = json.dumps(payload).encode("utf-8")
                elif isinstance(payload, str):
                    data = payload.encode("utf-8")
                elif isinstance(payload, (bytes, bytearray)):
                    data = bytes(payload)
                else:
                    data = b""
                self.send_response(int(status))
                out = {"Content-Type": "application/json", "Content-Length": str(len(data))}
                out.update(extra or {})
                for k, v in out.items():
                    self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD" and data:
                    self.wfile.write(data)

            do_GET = _handle
            do_POST = _handle
            do_DELETE = _handle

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

    def __enter__(self) -> "PairingHTTP":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


class _FakeOS:
    """代理真 ``os``，可覆盖 ``name`` / ``chmod`` / 记录 ``open`` 的 mode。

    不直接改全局 ``os.name``：pathlib/tempfile 等会跟着变，测试进程里副作用太大。
    """

    def __init__(self, real, *, name: str, chmod=None) -> None:
        self._real = real
        self.name = name
        self.chmod_calls: list[tuple[Path, int]] = []
        self.open_calls: list[tuple[Path, int, int]] = []
        self._chmod_impl = chmod

    def __getattr__(self, item):
        return getattr(self._real, item)

    def chmod(self, path, mode) -> None:
        self.chmod_calls.append((Path(path), mode))
        if self._chmod_impl is not None:
            return self._chmod_impl(path, mode)
        return None

    def open(self, path, flags, mode=0o777):
        self.open_calls.append((Path(path), flags, mode))
        return self._real.open(path, flags, mode)


def _wait_until(pred, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if pred():
                return True
        except Exception:  # noqa: BLE001
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


class Rec:
    """假后端的收帧记录（on_text 在服务端线程里跑，加锁）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frames: list[str] = []

    def on_text(self, conn, raw: str) -> None:
        with self._lock:
            self._frames.append(raw)

    def frames(self) -> list[str]:
        with self._lock:
            return list(self._frames)


def _ok_payload() -> dict:
    return {
        "access_token": "at-1",
        "refresh_token": "rt-1",
        "expires_in": 3600,
        "refresh_expires_in": 86400,
        "role": "desktop",
        "account_id": "acct-1",
    }


# --------------------------------------------------------------------------- #
# §2 M4-b：已配对手机列表 / 解绑
# --------------------------------------------------------------------------- #
def test_m4_01_list_phones_http_contract() -> None:
    """GET /relay/pairing：200 两台（顺序/归空/滤掉脏行）+ Bearer 头 + 无 body。"""
    good_payload = {
        "pairs": [
            {
                "phone_id": " ph-1 ",
                "phone_label": "Alice 的 iPhone",
                "scopes": ["remote.file", 7, "remote.turn", None],
                "created_at": "2026-12-10T08:00:00Z",
            },
            {
                "phone_id": "ph-2",
                "scopes": ["remote.turn", 3],
            },
            "junk",
            {"phone_id": ""},
            {"phone_id": "   "},
            {"phone_label": "no-id"},
            {"phone_id": 12345},
        ]
    }

    def responder(method, path, headers, raw):
        return 200, None, good_payload

    with PairingHTTP(responder) as http:
        tickets = StubTickets(tokens=("t0-secret",))
        svc = PairingService(tickets=tickets, http_base_provider=lambda: http.base)
        with Capture("dt.relay.pairing") as cap:
            phones = svc.list_phones()

        assert [p.phone_id for p in phones] == ["ph-1", "ph-2"], phones
        assert phones[0] == PairedPhone(
            phone_id="ph-1",
            phone_label="Alice 的 iPhone",
            scopes=("remote.file", "remote.turn"),
            created_at="2026-12-10T08:00:00Z",
        ), phones[0]
        assert phones[1] == PairedPhone(
            phone_id="ph-2", phone_label="", scopes=("remote.turn",), created_at=""
        ), phones[1]

        assert len(http.requests) == 1, http.requests
        req = http.requests[0]
        assert req["method"] == "GET", req
        assert req["path"] == "/relay/pairing", req["path"]
        assert req["headers"].get("authorization") == "Bearer t0-secret", req["headers"]
        assert req["body"] == b"", req["body"]
        assert tickets.ensure_calls == 1 and tickets.invalidations == 0
        assert "t0-secret" not in cap.text(), "access token 不得进日志"
        assert "已配对手机 2 台" in cap.text(), cap.text()

    # pairs 非 list / 缺失 ⇒ 归空，不报错
    svc_empty = PairingService(
        tickets=StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        get=lambda url, token, timeout: (200, {"pairs": None}),
    )
    assert svc_empty.list_phones() == []
    svc_empty2 = PairingService(
        tickets=StubTickets(),
        http_base_provider=lambda: "https://relay.test",
        get=lambda url, token, timeout: (200, {}),
    )
    assert svc_empty2.list_phones() == []


def test_m4_02_list_phones_error_mapping() -> None:
    """401→200 换票重试一次；连续 401 ⇒ PairingAuthError；500 / 网络错 ⇒ PairingError 映射。"""
    base = "https://relay.test"
    # 1) 401 → 换票重试一次 → 200
    tickets = StubTickets(tokens=("t0", "t1"))
    calls: list[tuple[str, str]] = []

    def get_401_then_200(url, token, timeout):
        calls.append((url, token))
        if len(calls) == 1:
            return 401, {"code": "invalid_token"}
        return 200, {"pairs": [{"phone_id": "ph-1", "phone_label": "A"}]}

    svc = PairingService(tickets=tickets, http_base_provider=lambda: base, get=get_401_then_200)
    phones = svc.list_phones()
    assert [p.phone_id for p in phones] == ["ph-1"]
    assert len(calls) == 2, calls
    assert calls[0] == (f"{base}/relay/pairing", "t0"), calls
    assert calls[1] == (f"{base}/relay/pairing", "t1"), calls
    assert tickets.ensure_calls == 2 and tickets.invalidations == 1

    # 2) 连续 401 ⇒ 只重试一次后 PairingAuthError(status=401)
    tickets2 = StubTickets(tokens=("a1", "a2", "a3"))
    calls2: list[str] = []

    def get_401(url, token, timeout):
        calls2.append(token)
        return 401, {"code": "invalid_token"}

    svc2 = PairingService(tickets=tickets2, http_base_provider=lambda: base, get=get_401)
    caught2 = None
    try:
        svc2.list_phones()
    except PairingError as exc:
        caught2 = exc
    assert isinstance(caught2, PairingAuthError), caught2
    assert caught2.status == 401 and caught2.code == "invalid_token", caught2
    assert calls2 == ["a1", "a2"], calls2
    assert tickets2.ensure_calls == 2 and tickets2.invalidations == 1

    # 3) 500 ⇒ 不换票重试，PairingError(status=500, retryable=True)，只 1 次请求
    tickets3 = StubTickets(tokens=("b1", "b2"))
    calls3: list[str] = []

    def get_500(url, token, timeout):
        calls3.append(token)
        return 500, {"code": "internal_error"}

    svc3 = PairingService(tickets=tickets3, http_base_provider=lambda: base, get=get_500)
    caught3 = None
    try:
        svc3.list_phones()
    except PairingError as exc:
        caught3 = exc
    assert caught3 is not None and not isinstance(caught3, PairingAuthError), caught3
    assert caught3.status == 500 and caught3.code == "internal_error", caught3
    assert caught3.retryable is True, caught3.retryable
    assert calls3 == ["b1"], calls3
    assert tickets3.ensure_calls == 1 and tickets3.invalidations == 0

    # 4) 网络异常 ⇒ PairingError(retryable=True, code=network_error)，只 1 次请求
    tickets4 = StubTickets(tokens=("c1", "c2"))
    calls4: list[str] = []

    def get_url_error(url, token, timeout):
        calls4.append(token)
        raise urllib.error.URLError("connection refused")

    svc4 = PairingService(
        tickets=tickets4, http_base_provider=lambda: base, get=get_url_error
    )
    caught4 = None
    try:
        svc4.list_phones()
    except PairingError as exc:
        caught4 = exc
    assert caught4 is not None and not isinstance(caught4, PairingAuthError), caught4
    assert caught4.retryable is True and caught4.code == "network_error", caught4
    assert caught4.status == 0, caught4.status
    assert calls4 == ["c1"], calls4
    assert tickets4.invalidations == 0

    # 5) 403（票角色不符/配对已吊销）⇒ 换票重试一次后 PairingAuthError(status=403)
    tickets5 = StubTickets(tokens=("d1", "d2", "d3"))
    calls5: list[str] = []

    def delete_403(url, token, timeout):
        calls5.append(token)
        return 403, {"code": "pairing_revoked"}

    svc5 = PairingService(
        tickets=tickets5, http_base_provider=lambda: base, delete=delete_403
    )
    caught5 = None
    try:
        svc5.unpair_phone("ph-1")
    except PairingError as exc:
        caught5 = exc
    assert isinstance(caught5, PairingAuthError), caught5
    assert caught5.status == 403 and caught5.code == "pairing_revoked", caught5
    assert calls5 == ["d1", "d2"], calls5
    assert tickets5.ensure_calls == 2 and tickets5.invalidations == 1


def test_m4_03_unpair_phone_http_contract() -> None:
    """DELETE /relay/pairing/{phone_id}：无 body、Bearer、幂等、畸形响应、percent-encoding。"""
    script: list[tuple[int, dict]] = [
        (200, {"revoked": True, "pairs_revoked": 1, "families_revoked": 2, "phones_closed": 3}),
        (200, {"revoked": True, "pairs_revoked": 0, "families_revoked": 0, "phones_closed": 0}),
        (200, {"revoked": True}),  # 计数缺失 ⇒ 归 0
        (200, {"revoked": False}),  # 畸形响应
        (200, {"revoked": True, "pairs_revoked": 1, "families_revoked": 0, "phones_closed": 1}),
    ]

    def responder(method, path, headers, raw):
        status, payload = script.pop(0)
        return status, None, payload

    with PairingHTTP(responder) as http, Capture("dt.relay.pairing") as cap:
        svc = PairingService(
            tickets=StubTickets(tokens=("t0-secret",)), http_base_provider=lambda: http.base
        )
        res = svc.unpair_phone("ph-1")
        assert res == {
            "revoked": True,
            "pairs_revoked": 1,
            "families_revoked": 2,
            "phones_closed": 3,
        }, res
        req = http.requests[-1]
        assert req["method"] == "DELETE", req
        assert req["path"] == "/relay/pairing/ph-1", req["path"]
        assert req["headers"].get("authorization") == "Bearer t0-secret", req["headers"]
        assert req["body"] == b"", f"DELETE 不应带 body：{req['body']!r}"

        # pairs_revoked: 0 同样成功（幂等：本来就没配对/已解绑）
        res0 = svc.unpair_phone("ph-1")
        assert res0 == {
            "revoked": True,
            "pairs_revoked": 0,
            "families_revoked": 0,
            "phones_closed": 0,
        }, res0
        req0 = http.requests[-1]
        assert req0["method"] == "DELETE" and req0["path"] == "/relay/pairing/ph-1"
        assert req0["body"] == b""

        # 字段缺失/非数字 ⇒ int 归 0
        res_missing = svc.unpair_phone("ph-2")
        assert res_missing == {
            "revoked": True,
            "pairs_revoked": 0,
            "families_revoked": 0,
            "phones_closed": 0,
        }, res_missing

        # revoked 不是 true ⇒ malformed_response，且不重试
        caught = None
        try:
            svc.unpair_phone("ph-2")
        except PairingError as exc:
            caught = exc
        assert caught is not None and not isinstance(caught, PairingAuthError), caught
        assert caught.code == "malformed_response" and caught.status == 200, caught
        assert len(http.requests) == 4, len(http.requests)

        # 特殊字符 percent-encoding
        res_special = svc.unpair_phone("a b%")
        assert res_special["revoked"] is True
        req_special = http.requests[-1]
        assert req_special["method"] == "DELETE"
        assert req_special["path"] == "/relay/pairing/a%20b%25", req_special["path"]
        assert req_special["body"] == b""

        assert "t0-secret" not in cap.text(), "access token 不得进日志"
        assert "解除配对 phone=ph-1" in cap.text(), cap.text()


def test_m4_04_unpair_phone_validation() -> None:
    """非法 phone_id 零请求；128 边界放行；保留字符全部转义。"""
    requests: list[dict] = []

    def responder(method, path, headers, raw):
        requests.append({"method": method, "path": path})
        return 200, None, {
            "revoked": True,
            "pairs_revoked": 1,
            "families_revoked": 0,
            "phones_closed": 1,
        }

    with PairingHTTP(responder) as http:
        svc = PairingService(
            tickets=StubTickets(tokens=("t0",)), http_base_provider=lambda: http.base
        )
        for bad in ("", "   ", None, "a/b", "dir/../x", "x" * 129):
            caught = None
            try:
                svc.unpair_phone(bad)
            except PairingError as exc:
                caught = exc
            assert caught is not None, f"非法 phone_id {bad!r} 必须被拒"
            assert not isinstance(caught, PairingAuthError), (bad, caught)
            assert caught.code == "invalid_phone_id", (bad, caught.code, caught)
        assert requests == [], f"非法 phone_id 不应发出任何请求：{requests!r}"

        # 128 字符边界：放行
        ok = svc.unpair_phone("y" * 128)
        assert ok["revoked"] is True
        assert requests[-1]["path"] == "/relay/pairing/" + "y" * 128, requests[-1]

        # 保留字符 + 非 ASCII 全部转义（quote safe=""）
        ok2 = svc.unpair_phone("ph+1?a=b&c#d")
        assert ok2["revoked"] is True
        assert requests[-1]["path"] == "/relay/pairing/ph%2B1%3Fa%3Db%26c%23d", requests[-1]


def test_m4_05_tray_phones_menu() -> None:
    """托盘「已配对手机…」子菜单：2 缓存 / 未加载空 / 已加载空 / 失败占位 + 旧缓存保留。"""
    import pystray

    tray = tray_mod.SystemTray(None, lambda: None)
    sep = pystray.Menu.SEPARATOR
    p1 = PairedPhone(phone_id="ph-11111111-aaaa", phone_label="Alice 的 iPhone")
    p2 = PairedPhone(phone_id="ph-22222222-bbbb", phone_label="")

    def _split():
        items = list(tray._phones_menu())
        real = [it for it in items if it is not sep]
        seps = [it for it in items if it is sep]
        return real, seps

    # 1) 2 条缓存 ⇒ 2 个可点手机项 + 分隔线 + 「刷新列表」
    tray._phones_cache = [p1, p2]
    tray._phones_loaded = True
    tray._phones_error = ""
    real, seps = _split()
    assert len(seps) == 1, seps
    assert len(real) == 3, [it.text for it in real]
    phone_items = real[:2]
    refresh_item = real[2]
    assert refresh_item.text == "刷新列表" and refresh_item.enabled is True, refresh_item.text
    assert phone_items[0].text == "Alice 的 iPhone  ·  ph-11111…", phone_items[0].text
    assert phone_items[1].text == "未命名手机  ·  ph-22222…", phone_items[1].text
    for it in phone_items:
        assert it.enabled is True, it.text

    # 点击接线：文本 callable 以 item 自身调用；action 必须是 2 参可调用的真实回调
    # （pystray 对 co_argcount > 2 的 action 直接 ValueError）
    seen: list[tuple] = []
    orig_unpair = tray._unpair_phone
    orig_refresh = tray._refresh_phones_now
    tray._unpair_phone = lambda phone: seen.append(("unpair", phone.phone_id))  # type: ignore[assignment]
    tray._refresh_phones_now = lambda icon=None, item=None: seen.append(("refresh",))  # type: ignore[assignment]
    try:
        phone_items[0]._action(None, phone_items[0])
        phone_items[1]._action(None, phone_items[1])
        refresh_item._action(None, refresh_item)
    finally:
        tray._unpair_phone = orig_unpair  # type: ignore[assignment]
        tray._refresh_phones_now = orig_refresh  # type: ignore[assignment]
    assert seen == [
        ("unpair", "ph-11111111-aaaa"),
        ("unpair", "ph-22222222-bbbb"),
        ("refresh",),
    ], seen

    # 2) 空 + 未加载 ⇒ 1 个禁用占位
    tray._phones_cache = []
    tray._phones_loaded = False
    tray._phones_error = ""
    real, seps = _split()
    assert len(seps) == 1
    disabled = [it for it in real if it.enabled is False]
    assert len(disabled) == 1, [it.text for it in real]
    assert disabled[0].text == "（正在获取已配对手机…）", disabled[0].text
    assert real[-1].text == "刷新列表" and real[-1].enabled is True

    # 3) 已加载且为空 ⇒ 「还没有已配对的手机」占位
    tray._phones_cache = []
    tray._phones_loaded = True
    tray._phones_error = ""
    real, _ = _split()
    disabled = [it for it in real if it.enabled is False]
    assert len(disabled) == 1, [it.text for it in real]
    assert disabled[0].text == "（还没有已配对的手机）", disabled[0].text

    # 4) 拉取失败（error 非空）且旧缓存仍在 ⇒ 首条失败提示 + 旧 2 条仍可点
    tray._phones_cache = [p1, p2]
    tray._phones_loaded = True
    tray._phones_error = "PairingError"
    real, seps = _split()
    assert len(seps) == 1
    assert len(real) == 4, [it.text for it in real]
    assert real[0].enabled is False and real[0].text == "（获取失败，稍后自动重试）", real[0].text
    assert real[1].text == "Alice 的 iPhone  ·  ph-11111…" and real[1].enabled is True
    assert real[2].text == "未命名手机  ·  ph-22222…" and real[2].enabled is True
    assert real[3].text == "刷新列表"

    # 5) 拉取失败且从未加载过 ⇒ 只有失败提示 + 刷新（不显示「正在获取」）
    tray._phones_cache = []
    tray._phones_loaded = False
    tray._phones_error = "PairingError"
    real, _ = _split()
    assert len(real) == 2, [it.text for it in real]
    assert real[0].enabled is False and real[0].text == "（获取失败，稍后自动重试）"
    assert real[1].text == "刷新列表"


def test_m4_06_tray_unpair_flow() -> None:
    """解除配对：取消不发请求；确认后后台线程解绑并移出缓存；失败弹提示且缓存不变。"""
    from desktop import dialogs

    tray = tray_mod.SystemTray(None, lambda: None)
    p1 = PairedPhone(phone_id="ph-1", phone_label="Alice 的 iPhone")
    p2 = PairedPhone(phone_id="ph-2", phone_label="Bob 的手机")
    tray._phones_cache = [p1, p2]
    tray._phones_loaded = True

    boxes: list[tuple] = []
    choice = [2]
    orig_box = dialogs.message_box
    orig_unpair = relay_agent.unpair_phone
    unpair_calls: list[str] = []
    unpair_threads: list[str] = []
    unpair_error: list = [None]
    unpair_done = threading.Event()

    def fake_box(title, text, icon=0x40, **kwargs):
        boxes.append((title, text, icon, kwargs))
        return choice[0]

    def fake_unpair(phone_id):
        unpair_calls.append(phone_id)
        unpair_threads.append(threading.current_thread().name)
        try:
            if unpair_error[0] is not None:
                raise unpair_error[0]
            return {
                "revoked": True,
                "pairs_revoked": 1,
                "families_revoked": 2,
                "phones_closed": 1,
            }
        finally:
            unpair_done.set()

    dialogs.message_box = fake_box  # type: ignore[assignment]
    relay_agent.unpair_phone = fake_unpair  # type: ignore[assignment]
    try:
        # 1) 取消（返回 2）：只弹确认框，不发请求、缓存不变
        tray._unpair_phone(p1)
        assert len(boxes) == 1, boxes
        assert boxes[0][2] == 0x01, boxes[0]
        assert "Alice 的 iPhone" in boxes[0][1], boxes[0][1]
        assert unpair_calls == [], unpair_calls
        assert [p.phone_id for p in tray._phones_cache] == ["ph-1", "ph-2"]

        # 2) 确认（返回 1）：后台线程 dt-unpair-phone 调 unpair_phone，成功后缓存少一条
        choice[0] = 1
        boxes.clear()
        tray._unpair_phone(p1)
        assert unpair_done.wait(3.0), "dt-unpair-phone 线程未执行"
        assert _wait_until(
            lambda: [p.phone_id for p in tray._phones_cache] == ["ph-2"], timeout=3.0
        ), tray._phones_cache
        assert unpair_calls == ["ph-1"], unpair_calls
        assert unpair_threads == ["dt-unpair-phone"], unpair_threads
        assert len(boxes) == 1, boxes  # 只有确认框，没有失败提示

        # 3) 解绑失败：弹失败提示框，缓存不变
        unpair_done.clear()
        boxes.clear()
        unpair_error[0] = PairingError("网络错误：HTTP 500", status=500, retryable=True)
        tray._unpair_phone(p2)
        assert unpair_done.wait(3.0), "dt-unpair-phone 线程未执行"
        assert _wait_until(lambda: len(boxes) >= 2, timeout=3.0), boxes
        assert boxes[0][2] == 0x01, boxes[0]
        assert boxes[1][2] == 0x30, boxes[1]
        assert "解除配对失败" in boxes[1][1] and "HTTP 500" in boxes[1][1], boxes[1][1]
        assert unpair_calls == ["ph-1", "ph-2"], unpair_calls
        assert [p.phone_id for p in tray._phones_cache] == ["ph-2"], tray._phones_cache
    finally:
        dialogs.message_box = orig_box  # type: ignore[assignment]
        relay_agent.unpair_phone = orig_unpair  # type: ignore[assignment]


def test_m4_07_relay_exports_delegate() -> None:
    """relay.__init__ 导出 PairedPhone / list_paired_phones / unpair_phone 并委托给 PairingService。"""
    assert "PairedPhone" in relay_agent.__all__
    assert "list_paired_phones" in relay_agent.__all__
    assert "unpair_phone" in relay_agent.__all__
    assert relay_agent.PairedPhone is PairedPhone

    calls: list[tuple] = []

    class _Svc:
        def list_phones(self):
            calls.append(("list",))
            return [PairedPhone(phone_id="ph-1", phone_label="A")]

        def unpair_phone(self, phone_id):
            calls.append(("unpair", phone_id))
            return {
                "revoked": True,
                "pairs_revoked": 1,
                "families_revoked": 0,
                "phones_closed": 1,
            }

    orig = relay_agent.pairing_service
    relay_agent.pairing_service = lambda **_kw: _Svc()  # type: ignore[assignment]
    try:
        phones = relay_agent.list_paired_phones()
        res = relay_agent.unpair_phone("ph-1")
    finally:
        relay_agent.pairing_service = orig  # type: ignore[assignment]
    assert [p.phone_id for p in phones] == ["ph-1"]
    assert res["revoked"] is True
    assert calls == [("list",), ("unpair", "ph-1")], calls


# --------------------------------------------------------------------------- #
# §3 M5-1：桥接命令帧保底队列 / 幂等去重
# --------------------------------------------------------------------------- #
def test_m5_bridge_01_pending_before_backend_dedup() -> None:
    """后端未起：同 command_id 的 cancel_turn offer 两次 → 只缓存/只发 1 帧且原文一致；再 offer 被吞。"""
    assert _command_identity(
        json.dumps({"type": "cancel_turn", "command_id": "cmd-1"})
    ) == "cmd-1"
    assert _command_identity(json.dumps({"type": "start_turn"})) is None
    assert _command_identity("not json") is None
    assert _command_identity(json.dumps({"type": "content", "command_id": "x"})) is None

    port = _free_port()
    rec = Rec()
    cancel = json.dumps(
        {"type": "cancel_turn", "command_id": "cmd-1", "protocol_version": "2.0"},
        ensure_ascii=False,
    )
    bridge = TurnBridge(port_provider=lambda: port, send_to_relay=lambda _t: True)
    server = None
    bridge.start()
    try:
        assert bridge.offer(cancel) is True
        assert bridge.offer(cancel) is True
        assert not bridge.connected, "后端还没起，不应处于已连接态"
        assert len(bridge._pending_cmds) == 2, len(bridge._pending_cmds)

        server = FakeWSServer(rec.on_text, port=port).start()
        assert _wait_until(lambda: len(rec.frames()) >= 1, timeout=12.0), "bridge 未把欠账命令补发"
        time.sleep(0.4)
        got = rec.frames()
        assert got == [cancel], f"同 command_id 只能发 1 帧且原文一致，实际 {got!r}"

        # 已发过的同帧再 offer：返回 True（幂等吞掉），不再发给后端
        assert bridge.offer(cancel) is True
        time.sleep(0.4)
        assert rec.frames() == [cancel], rec.frames()
    finally:
        bridge.stop()
        if server is not None:
            server.stop()


def test_m5_bridge_02_connected_dedup_by_submission_id() -> None:
    """已连：start_turn 按 client_submission_id 去重，s1 两次只 1 帧，s2 为第 2 帧。"""
    rec = Rec()
    server = FakeWSServer(rec.on_text).start()
    port = server.port
    bridge = TurnBridge(port_provider=lambda: port, send_to_relay=lambda _t: True)
    bridge.start()
    try:
        assert _wait_until(lambda: bridge.connected, timeout=5.0), "bridge 没连上假后端"
        s1 = json.dumps(
            {
                "type": "start_turn",
                "client_submission_id": "s1",
                "turn_id": "t-1",
                "protocol_version": "2.0",
            },
            ensure_ascii=False,
        )
        s2 = json.dumps(
            {
                "type": "start_turn",
                "client_submission_id": "s2",
                "turn_id": "t-2",
                "protocol_version": "2.0",
            },
            ensure_ascii=False,
        )
        assert bridge.offer(s1) is True
        assert bridge.offer(s1) is True
        assert bridge.offer(s2) is True
        assert _wait_until(lambda: len(rec.frames()) >= 2, timeout=5.0), rec.frames()
        time.sleep(0.4)
        got = rec.frames()
        assert [json.loads(x).get("client_submission_id") for x in got] == ["s1", "s2"], got
        assert got == [s1, s2], got
    finally:
        bridge.stop()
        server.stop()


def test_m5_bridge_03_non_command_dropped_when_disconnected() -> None:
    """未连：非命令帧 offer 返回 False（计数），后端起来后也收不到这帧。"""
    port = _free_port()
    rec = Rec()
    stream = json.dumps(
        {"type": "content", "seq": 6, "protocol_version": "2.0"}, ensure_ascii=False
    )
    bridge = TurnBridge(port_provider=lambda: port, send_to_relay=lambda _t: True)
    server = None
    bridge.start()
    try:
        assert bridge.offer(stream) is False
        assert bridge._dropped == 1, bridge._dropped
        server = FakeWSServer(rec.on_text, port=port).start()
        assert _wait_until(lambda: bridge.connected, timeout=12.0), "bridge 没连上假后端"
        time.sleep(0.5)
        assert rec.frames() == [], f"断开时被丢弃的普通帧不应被补发：{rec.frames()!r}"
    finally:
        bridge.stop()
        if server is not None:
            server.stop()


def test_m5_bridge_04_pending_queue_cap_64() -> None:
    """未连：70 条不同 command_id ⇒ 只留最后 64 条（7..70），连上按序收到 64 帧。"""
    port = _free_port()
    rec = Rec()
    raws = [
        json.dumps(
            {"type": "cancel_turn", "command_id": f"c-{i}", "protocol_version": "2.0"},
            ensure_ascii=False,
        )
        for i in range(1, 71)
    ]
    bridge = TurnBridge(port_provider=lambda: port, send_to_relay=lambda _t: True)
    server = None
    bridge.start()
    try:
        for raw in raws:
            assert bridge.offer(raw) is True
        assert len(bridge._pending_cmds) == 64, len(bridge._pending_cmds)
        assert bridge._dropped == 6, bridge._dropped
        assert json.loads(bridge._pending_cmds[0])["command_id"] == "c-7"
        assert json.loads(bridge._pending_cmds[-1])["command_id"] == "c-70"

        server = FakeWSServer(rec.on_text, port=port).start()
        assert _wait_until(lambda: len(rec.frames()) >= 64, timeout=12.0), len(rec.frames())
        time.sleep(0.4)
        got = rec.frames()
        assert len(got) == 64, len(got)
        assert [json.loads(x)["command_id"] for x in got] == [
            f"c-{i}" for i in range(7, 71)
        ], [json.loads(x)["command_id"] for x in got]
    finally:
        bridge.stop()
        if server is not None:
            server.stop()


def test_m5_bridge_05_flush_send_failure_requeues() -> None:
    """假 ws 的 send 第一次抛异常 ⇒ 命令仍留在队首（未记幂等键），重连后能发出。"""
    bridge = TurnBridge(port_provider=lambda: 0, send_to_relay=lambda _t: True)
    raw = json.dumps(
        {"type": "message", "client_submission_id": "sub-1", "protocol_version": "2.0"},
        ensure_ascii=False,
    )
    assert bridge.offer(raw) is True
    assert len(bridge._pending_cmds) == 1

    class FlakyWS:
        def __init__(self) -> None:
            self.fail = True
            self.sent: list[str] = []

        def send(self, text: str) -> None:
            if self.fail:
                self.fail = False
                raise ConnectionError("send boom")
            self.sent.append(text)

    ws = FlakyWS()
    assert bridge._flush_pending_commands(ws) is False, "发送失败应返回 False"
    assert len(bridge._pending_cmds) == 1, "发送失败的命令必须放回队列"
    assert bridge._pending_cmds[0] == raw, bridge._pending_cmds[0]
    assert ws.sent == []
    assert "sub-1" not in bridge._recent_ids, "发送失败不应记幂等键"

    # 模拟重连：同一条命令仍在队首，这次发送成功
    assert bridge._flush_pending_commands(ws) is True
    assert ws.sent == [raw], ws.sent
    assert len(bridge._pending_cmds) == 0, bridge._pending_cmds
    assert bridge._is_recent("sub-1") is True

    # 已发过的命令即使再次入队，flush 也会跳过（不重复执行）
    bridge._pending_cmds.append(raw)
    assert bridge._flush_pending_commands(ws) is True
    assert ws.sent == [raw], ws.sent
    assert len(bridge._pending_cmds) == 0

    # stop() 清空待发命令
    bridge._pending_cmds.append(raw)
    bridge.stop()
    assert len(bridge._pending_cmds) == 0


def test_m5_bridge_06_non_command_forwarded_when_connected() -> None:
    """已连：普通 stream_event 照常经 outbox 转发（原样，不补字段）。"""
    rec = Rec()
    server = FakeWSServer(rec.on_text).start()
    port = server.port
    bridge = TurnBridge(port_provider=lambda: port, send_to_relay=lambda _t: True)
    bridge.start()
    try:
        assert _wait_until(lambda: bridge.connected, timeout=5.0)
        event = json.dumps(
            {"type": "content", "seq": 6, "protocol_version": "2.0"}, ensure_ascii=False
        )
        assert bridge.offer(event) is True
        assert _wait_until(lambda: len(rec.frames()) >= 1, timeout=5.0), rec.frames()
        assert rec.frames() == [event], rec.frames()
        assert bridge._dropped == 0, bridge._dropped
    finally:
        bridge.stop()
        server.stop()


# --------------------------------------------------------------------------- #
# §4 M5-2：换票退避重试
# --------------------------------------------------------------------------- #
def _run_exchange(tmp: str, script, *, rand: float = 0.5):
    """跑一次 ensure_fresh。

    ``script`` 元素：``(status, body)`` / ``(status, body, headers)`` / 异常实例；
    超出长度时复用最后一个元素。返回 ``(calls, sleeps, ticket, caught)``，
    其中 ``calls`` 是 ``(url, body)`` 列表，``caught`` 是捕到的 ``RelayTicketError``。
    """
    calls: list[tuple[str, dict]] = []
    sleeps: list[float] = []

    def fake_post(url: str, body: dict, timeout: float):
        idx = len(calls)
        calls.append((url, dict(body)))
        item = script[min(idx, len(script) - 1)]
        if isinstance(item, BaseException):
            raise item
        status = int(item[0])
        data = dict(item[1]) if isinstance(item[1], dict) else {}
        if status == 200:
            data.setdefault("device_id", body.get("device_id", ""))
        if len(item) > 2:
            return status, data, item[2]
        return status, data

    mgr = RelayTicketManager(
        RelayCredentialStore(Path(tmp)),
        http_base_provider=lambda: "https://relay.test",
        platform_token_provider=lambda: "platform-secret-token",
        post=fake_post,
        sleep=sleeps.append,
        rand=lambda: rand,
    )
    caught = None
    ticket = None
    try:
        ticket = mgr.ensure_fresh()
    except RelayTicketError as exc:
        caught = exc
    return calls, sleeps, ticket, caught


def test_m5_tickets_01_rate_limited_then_success() -> None:
    """前 3 次 429 + 第 4 次 200 ⇒ 成功，4 请求 3 sleep（0.5/1.5/3.0），sleep ≤ 10s，日志不打票。"""
    assert 429 in RETRY_STATUS and 503 in RETRY_STATUS and 400 not in RETRY_STATUS
    assert len(RETRY_DELAYS) == 3 and RETRY_AFTER_MAX == 10.0
    with tempfile.TemporaryDirectory() as tmp:
        script = [
            (429, {"error": "rate_limited"}),
            (429, {"error": "rate_limited"}),
            (429, {"error": "rate_limited"}),
            (200, _ok_payload()),
        ]
        with Capture("dt.relay.tickets") as cap:
            calls, sleeps, ticket, caught = _run_exchange(tmp, script, rand=0.5)
        assert caught is None, caught
        assert ticket is not None and ticket.access_token == "at-1", ticket
        assert len(calls) == 4, len(calls)
        assert all(url == "https://relay.test/relay/token" for url, _body in calls)
        assert calls[0][1]["grant_type"] == "platform", calls[0][1]
        # rand()=0.5 ⇒ 抖动系数 1.0（(0.5*2-1)*0.2 = 0）
        assert sleeps == [0.5, 1.5, 3.0], sleeps
        assert all(0 <= s <= 10.0 for s in sleeps), sleeps
        text = cap.text()
        assert "换票遇到 HTTP 429，0.50s 后重试（第 1/3 次）" in text, text
        assert "换票遇到 HTTP 429，1.50s 后重试（第 2/3 次）" in text, text
        assert "换票遇到 HTTP 429，3.00s 后重试（第 3/3 次）" in text, text
        assert "platform-secret-token" not in text, "平台票不得进日志"
        assert "rt-1" not in text, "refresh token 不得进日志"


def test_m5_tickets_02_exhausted_429() -> None:
    """4 次全 429 ⇒ RelayTicketError(retryable=True)，4 请求 3 sleep。"""
    with tempfile.TemporaryDirectory() as tmp:
        script = [(429, {"error": "rate_limited"})]
        calls, sleeps, ticket, caught = _run_exchange(tmp, script, rand=0.5)
    assert ticket is None
    assert isinstance(caught, RelayTicketError), caught
    assert caught.status == 429 and caught.retryable is True, caught
    assert len(calls) == 4, len(calls)
    assert sleeps == [0.5, 1.5, 3.0], sleeps


def test_m5_tickets_03_400_no_retry() -> None:
    """400 立即失败不重试：1 请求 0 sleep，retryable=False。"""
    with tempfile.TemporaryDirectory() as tmp:
        script = [(400, {"error": "invalid_request"})]
        calls, sleeps, ticket, caught = _run_exchange(tmp, script)
    assert ticket is None
    assert isinstance(caught, RelayTicketError), caught
    assert caught.status == 400 and caught.retryable is False, caught
    assert len(calls) == 1, len(calls)
    assert sleeps == [], sleeps


def test_m5_tickets_04_503_gateway_retry() -> None:
    """503→503→200 ⇒ 3 请求 2 sleep。"""
    with tempfile.TemporaryDirectory() as tmp:
        script = [
            (503, {"error": "unavailable"}),
            (503, {"error": "unavailable"}),
            (200, _ok_payload()),
        ]
        calls, sleeps, ticket, caught = _run_exchange(tmp, script, rand=0.5)
    assert caught is None, caught
    assert ticket is not None and ticket.access_token == "at-1"
    assert len(calls) == 3, len(calls)
    assert sleeps == [0.5, 1.5], sleeps


def test_m5_tickets_05_retry_after_header() -> None:
    """429 + Retry-After: 7 一次后 200 ⇒ sleep 恰好 7.0s（本实现 Retry-After 直接取值，不叠抖动）；>10 截到 10。"""
    with tempfile.TemporaryDirectory() as tmp:
        script = [
            (429, {"error": "rate_limited"}, {"Retry-After": "7"}),
            (200, _ok_payload()),
        ]
        # rand=0.0：若错误地叠了抖动会变成 7*0.8=5.6，这里断言 7.0 证明未抖动
        calls, sleeps, ticket, caught = _run_exchange(tmp, script, rand=0.0)
    assert caught is None, caught
    assert ticket is not None
    assert len(calls) == 2, len(calls)
    assert sleeps == [7.0], f"Retry-After 应直接采用 7.0s（无抖动），实际 {sleeps!r}"

    # 超过 RETRY_AFTER_MAX 截断到 10.0
    with tempfile.TemporaryDirectory() as tmp:
        script = [
            (429, {"error": "rate_limited"}, {"Retry-After": "999"}),
            (200, _ok_payload()),
        ]
        calls, sleeps, ticket, caught = _run_exchange(tmp, script, rand=0.0)
    assert caught is None and ticket is not None
    assert len(calls) == 2
    assert sleeps == [10.0], sleeps

    # Retry-After 非数字 ⇒ 按 RETRY_DELAYS 基础退避（rand=0.5 ⇒ 0.5）
    with tempfile.TemporaryDirectory() as tmp:
        script = [
            (429, {"error": "rate_limited"}, {"Retry-After": "soon"}),
            (200, _ok_payload()),
        ]
        calls, sleeps, ticket, caught = _run_exchange(tmp, script, rand=0.5)
    assert caught is None and ticket is not None
    assert len(calls) == 2
    assert sleeps == [0.5], sleeps


def test_m5_tickets_06_network_error_then_success() -> None:
    """URLError 三次后成功：4 请求 3 sleep，日志记「网络异常（URLError）」。"""
    with tempfile.TemporaryDirectory() as tmp:
        script = [
            urllib.error.URLError("temporary failure"),
            urllib.error.URLError("temporary failure"),
            urllib.error.URLError("temporary failure"),
            (200, _ok_payload()),
        ]
        with Capture("dt.relay.tickets") as cap:
            calls, sleeps, ticket, caught = _run_exchange(tmp, script, rand=0.5)
    assert caught is None, caught
    assert ticket is not None and ticket.access_token == "at-1"
    assert len(calls) == 4, len(calls)
    assert sleeps == [0.5, 1.5, 3.0], sleeps
    assert "换票遇到 网络异常（URLError）" in cap.text(), cap.text()


def test_m5_tickets_07_network_error_exhausted() -> None:
    """一直网络异常 ⇒ 重试 3 次后按现有路径抛 RelayTicketError(retryable=True)。"""
    with tempfile.TemporaryDirectory() as tmp:
        script = [urllib.error.URLError("down")]
        calls, sleeps, ticket, caught = _run_exchange(tmp, script, rand=0.5)
    assert ticket is None
    assert isinstance(caught, RelayTicketError), caught
    assert caught.retryable is True, caught
    assert isinstance(caught.__cause__, urllib.error.URLError), caught.__cause__
    assert len(calls) == 4, len(calls)
    assert sleeps == [0.5, 1.5, 3.0], sleeps


# --------------------------------------------------------------------------- #
# §5 M5-3：posix 票据权限
# --------------------------------------------------------------------------- #
def _sample_ticket(device_id: str = "m_test") -> RelayTicket:
    now = time.time()
    return RelayTicket(
        access_token="at-test",
        refresh_token="rt-test",
        device_id=device_id,
        role="desktop",
        account_id="acct-test",
        expires_at=now + 3600,
        refresh_expires_at=now + 86400,
    )


def test_m5_credentials_01_posix_chmod_0600_0700() -> None:
    """posix：临时文件创建即 0600；save()/clear() 后 chmod(文件,0600)+chmod(目录,0700)。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "cfg"
        store = RelayCredentialStore(root)
        ticket = _sample_ticket(store.device_id())
        fake = _FakeOS(os, name="posix")
        orig = credentials_mod.os
        credentials_mod.os = fake  # type: ignore[assignment]
        try:
            store.save(ticket)

            # 创建临时文件时就带 0600（避免「先宽权限创建再 chmod」的窗口）
            tmp_path = store._path.with_suffix(".json.tmp")
            expected_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            assert (tmp_path, expected_flags, 0o600) in fake.open_calls, fake.open_calls
            assert (store._path, 0o600) in fake.chmod_calls, fake.chmod_calls
            assert (store._path.parent, 0o700) in fake.chmod_calls, fake.chmod_calls
            assert (root / "relay.json").is_file()

            # clear() 末尾同样收紧权限
            fake.chmod_calls.clear()
            store.clear()
            assert (store._path, 0o600) in fake.chmod_calls, fake.chmod_calls
            assert (store._path.parent, 0o700) in fake.chmod_calls, fake.chmod_calls
            assert store.load() is None
        finally:
            credentials_mod.os = orig  # type: ignore[assignment]


def test_m5_credentials_02_chmod_failure_tolerated() -> None:
    """chmod 抛 PermissionError：save() 不抛、打 warning，且新实例能 load() 读回。"""
    def deny_chmod(path, mode) -> None:
        raise PermissionError("chmod denied")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "cfg"
        fake = _FakeOS(os, name="posix", chmod=deny_chmod)
        orig = credentials_mod.os
        credentials_mod.os = fake  # type: ignore[assignment]
        try:
            store = RelayCredentialStore(root)
            ticket = _sample_ticket(store.device_id())
            with Capture("dt.relay.credentials") as cap:
                store.save(ticket)  # 不应抛
                loaded = RelayCredentialStore(root).load()
            assert loaded is not None, "chmod 失败不应影响落盘"
            assert loaded.access_token == "at-test"
            assert loaded.refresh_token == "rt-test"
            assert loaded.device_id == ticket.device_id
            assert "票据文件权限收紧失败" in cap.text(), cap.text()
            assert len(fake.chmod_calls) >= 1
        finally:
            credentials_mod.os = orig  # type: ignore[assignment]


def test_m5_credentials_03_nt_skip_chmod_and_roundtrip() -> None:
    """非 posix 跳过 chmod；真机 save/load/clear 往返正常（Windows 走 DPAPI 回归 m1 路径）。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "cfg"
        store = RelayCredentialStore(root)
        ticket = _sample_ticket(store.device_id())
        store.save(ticket)
        assert (root / "relay.json").is_file()
        assert not (root / "relay.json.tmp").exists(), "临时文件应已被 os.replace 移走"

        loaded = RelayCredentialStore(root).load()
        assert loaded is not None
        assert (
            loaded.access_token,
            loaded.refresh_token,
            loaded.device_id,
            loaded.role,
            loaded.account_id,
        ) == ("at-test", "rt-test", ticket.device_id, "desktop", "acct-test")
        assert abs(loaded.expires_at - ticket.expires_at) < 1e-6
        assert abs(loaded.refresh_expires_at - ticket.refresh_expires_at) < 1e-6

        store.clear()
        assert RelayCredentialStore(root).load() is None
        assert RelayCredentialStore(root).device_id() == ticket.device_id, "清票必须保留 device_id"

        fake = _FakeOS(os, name="nt")
        orig = credentials_mod.os
        credentials_mod.os = fake  # type: ignore[assignment]
        try:
            store2 = RelayCredentialStore(root)
            store2.save(ticket)
            store2.clear()
        finally:
            credentials_mod.os = orig  # type: ignore[assignment]
        assert fake.chmod_calls == [], f"非 posix 不应调用 chmod：{fake.chmod_calls!r}"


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
