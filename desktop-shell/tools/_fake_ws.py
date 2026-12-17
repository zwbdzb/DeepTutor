# -*- coding: utf-8 -*-
"""测试用极简 WebSocket 服务端（仅 text 帧，RFC 6455 客户端侧对端）。

为什么不用 ``websockets.sync.server``：
它在 Windows 上 ``Server.shutdown()`` 会卡在 ``socket_closed.wait()`` —— 关闭监听
socket 后唤醒 ``serve_forever`` 靠的是 ``shutdown_notifier``，而那条路径在 win32 上
被跳过（``websockets/sync/server.py`` 里 ``if sys.platform != "win32"``）。测试跑完
挂在 ``with serve(...)`` 的 ``__exit__`` 上，表现为"单测永不结束"。

这个实现只做测试需要的事：握手（并**记录请求头**，用来断言
``Sec-WebSocket-Protocol`` / ``Authorization``）、收发 text 帧、close 帧。
所有线程都是 daemon，关掉监听 socket 即可，不存在 shutdown 卡死。
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
from typing import Callable, Optional

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()


class WSConn:
    """一条已握手的连接。"""

    def __init__(self, sock: socket.socket, headers: dict[str, str]) -> None:
        self.sock = sock
        self.headers = headers
        self.closed = False
        self._send_lock = threading.Lock()
        self._buf = b""

    # -- 收 -------------------------------------------------------------- #
    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("peer closed")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def recv_text(self) -> Optional[str]:
        """读一条完整 text 消息；对端关闭/close 帧返回 ``None``。"""
        fragments: list[bytes] = []
        while True:
            try:
                b1, b2 = self._read_exact(2)
            except (ConnectionError, OSError):
                return None
            opcode = b1 & 0x0F
            fin = bool(b1 & 0x80)
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b"\x00\x00\x00\x00"
            payload = bytearray(self._read_exact(length))
            if masked:
                for i in range(length):
                    payload[i] ^= mask[i % 4]
            if opcode == 0x8:  # close
                self.close()
                return None
            if opcode == 0x9:  # ping
                self._send_frame(0xA, bytes(payload))
                continue
            if opcode == 0xA:  # pong
                continue
            fragments.append(bytes(payload))
            if fin:
                try:
                    return b"".join(fragments).decode("utf-8")
                except UnicodeDecodeError:
                    return ""

    # -- 发 -------------------------------------------------------------- #
    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header += bytes([length])
        elif length < (1 << 16):
            header += bytes([126]) + struct.pack("!H", length)
        else:
            header += bytes([127]) + struct.pack("!Q", length)
        with self._send_lock:
            self.sock.sendall(header + payload)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_json(self, payload: dict) -> None:
        self.send_text(json.dumps(payload, ensure_ascii=False))

    def close(self, code: int = 1000) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._send_frame(0x8, struct.pack("!H", code))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class FakeWSServer:
    """``on_text(conn, text)`` 在每条连接自己的线程里串行调用。"""

    def __init__(
        self,
        on_text: Callable[[WSConn, str], None],
        *,
        on_open: Optional[Callable[[WSConn], None]] = None,
        subprotocol: str = "relay.v1",
        handshake_reject: Optional[tuple[int, dict[str, str]]] = None,
        port: int = 0,
    ) -> None:
        self._on_text = on_text
        self._on_open = on_open
        self._subprotocol = subprotocol
        # (http_status, extra_headers)：模拟中继 HandshakeGuardFilter 在握手期拒绝
        # （429 + X-Relay-Close-Code: 1013 + Retry-After / 400 + X-Relay-Close-Code: 4008）
        self.handshake_reject = handshake_reject
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", int(port)))
        self._listener.listen(8)
        self._listener.settimeout(0.2)
        self.port = int(self._listener.getsockname()[1])
        self._stop = threading.Event()
        self._conns: list[WSConn] = []
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.handshake_headers: list[dict[str, str]] = []
        self.request_targets: list[str] = []

    def start(self) -> "FakeWSServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        for conn in list(self._conns):
            conn.close()

    def __enter__(self) -> "FakeWSServer":
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.stop()

    # -- 内部 ------------------------------------------------------------ #
    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                sock, _addr = self._listener.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(sock,), daemon=True).start()

    def _handle(self, sock: socket.socket) -> None:
        try:
            sock.settimeout(10)
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = sock.recv(4096)
                if not chunk:
                    sock.close()
                    return
                raw += chunk
            head, _, rest = raw.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            request_line = lines[0].split(" ")
            target = request_line[1] if len(request_line) > 1 else ""
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()
            self.handshake_headers.append(headers)
            self.request_targets.append(target)

            reject = self.handshake_reject
            if reject is not None:
                status, extra = reject
                reasons = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
                           429: "Too Many Requests", 503: "Service Unavailable"}
                out = [
                    f"HTTP/1.1 {int(status)} {reasons.get(int(status), 'Error')}",
                    "Content-Length: 0",
                    "Connection: close",
                ]
                for name, value in (extra or {}).items():
                    out.append(f"{name}: {value}")
                sock.sendall(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
                sock.close()
                return

            key = headers.get("sec-websocket-key", "")
            accept = _accept_key(key)
            protocol = headers.get("sec-websocket-protocol", "")
            response = [
                "HTTP/1.1 101 Switching Protocols",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Accept: {accept}",
            ]
            if protocol and self._subprotocol:
                # 回第一个子协议（与真实中继一致：协商选一个）
                chosen = protocol.split(",")[0].strip()
                response.append(f"Sec-WebSocket-Protocol: {chosen}")
            sock.sendall(("\r\n".join(response) + "\r\n\r\n").encode("latin-1"))

            conn = WSConn(sock, headers)
            conn._buf = rest
            self._conns.append(conn)
            if self._on_open is not None:
                self._on_open(conn)
            while not self._stop.is_set():
                text = conn.recv_text()
                if text is None:
                    break
                self._on_text(conn, text)
        except (OSError, ConnectionError):
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass
