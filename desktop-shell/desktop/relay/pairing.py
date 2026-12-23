"""配对码申领（M2 · PC 侧唯一的动作）：``POST {relay_http_base}/relay/pairing``。

中继要求调用方是 **desktop 身份** 的票（``PairingRoutes.issue`` 校验
``ConnectionRole.DESKTOP``），返回 6 位数字码、300 秒有效，**明文只在这个响应里
出现一次**（库里只存 SHA-256）。所以桌面端每次点「获取配对码 / 刷新配对码」都要现领新码，
不能缓存复用旧码。

三处容易踩的坑，都写在这里免得下一个人重踩：

1. **地址**必须走 ``resolve_device_relay_http()``（与 WS 同源同 host），
   **不能**用 LLM 网关那条 ``normalize_relay()`` —— 那条链会补 ``/v1``，
   打出去就是 ``POST /v1/relay/pairing`` 404。
2. **请求体字段名一个字母都不能错**：``{"name": ..., "platform": ...}``。
   这两个字段就是 M2 的"设备列表"数据源：中继靠它们把设备登记进
   ``relay_device``，手机 ``GET /relay/devices`` 才看得到这台电脑。
   ``platform`` 只认小写 ``windows`` / ``macos`` / ``linux``，认不出给 ``unknown``。
3. **``name`` 进日志前必须清掉 CR/LF/控制字符**（日志注入：一条 INFO 被拆成两行，
   伪造出第二条看起来合法的日志）。发给中继的原值**可以保留**——它入库，不写我们的
   日志。清洗只发生在日志侧（:func:`sanitize_for_log`）。

失败策略（prompt §1.1）：
* ``401``（票无效/过期）→ 标失效、换票、**重试一次**；再来 401 就放弃（等用户重新登录）；
* ``403``（票不是 desktop 角色 / 配对已吊销）→ 打 ERROR 并放弃，**不重试**；
* ``5xx`` / 网络错误 → 退避重试 3 次（1s / 3s / 9s）后放弃。
"""
from __future__ import annotations

import logging
import socket
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import quote

from . import config as relay_config
from .tickets import (
    RelayAuthRequired,
    RelayTicketError,
    RelayTicketManager,
    delete_json as _base_delete_json,
    get_json as _base_get_json,
    post_json as _base_post_json,
    put_json as _base_put_json,
)

log = logging.getLogger("dt.relay.pairing")

# 与中继表列宽对齐（relay_device.name VARCHAR(128) / platform VARCHAR(32)）
NAME_MAX = 128
PLATFORM_MAX = 32
# 首次 + 3 次重试；退避 1s / 3s / 9s
MAX_ATTEMPTS = 4
RETRY_DELAYS = (1.0, 3.0, 9.0)
# 有重试价值的 HTTP 状态：限流与 5xx（403/400 这类"这组参数不被接受"重试一万次也一样）
_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_MAX_RESPONSE_BYTES = 16 * 1024


def detect_platform(sys_name: Optional[str] = None) -> str:
    """把 ``sys.platform`` 归一成中继认的三个小写短串之一；认不出返回 ``unknown``。"""
    key = str(sys_name if sys_name is not None else sys.platform).lower()
    if key.startswith("win"):
        return "windows"
    if key.startswith("darwin") or key.startswith("mac"):
        return "macos"
    if key.startswith("linux"):
        return "linux"
    return "unknown"


def machine_name() -> str:
    """本机展示名：``socket.gethostname()``，截断到 128 字符。"""
    try:
        raw = socket.gethostname() or ""
    except OSError:
        return ""
    return raw[:NAME_MAX]


def sanitize_for_log(value: Any, limit: int = 128) -> str:
    """把任意值压成**单行**且不含控制字符的文本（只用于日志，不用于发给中继的原值）。

    ``\\r`` / ``\\n`` / 其它 C0 控制字符、DEL、C1 控制字符（``\\x80-\\x9f``）以及
    Unicode 行分隔符 ``\\u2028`` / ``\\u2029`` 一律替换成空格：否则一条 INFO 会被
    拆成多行，攻击者（或一台机器名被改过的电脑）可以伪造出第二条日志。
    """
    text = str(value if value is not None else "")
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if (
            ch in "\r\n\u2028\u2029"
            or code < 0x20
            or code == 0x7F
            or 0x80 <= code <= 0x9F
        ):
            out.append(" ")
        else:
            out.append(ch)
    cleaned = "".join(out).strip()
    if limit > 0 and len(cleaned) > limit:
        cleaned = cleaned[: max(0, limit - 1)] + "…"
    return cleaned


@dataclass(frozen=True)
class PairingCode:
    """一次申领的结果。``issued_at`` 是 **epoch 秒**（本地时钟）。"""

    code: str
    expires_in: int = 300
    device_id: str = ""
    issued_at: float = 0.0

    def remaining(self, now: Optional[float] = None) -> int:
        """剩余有效期（秒，向下取整到 0）。"""
        current = time.time() if now is None else now
        return max(0, int(round(self.issued_at + self.expires_in - current)))

    def expired(self, now: Optional[float] = None) -> bool:
        return self.remaining(now) <= 0

    def redacted(self) -> str:
        """日志用表示（**不含码**：本地日志也会被用户发进工单）。"""
        return f"device={self.device_id or '-'} expires_in={self.expires_in}s"


class PairingError(RuntimeError):
    """申领配对码失败。``retryable`` 表示"等一会儿可能就好了"。"""

    def __init__(
        self, message: str, *, status: int = 0, code: str = "", retryable: bool = False
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class PairedPhone:
    """一台已配对手机（``GET /relay/pairing`` 的一条）。"""

    phone_id: str
    phone_label: str = ""
    scopes: tuple[str, ...] = ()
    created_at: str = ""


class PairingAuthError(PairingError):
    """票不够用：没有平台登录态 / 401 / 403 —— 重试无意义，等用户处理。"""


def post_pairing(
    url: str, access_token: str, payload: dict[str, Any], timeout: float
) -> tuple[int, dict[str, Any]]:
    """带桌面 access 票 POST ``/relay/pairing``（实现复用 tickets.post_json）。"""
    return _base_post_json(
        url, payload, timeout, headers={"Authorization": f"Bearer {access_token}"}
    )


class PairingService:
    """申领配对码 + 记住最近一次（供 :meth:`current_code` 查询，不缓存复用）。"""

    def __init__(
        self,
        tickets: Optional[RelayTicketManager] = None,
        *,
        http_base_provider: Callable[[], str] = relay_config.resolve_device_relay_http,
        platform_token_provider: Optional[Callable[[], str]] = None,
        post: Optional[
            Callable[[str, str, dict[str, Any], float], tuple[int, dict[str, Any]]]
        ] = None,
        get: Optional[Callable[[str, str, float], tuple[int, dict[str, Any]]]] = None,
        delete: Optional[Callable[[str, str, float], tuple[int, dict[str, Any]]]] = None,
        put: Optional[
            Callable[[str, str, dict[str, Any], float], tuple[int, dict[str, Any]]]
        ] = None,
        root: Optional[object] = None,
        name_provider: Callable[[], str] = machine_name,
        platform_provider: Callable[[], str] = detect_platform,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        timeout: Optional[float] = None,
        on_issued: Optional[Callable[[PairingCode], None]] = None,
    ) -> None:
        self._tickets = tickets or RelayTicketManager(
            platform_token_provider=platform_token_provider
        )
        self._http_base = http_base_provider
        self._post = post or post_pairing
        self._get = get or _base_get_json
        self._delete = delete or _base_delete_json
        self._put = put or _base_put_json
        self._root = root
        self._name = name_provider
        self._platform = platform_provider
        self._clock = clock
        self._sleep = sleep
        self._timeout = relay_config.TICKET_TIMEOUT if timeout is None else timeout
        self._on_issued = on_issued
        self._lock = threading.Lock()
        self._last: Optional[PairingCode] = None

    # -- 对外 -------------------------------------------------------------- #
    @property
    def tickets(self) -> RelayTicketManager:
        return self._tickets

    def last_code(self) -> Optional[PairingCode]:
        with self._lock:
            return self._last

    def current_code(self, now: Optional[float] = None) -> Optional[PairingCode]:
        """最近一次**仍未过期**的码（没有/已过期返回 ``None``）。"""
        code = self.last_code()
        current = self._clock() if now is None else now
        if code is None or code.expired(current):
            return None
        return code

    def request_code(self) -> PairingCode:
        """现领一个新码（每次都打一次中继，不复用旧码）。"""
        http_base = (self._http_base() or "").rstrip("/")
        if not http_base:
            raise PairingError(
                "device_relay_base 未配置（设 %s 或 endpoints.json 的 %s）"
                % (relay_config.DEVICE_RELAY_ENV, relay_config.DEVICE_RELAY_KEY),
                code="device_relay_unset",
            )
        url = f"{http_base}/relay/pairing"
        name = str(self._name() or "")
        platform = str(self._platform() or "unknown")
        body = {"name": name[:NAME_MAX], "platform": platform[:PLATFORM_MAX]}

        auth_retried = False
        attempt = 0
        while True:
            try:
                ticket = self._tickets.ensure_fresh()
            except RelayAuthRequired as exc:
                raise PairingAuthError(
                    f"没有可用的平台登录态：{exc}", code=exc.code or "auth_required"
                ) from exc
            except RelayTicketError as exc:
                raise PairingError(
                    f"换票失败：{exc}", status=exc.status, code=exc.code, retryable=exc.retryable
                ) from exc

            network_error = ""
            try:
                status, data = self._post(url, ticket.access_token, body, self._timeout)
            except Exception as exc:  # noqa: BLE001  URLError/OSError/Timeout/ssl 一律按网络错
                status, data, network_error = 0, {}, f"{type(exc).__name__}: {exc}"

            if status == 200:
                code = str(data.get("code") or "").strip()
                if not code:
                    raise PairingError(
                        "配对码响应缺少 code", status=200, code="malformed_response"
                    )
                try:
                    expires_in = int(data.get("expires_in") or 0)
                except (TypeError, ValueError):
                    expires_in = 0
                device_id = str(data.get("device_id") or ticket.device_id or "")
                result = PairingCode(
                    code=code,
                    expires_in=expires_in,
                    device_id=device_id,
                    issued_at=self._clock(),
                )
                with self._lock:
                    self._last = result
                # 码可以进本地日志（300 秒就失效，且这是桌面本机日志）；
                # name / platform / device 一律先清洗成单行再打。
                log.info(
                    "已申领配对码 code=%s expires_in=%ss device=%s name=%s platform=%s",
                    sanitize_for_log(code, 16),
                    expires_in,
                    sanitize_for_log(device_id, 64),
                    sanitize_for_log(name, NAME_MAX),
                    sanitize_for_log(platform, PLATFORM_MAX),
                )
                if self._on_issued is not None:
                    try:
                        self._on_issued(result)
                    except Exception:  # noqa: BLE001  回调失败不影响申领结果
                        log.debug("on_issued 回调异常（忽略）", exc_info=True)
                return result

            if status == 401 and not auth_retried:
                # 票可能刚好过期 / 被撤销：标失效，下一轮 ensure_fresh 会换新票，再试一次
                auth_retried = True
                self._tickets.invalidate_access()
                log.info("配对码申领被 401 拒绝，重新换票后重试一次")
                continue

            if status in (401, 403):
                if status == 401:
                    log.error("配对码申领被拒（HTTP 401）：票无效或被撤销（已重试过一次）")
                    raise PairingAuthError(
                        "配对码申领被拒：HTTP 401（票无效）", status=401, code="unauthorized"
                    )
                log.error(
                    "配对码申领被拒（HTTP 403）：票不是 desktop 角色或配对已吊销，放弃"
                )
                raise PairingAuthError(
                    "配对码申领被拒：HTTP 403（无 desktop 角色/已吊销）",
                    status=403,
                    code="forbidden",
                )

            retryable = bool(network_error) or status in _RETRYABLE_STATUS or status >= 500
            attempt += 1
            if retryable and attempt < MAX_ATTEMPTS:
                delay = RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)]
                log.warning(
                    "配对码申领失败（%s），%.0fs 后重试（第 %d/%d 次）",
                    network_error or f"HTTP {status}",
                    delay,
                    attempt,
                    MAX_ATTEMPTS - 1,
                )
                self._sleep(delay)
                continue

            detail = network_error or f"HTTP {status}"
            raise PairingError(
                f"配对码申领失败：{detail}", status=status, retryable=retryable
            )

    # -- M4：已配对手机列表 / 按手机解绑 ------------------------------------- #
    def _http_base_or_raise(self) -> str:
        http_base = (self._http_base() or "").rstrip("/")
        if not http_base:
            raise PairingError(
                "device_relay_base 未配置（设 %s 或 endpoints.json 的 %s）"
                % (relay_config.DEVICE_RELAY_ENV, relay_config.DEVICE_RELAY_KEY),
                code="device_relay_unset",
            )
        return http_base

    def _fresh_ticket(self) -> Any:
        try:
            return self._tickets.ensure_fresh()
        except RelayAuthRequired as exc:
            raise PairingAuthError(
                f"没有可用的平台登录态：{exc}", code=exc.code or "auth_required"
            ) from exc
        except RelayTicketError as exc:
            raise PairingError(
                f"换票失败：{exc}",
                status=exc.status,
                code=exc.code,
                retryable=exc.retryable,
            ) from exc

    def _phone_request(
        self,
        url: str,
        call: Callable[[str, str, float], tuple[int, dict[str, Any]]],
        *,
        what: str,
    ) -> dict[str, Any]:
        """带票发 GET/DELETE：401/403 换票重试一次；其它错误按契约映射成 PairingError。"""
        auth_retried = False
        while True:
            ticket = self._fresh_ticket()
            try:
                status, data = call(url, ticket.access_token, self._timeout)
            except Exception as exc:  # noqa: BLE001  网络/超时/ssl 一律判可重试网络错
                raise PairingError(
                    f"{what}失败：{type(exc).__name__}: {exc}",
                    code="network_error",
                    retryable=True,
                ) from exc
            if not isinstance(data, dict):
                data = {}

            if status in (401, 403):
                if not auth_retried:
                    auth_retried = True
                    self._tickets.invalidate_access()
                    log.info("%s被 %s 拒绝，重新换票后重试一次", what, status)
                    continue
                code = str(data.get("code") or "auth_rejected")
                raise PairingAuthError(
                    f"{what}被拒：HTTP {status}（{code}）", status=status, code=code
                )

            if status != 200:
                raise PairingError(
                    f"{what}失败：HTTP {status}",
                    status=status,
                    code=str(data.get("code") or ""),
                    retryable=status in _RETRYABLE_STATUS,
                )
            return data

    def list_phones(self) -> list[PairedPhone]:
        """拉取本机已配对的手机列表（保持中继返回顺序；逐行容错）。"""
        http_base = self._http_base_or_raise()
        url = f"{http_base}/relay/pairing"
        data = self._phone_request(url, self._get, what="获取已配对手机")
        pairs = data.get("pairs")
        if not isinstance(pairs, list):
            pairs = []
        phones: list[PairedPhone] = []
        for item in pairs:
            if not isinstance(item, dict):
                log.debug("已配对手机条目不是对象，已跳过")
                continue
            raw_id = item.get("phone_id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                log.debug("已配对手机条目缺少有效 phone_id，已跳过")
                continue
            phone_id = raw_id.strip()
            raw_label = item.get("phone_label")
            phone_label = raw_label if isinstance(raw_label, str) else ""
            raw_scopes = item.get("scopes")
            if isinstance(raw_scopes, list):
                scopes = tuple(s for s in raw_scopes if isinstance(s, str))
            else:
                scopes = ()
            raw_created = item.get("created_at")
            created_at = raw_created if isinstance(raw_created, str) else ""
            phones.append(
                PairedPhone(
                    phone_id=phone_id,
                    phone_label=phone_label,
                    scopes=scopes,
                    created_at=created_at,
                )
            )
        log.info(
            "已配对手机 %d 台%s",
            len(phones),
            ("：" + ", ".join(sanitize_for_log(p.phone_id, 64) for p in phones))
            if phones
            else "",
        )
        return phones

    def unpair_phone(self, phone_id: str) -> dict[str, Any]:
        """解绑一台手机（``DELETE /relay/pairing/{phone_id}``）。幂等：已解绑也返回成功。"""
        pid = str(phone_id or "").strip()
        if not pid or len(pid) > 128 or "/" in pid:
            raise PairingError("phone_id 非法（为空/超长/含斜杠）", code="invalid_phone_id")
        http_base = self._http_base_or_raise()
        url = f"{http_base}/relay/pairing/{quote(pid, safe='')}"
        data = self._phone_request(url, self._delete, what="解除配对")
        if data.get("revoked") is not True:
            raise PairingError(
                "解除配对响应缺少 revoked=true", status=200, code="malformed_response"
            )

        def _as_int(key: str) -> int:
            value = data.get(key)
            if isinstance(value, bool) or value is None:
                return 0
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0

        result = {
            "revoked": True,
            "pairs_revoked": _as_int("pairs_revoked"),
            "families_revoked": _as_int("families_revoked"),
            "phones_closed": _as_int("phones_closed"),
        }
        log.info(
            "解除配对 phone=%s pairs_revoked=%s families_revoked=%s phones_closed=%s",
            sanitize_for_log(pid, 64),
            result["pairs_revoked"],
            result["families_revoked"],
            result["phones_closed"],
        )
        return result

    # -- v2：允许移动设备远程连接（本地开关 + 上报中继） -------------------- #
    def remote_enabled(self) -> bool:
        """本地持久化的「允许移动设备远程连接」开关（缺省 True）。"""
        return relay_config.resolve_remote_enabled(self._root)

    def set_remote_enabled(self, enabled: bool) -> dict[str, Any]:
        """写本地配置并上报中继（``PUT /relay/devices/{id}/remote-enabled``）。

        顺序：**先写本地、再上报**——上报失败**不回滚**本地（用户的意图已记下），
        由 :class:`PairingError` 抛给 UI 提示重试；下次启动 ``sync_remote_enabled``
        会把本地值重报一次完成对齐。
        """
        flag = bool(enabled)
        relay_config.set_remote_enabled(self._root, flag)
        device_id = self._report_remote_enabled(flag)
        log.info(
            "远程连接开关已写本地并上报 remote_enabled=%s device=%s",
            flag,
            sanitize_for_log(device_id, 64),
        )
        return {"remote_enabled": flag, "device_id": device_id}

    def sync_remote_enabled(self) -> dict[str, Any]:
        """把本地开关值重报一次（启动对齐：本地关了而中继还是开的时以本地为准）。

        先登记本机（``PUT /relay/devices/{id}``）再上报开关：v2 下线配对码之后，
        设备行只由这条登记端点写入；不先登记，开关上报会对着一台「没登记过的机器」拿到
        404 ``device_not_found``。

        登记失败**不阻断**开关上报：老版本中继没有这条路由（404/405），此时直接上报
        仍可能成功（行是过去旧配对码流程留下的）；就算上报也 404，``_report_remote_enabled``
        里还有一次「404 device_not_found → 自动登记后重试」的兜底。
        """
        flag = self.remote_enabled()
        try:
            self.register_device()
        except PairingError as exc:
            log.warning(
                "启动时登记设备失败（继续上报开关）：%s", sanitize_for_log(str(exc), 200)
            )
        device_id = self._report_remote_enabled(flag)
        log.info(
            "远程连接开关启动对齐 remote_enabled=%s device=%s",
            flag,
            sanitize_for_log(device_id, 64),
        )
        return {"remote_enabled": flag, "device_id": device_id}

    def register_device(self) -> dict[str, Any]:
        """向中继登记/刷新本机设备行（``PUT /relay/devices/{id}``，v2）。

        <h2>为什么 PC 必须做这件事</h2>
        v2 下线了配对码申领（``POST /relay/pairing``），而「往 ``relay_device`` 写一行」
        过去只挂在发码上。不登记的话：手机 ``GET /relay/devices`` 里看不到这台电脑，
        ``PUT .../remote-enabled`` 也会 404。

        <h2>为什么登记能治好「一台电脑在手机上显示成两台」</h2>
        ``device_id`` 是 PC 本地 ``relay.json`` 生成的：删掉/重建这个文件，同一台电脑就换了
        一个新 id。中继在登记「新身份」时会把<b>同账号 + 同名 + 同平台 + 离线</b>的旧身份行
        退役（吊销旧配对并删行），响应里的 ``retired`` 就是被退役的旧设备 id 列表。

        失败策略与 ``_report_remote_enabled`` 一致：401/403 换票重试一次；其它状态按
        ``PairingError`` 抛出（5xx/网络错标 ``retryable``）。
        """
        http_base = self._http_base_or_raise()
        name = str(self._name() or "")
        platform = str(self._platform() or "unknown")
        body = {"name": name[:NAME_MAX], "platform": platform[:PLATFORM_MAX]}
        auth_retried = False
        while True:
            ticket = self._fresh_ticket()
            device_id = str(getattr(ticket, "device_id", "") or "").strip() or str(
                getattr(self._tickets, "device_id", "") or ""
            ).strip()
            if not device_id:
                raise PairingError(
                    "缺少本机 device_id，无法登记设备", code="missing_device_id"
                )
            url = f"{http_base}/relay/devices/{quote(device_id, safe='')}"
            try:
                status, data = self._put(url, ticket.access_token, body, self._timeout)
            except Exception as exc:  # noqa: BLE001  网络/超时/ssl 一律按可重试网络错
                raise PairingError(
                    f"登记设备失败：{type(exc).__name__}: {exc}",
                    code="network_error",
                    retryable=True,
                ) from exc
            if not isinstance(data, dict):
                data = {}

            if status == 200:
                raw_retired = data.get("retired")
                if not isinstance(raw_retired, list):
                    raw_retired = []
                retired = tuple(
                    str(item) for item in raw_retired if isinstance(item, str) and item
                )
                registered_id = str(data.get("device_id") or device_id)
                log.info(
                    "设备已登记 device=%s name=%s platform=%s 退役同名旧设备=%d",
                    sanitize_for_log(registered_id, 64),
                    sanitize_for_log(name, NAME_MAX),
                    sanitize_for_log(platform, PLATFORM_MAX),
                    len(retired),
                )
                return {"device_id": registered_id, "retired": retired}

            if status in (401, 403):
                code = str(data.get("code") or ("unauthorized" if status == 401 else "forbidden"))
                if not auth_retried:
                    auth_retried = True
                    self._tickets.invalidate_access()
                    log.info("登记设备被 %s 拒绝，重新换票后重试一次", status)
                    continue
                raise PairingAuthError(
                    f"登记设备被拒：HTTP {status}（{code}）", status=status, code=code
                )

            raise PairingError(
                f"登记设备失败：HTTP {status}",
                status=status,
                code=str(data.get("code") or ""),
                retryable=status in _RETRYABLE_STATUS or status >= 500,
            )

    def _report_remote_enabled(self, enabled: bool) -> str:
        """带桌面票 PUT 开关；401/403 换票重试一次（与 ``_phone_request`` 同款）。

        额外兜底：若中继回 404 ``device_not_found``（本机在 ``relay_device`` 里没有行），
        先 :meth:`register_device` 再重试一次——这是「设备行缺失」唯一的自愈路径。
        只有 404 且带 ``device_not_found`` 才触发，老版本中继「路由不存在」的 404（无 code）
        不会误入，仍按原错误抛出。
        """
        http_base = self._http_base_or_raise()
        auth_retried = False
        register_retried = False
        while True:
            ticket = self._fresh_ticket()
            device_id = str(getattr(ticket, "device_id", "") or "").strip() or str(
                getattr(self._tickets, "device_id", "") or ""
            ).strip()
            if not device_id:
                raise PairingError(
                    "缺少本机 device_id，无法上报远程连接开关", code="missing_device_id"
                )
            url = f"{http_base}/relay/devices/{quote(device_id, safe='')}/remote-enabled"
            try:
                status, data = self._put(
                    url, ticket.access_token, {"remote_enabled": enabled}, self._timeout
                )
            except Exception as exc:  # noqa: BLE001  网络/超时/ssl 一律按可重试网络错
                raise PairingError(
                    f"上报远程连接开关失败：{type(exc).__name__}: {exc}",
                    code="network_error",
                    retryable=True,
                ) from exc
            if not isinstance(data, dict):
                data = {}

            if status == 200:
                echoed = data.get("remote_enabled")
                if isinstance(echoed, bool) and echoed != enabled:
                    log.warning(
                        "上报远程连接开关响应不一致：本地=%s 中继回显=%s", enabled, echoed
                    )
                return str(data.get("device_id") or device_id)

            if (
                status == 404
                and str(data.get("code") or "") == "device_not_found"
                and not register_retried
            ):
                # 本机还没登记过（v2 新设备 / 重建过 relay.json）：先登记再重试一次。
                register_retried = True
                log.info("上报远程连接开关被 404 device_not_found 拒绝：先登记本机再重试一次")
                self.register_device()
                continue

            if status in (401, 403):
                code = str(data.get("code") or ("unauthorized" if status == 401 else "forbidden"))
                if not auth_retried:
                    auth_retried = True
                    self._tickets.invalidate_access()
                    log.info("上报远程连接开关被 %s 拒绝，重新换票后重试一次", status)
                    continue
                raise PairingAuthError(
                    f"上报远程连接开关被拒：HTTP {status}（{code}）",
                    status=status,
                    code=code,
                )

            raise PairingError(
                f"上报远程连接开关失败：HTTP {status}",
                status=status,
                code=str(data.get("code") or ""),
                retryable=status in _RETRYABLE_STATUS or status >= 500,
            )
