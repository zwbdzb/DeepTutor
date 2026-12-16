"""换票：``POST {device_relay_base}/relay/token``，全局单飞。

契约（``web/TokenExchangeRequest.java`` / ``TokenResponse.java``）：

* 首次（``grant_type=platform``）：``platform_token`` + ``device_id`` + ``role``；
* 续期（``grant_type=refresh``）：``refresh_token`` + ``device_id`` + ``role``
  —— **三者都必须带**，不一致时中继回 403，这是故意的（防"拿 A 设备票续 B 设备"）；
* 字段名全是 snake_case，返回 ``access_token`` / ``expires_in`` / ``refresh_token`` /
  ``refresh_expires_in`` / ``device_id`` / ``role`` / ``account_id``。

两条纪律：

1. **单飞**：并发调用 ``ensure_fresh`` 只发出一个 refresh 请求。中继侧 refresh 是
   一次性的（旧票可能被立即作废），两个并发 refresh 会让其中一个拿到 403，
   表现为"偶尔掉线后连不上"。
2. **不打票**：``refresh_token`` 是 90 天有效明文，日志里只允许出现
   :meth:`RelayTicket.redacted`。中继自己的 ``TokenResponse.toString()`` 都做了
   redact，这边一句 ``log.info("resp=%s", resp)`` 就会把整份响应打出来。

HTTP 用 stdlib ``urllib.request``（不新增依赖），手法照
``desktop/telemetry_reporter.py:169-177``，SSL/代理照 ``desktop/http_ssl.py:19``。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from ..http_ssl import trusted_ssl_context
from . import config as relay_config
from .credentials import RelayCredentialStore, RelayTicket

log = logging.getLogger("dt.relay.tickets")

_ROLE_DESKTOP = "desktop"
# 换票 POST 的返回解析用；超过这个长度基本不可能是错误 JSON，避免读脏数据
_MAX_RESPONSE_BYTES = 64 * 1024


class RelayTicketError(RuntimeError):
    """换票失败。``retryable`` 表示"等一会儿可能就好了"（429/5xx/网络）。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "", retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable


class RelayAuthRequired(RelayTicketError):
    """没有可用的平台登录态 / refresh 票也失效了 —— 等用户登录，不要重试风暴。"""


def _no_proxy_opener():
    """与 WS 侧同一套代理策略（见 relay/config.py:USE_SYSTEM_PROXY 的说明）。

    换票走 urllib、长连接走 websockets，两边各读一次环境变量就可能走出不同代理，
    症状是"票换到了、WS 连不上"。所以这里显式跟随 ``USE_SYSTEM_PROXY``。
    """
    handlers: list[Any] = [urllib.request.HTTPSHandler(context=trusted_ssl_context())]
    if not relay_config.USE_SYSTEM_PROXY:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def post_json(
    url: str,
    payload: dict[str, Any],
    timeout: float = relay_config.TICKET_TIMEOUT,
    *,
    headers: Optional[dict[str, str]] = None,
) -> tuple[int, dict[str, Any]]:
    """POST JSON，返回 ``(status, body)``。HTTP 错误码也当"有响应"返回，不抛。

    ``headers`` 是给配对码申领用的附加头（``Authorization: Bearer <access>``）；
    换票本身不带（身份在 body 的 grant_type 里）。
    """
    request_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=request_headers,
        method="POST",
    )
    opener = _no_proxy_opener()
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(_MAX_RESPONSE_BYTES)
            status = int(response.status)
    except urllib.error.HTTPError as exc:  # 4xx/5xx 都走这里
        try:
            raw = exc.read(_MAX_RESPONSE_BYTES)
        except Exception:  # noqa: BLE001
            raw = b""
        status = int(exc.code)
    body: dict[str, Any] = {}
    if raw:
        try:
            decoded = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(decoded, dict):
                body = decoded
        except ValueError:
            body = {}
    return status, body


class RelayTicketManager:
    """拿着"平台登录态"换"relay 票"，并对并发调用做单飞。

    ``post`` 与 ``clock`` 可注入，单测用它打桩计次（验收项 2 就靠这个）。
    """

    def __init__(
        self,
        store: Optional[RelayCredentialStore] = None,
        *,
        http_base_provider: Callable[[], str] = relay_config.resolve_device_relay_http,
        platform_token_provider: Optional[Callable[[], str]] = None,
        post: Optional[Callable[[str, dict[str, Any], float], tuple[int, dict[str, Any]]]] = None,
        clock: Callable[[], float] = time.time,
        skew: float = relay_config.ACCESS_SKEW,
        timeout: float = relay_config.TICKET_TIMEOUT,
    ) -> None:
        self._store = store or RelayCredentialStore()
        self._http_base = http_base_provider
        self._platform_token = platform_token_provider or (lambda: "")
        self._post = post or post_json
        self._clock = clock
        self._skew = skew
        self._timeout = timeout
        self._ticket: Optional[RelayTicket] = None
        self._state_lock = threading.RLock()
        # 单飞闸门：持锁期间只可能有一个刷新请求在飞
        self._flight = threading.Lock()
        self._loaded = False

    # -- 对外 -------------------------------------------------------------- #
    @property
    def device_id(self) -> str:
        return self._store.device_id()

    def current(self) -> Optional[RelayTicket]:
        with self._state_lock:
            self._ensure_loaded()
            return self._ticket

    def invalidate_access(self) -> None:
        """握手被 401/403 拒绝时调用：只把 access 标成过期，保留 refresh 票。"""
        with self._state_lock:
            self._ensure_loaded()
            ticket = self._ticket
            if ticket is None:
                return
            self._ticket = RelayTicket(
                access_token="",
                refresh_token=ticket.refresh_token,
                device_id=ticket.device_id,
                role=ticket.role,
                account_id=ticket.account_id,
                expires_at=0.0,
                refresh_expires_at=ticket.refresh_expires_at,
            )
            log.info("relay access token 被判失效，下次连接前会重新换票")

    def ensure_fresh(self) -> RelayTicket:
        """返回**可用**的票；必要时换票。并发调用只会产生一个网络请求。"""
        with self._state_lock:
            self._ensure_loaded()
            ticket = self._ticket
            if ticket is not None and ticket.access_usable(self._skew, now=self._clock()):
                return ticket

        with self._flight:
            # 双检：等锁期间别人可能已经刷好了，不要重复换
            with self._state_lock:
                ticket = self._ticket
                if ticket is not None and ticket.access_usable(self._skew, now=self._clock()):
                    return ticket
            return self._refresh_locked()

    # -- 内部 -------------------------------------------------------------- #
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._ticket = self._store.load()
        self._loaded = True
        if self._ticket is not None:
            log.info("已加载本地 relay 票：%s", self._ticket.redacted())

    def _refresh_locked(self) -> RelayTicket:
        """调用方必须持有 ``self._flight``。"""
        http_base = (self._http_base() or "").rstrip("/")
        if not http_base:
            raise RelayTicketError(
                "device_relay_base 未配置：遥控通道不会启用",
                code="device_relay_unset",
            )

        device_id = self._store.device_id()
        with self._state_lock:
            existing = self._ticket

        grant_type = "refresh"
        body: dict[str, Any]
        if existing is not None and existing.refresh_usable(now=self._clock()):
            body = {
                "grant_type": "refresh",
                "refresh_token": existing.refresh_token,
                "device_id": device_id,
                "role": _ROLE_DESKTOP,
            }
        else:
            grant_type = "platform"
            platform_token = (self._platform_token() or "").strip()
            if not platform_token:
                raise RelayAuthRequired(
                    "没有可用的平台登录态（未登录或 access token 已过期），遥控暂不启用",
                    code="platform_token_missing",
                )
            body = {
                "grant_type": "platform",
                "platform_token": platform_token,
                "device_id": device_id,
                "role": _ROLE_DESKTOP,
            }

        url = f"{http_base}/relay/token"
        log.info("换票：grant_type=%s device_id=%s", grant_type, device_id)
        try:
            status, data = self._post(url, body, self._timeout)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise RelayTicketError(f"换票请求失败：{exc}", retryable=True) from exc

        if status != 200:
            code = str(data.get("error") or data.get("code") or "")
            detail = str(data.get("error_description") or data.get("message") or "")[:200]
            # refresh 被拒（票过期/被撤销/设备不一致）→ 清票，下一步退回 platform 换票。
            # 不要把 403 当网络错误重试：那是"这组参数不被接受"，重试一万次也一样。
            if grant_type == "refresh" and status in (400, 401, 403):
                log.info("refresh 票被拒（%s %s），改用平台登录态重新换票", status, code)
                self._store.clear()
                with self._state_lock:
                    self._ticket = None
                raise RelayAuthRequired(
                    f"refresh 票已失效（{status} {code}）", status=status, code=code
                )
            raise RelayTicketError(
                f"换票被拒：HTTP {status} {code} {detail}".strip(),
                status=status,
                code=code,
                retryable=status in (408, 425, 429, 500, 502, 503, 504),
            )

        ticket = self._ticket_from_response(data, device_id)
        self._store.save(ticket)
        with self._state_lock:
            self._ticket = ticket
        # 只打 redacted：expires_in 可以打，token 一个字符都不行
        log.info("换票成功：%s", ticket.redacted())
        return ticket

    def _ticket_from_response(self, data: dict[str, Any], device_id: str) -> RelayTicket:
        access = str(data.get("access_token") or "")
        if not access:
            raise RelayTicketError(
                "换票响应缺少 access_token", code="malformed_response", retryable=True
            )
        now = self._clock()

        def _seconds(key: str) -> float:
            try:
                return max(0.0, float(data.get(key) or 0))
            except (TypeError, ValueError):
                return 0.0

        echoed = str(data.get("device_id") or "").strip()
        if echoed and echoed != device_id:
            # 中继只是回显请求体里的 device_id。真出现不一致，说明我们这条链路
            # 用错了设备身份（连通了也"连上了没反应"），以本地为准并留证。
            log.warning(
                "换票响应的 device_id（%s）与请求（%s）不一致，以本地为准", echoed, device_id
            )

        return RelayTicket(
            access_token=access,
            refresh_token=str(data.get("refresh_token") or ""),
            device_id=device_id,
            role=str(data.get("role") or _ROLE_DESKTOP),
            account_id=str(data.get("account_id") or ""),
            expires_at=now + _seconds("expires_in"),
            refresh_expires_at=now + _seconds("refresh_expires_in"),
        )
