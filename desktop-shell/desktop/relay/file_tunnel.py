"""M3 · 文件隧道桌面接收端（中继 ⇄ 桌面的 ``relay.http.*`` 帧）。

职责边界（中继 ``docs/client-protocol.md`` §10.7 的六条，逐条对应）：

1. 收 ``relay.http.req``：按 ``path`` 在本机打开文件（**路径合法性归桌面判**，
   中继只拒空值与 CR/LF/控制字符）；
2. 按 ``headers.range`` 决定 ``200`` / ``206`` / ``416``，回 ``relay.http.res{status, headers}``；
3. 按 credit 分块发 ``relay.http.res.body``：**每块 ≤ 256 KiB 原始字节**，**等 ack 再发下一块**；
4. 打不开 / 路径非法 / 无权限 → ``relay.http.err{code, message}``；
5. 收 ``relay.http.cancel`` → 立刻停手，丢弃该 ``sid`` 的全部状态；
6. 结束必发 ``res.body{last:true}``（**即使 body 为空**，否则中继只能等 60s 超时）。

线程模型（这是硬约束，不是风格）
--------------------------------
``RelayConnection`` 的读循环线程只做**非阻塞**的事：

* ``req`` → 起一个 daemon 线程跑这条流（``open``/``read``/等 ack 全在那个线程里）；
* ``ack`` / ``cancel`` → 只改内存状态 + ``Event.set()``，立刻返回。

读循环里绝不 ``open()/read()``：一次 10 MiB 下载会把整台设备的 turn 通道（同一根
WebSocket）一起卡死。每条流上限 :data:`_MAX_STREAMS` 个，desktop 只服务一个手机，够用。

信用窗口（``credit``）的记账口径
--------------------------------
``credit`` 是"**我允许你再发多少**"，不是"我已经发了多少"。中继在收到我们的
``res`` 头之后会发一帧 ``relay.http.ack{bytes: 262144}``（初始额度 = 中继的
``relay.tunnel.credit-window``），所以桌面侧 **credit 从 0 开始，只认 ack** ——
绝不能"假设初始 256 KiB"再收一次 ack，那会让窗口翻倍、中继判 ``credit_violated`` 关流。

路径安全
--------
白名单根来自 :func:`config.resolve_allowed_roots`（空 = 文件隧道整体禁用）。
判定用 ``os.path.realpath`` + ``os.path.commonpath``（**不是字符串 startswith**：
后者会把 ``/a/bc`` 当成 ``/a/b`` 的子路径）；realpath 会解析符号链接，
所以指向 ``/etc`` 的软链逃不出白名单。

工作区生成文件（虚拟路径 ``/__tb_workspace/``）
----------------------------------------------
聊天里生成的文件落盘在 ``<WORKSPACE_HOME>/data/user/workspaces/<ws_id>/outputs/...``，
不在桌面/文档等白名单目录里。手机端用虚拟路径

    /__tb_workspace/<workspace_id>/outputs/<relative_path>

（整条路径由客户端做一次百分号编码）访问它们。该前缀**不走可访问目录白名单**
（白名单为空时也可用），由 :func:`resolve_workspace_request` 映射到真实文件：
``workspace_id`` 必须形如 ``ws_[A-Za-z0-9_-]{1,64}``，相对路径必须以 ``outputs/``
开头且逐段校验（拒绝 ``.``/``..``/空段/反斜杠/冒号/控制字符/Windows 设备名/段尾
点或空格），最终 realpath 必须落在该工作区的 ``outputs`` 目录之内。授权仍走
``authorizer.allowed(actor)``（``remote.file``）。
"""
from __future__ import annotations

import base64
import binascii
import email.utils
import json
import logging
import mimetypes
import os
import queue
import re
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

from . import config as relay_config
from .tickets import RelayTicketManager, _no_proxy_opener

log = logging.getLogger("dt.relay.tunnel")

HTTP_NAMESPACE = "relay.http."
# 与中继 relay.tunnel.credit-window 默认值一致；单块上限压到 256 KiB 原始字节
# （base64 后约 341 KiB，加帧头仍远小于中继 1 MiB 的 max-frame-bytes）。
MAX_CHUNK_BYTES = 256 * 1024
# 响应头白名单（多一个都不要发；尤其不能出现 Authorization 或任何 x- 头）
RESPONSE_HEADER_WHITELIST = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
    "content-disposition",
)
LIST_CONTENT_TYPE = "application/vnd.thinkbuddy.dir+json; charset=utf-8"
LIST_FLAG = "__tb_list"
HIDDEN_FLAG = "__tb_hidden"
LIST_ENTRY_LIMIT = 2000
_SCAN_CAP = 20000            # 列目录时最多扫这么多条（防超大目录把内存吃穿）
REQUIRED_SCOPE = "remote.file"
# 工作区生成文件的虚拟路径前缀（协议约定，见模块 docstring「工作区生成文件」一节）：
#   /__tb_workspace/<workspace_id>/outputs/<relative_path>
WORKSPACE_PATH_PREFIX = "/__tb_workspace"
_WORKSPACE_PREFIX_SLASH = WORKSPACE_PATH_PREFIX + "/"
_WORKSPACE_ID_RE = re.compile(r"^ws_[A-Za-z0-9_-]{1,64}$")
_WORKSPACE_OUTPUTS_SEG = "outputs"
# Windows 保留设备名：``open("...\\outputs\\NUL")`` 会打开设备而不是文件，必须在进
# 文件系统前按段拒绝（含带扩展名的写法，如 ``nul.txt``）。
_WIN_DEVICE_RE = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE)
SCOPE_CACHE_TTL = 600.0      # 回落缓存 10 分钟过期
_MAX_STREAMS = 16            # 本机同时服务的流上限
_MAX_REQ_BODY_BYTES = 1024 * 1024
_CANCELLED_EARLY_MAX = 256   # 还没开流就收到 cancel 的 sid 记录上限
# 等 credit 的空闲上限：必须大于中继的 60s 隧道超时（否则正常慢链路会被误杀），
# 又要能在断流后把线程收回来（不能永远挂在 _wait_credit 里）。
STREAM_IDLE_TIMEOUT = 65.0
# req.body（v1 无上行，只校验后回 err）的有界执行器：读循环里不直接解码/不无限起线程
_BODY_WORKERS = 4
_BODY_QUEUE_MAX = 64

_RANGE_RE = re.compile(r"^\s*bytes\s*=\s*(.+)$", re.IGNORECASE)


class TunnelError(Exception):
    """带 ``relay.http.err`` 错误码的失败（附录 B 的码表）。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


# --------------------------------------------------------------------------- #
# 授权：actor.scopes 或回落 GET /relay/pairing 的 phoneId → scopes 缓存
# --------------------------------------------------------------------------- #
def fetch_pair_scopes(
    http_base: str, access_token: str, timeout: float
) -> dict[str, frozenset[str]]:
    """``GET {relay_http_base}/relay/pairing`` → ``{phone_id: frozenset(scopes)}``。

    桌面身份调用，返回本机全部有效配对（不含已吊销的）。
    """
    url = f"{http_base.rstrip('/')}/relay/pairing"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    opener = _no_proxy_opener()
    with opener.open(request, timeout=timeout) as response:
        status = int(response.status)
        raw = response.read(256 * 1024)
    if status != 200:
        raise RuntimeError(f"GET /relay/pairing HTTP {status}")
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    pairs = payload.get("pairs") if isinstance(payload, dict) else None
    mapping: dict[str, frozenset[str]] = {}
    if isinstance(pairs, list):
        for item in pairs:
            if not isinstance(item, dict):
                continue
            phone_id = str(item.get("phone_id") or "").strip()
            scopes = item.get("scopes")
            if not phone_id:
                continue
            if isinstance(scopes, (list, tuple, set)):
                mapping[phone_id] = frozenset(str(s) for s in scopes)
            else:
                mapping[phone_id] = frozenset()
    return mapping


class ScopeAuthorizer:
    """判断 ``actor`` 有没有 ``remote.file``。

    兼容两种 ``actor`` 形态：

    1. **带 ``scopes``**（中继 G1 合入后）→ 直接看 ``actor.scopes``；
    2. **只有 ``{account, role}``**（当前中继，见 ``TunnelFrames.Actor``）→ 回落到
       ``GET /relay/pairing`` 的 ``phoneId → scopes`` 缓存（10 分钟过期），用
       ``actor.phoneId`` 查；``phoneId`` 缺失时若缓存里**只有一条**配对就用那一条，
       多于一条则拒绝（宁可不给，也不要猜错人）。拉取失败一律按无权限处理（fail closed）。
    """

    def __init__(
        self,
        tickets: RelayTicketManager,
        *,
        http_base_provider: Callable[[], str] = relay_config.resolve_device_relay_http,
        fetch: Optional[
            Callable[[str, str, float], dict[str, frozenset[str]]]
        ] = None,
        clock: Callable[[], float] = time.time,
        ttl: float = SCOPE_CACHE_TTL,
        timeout: Optional[float] = None,
    ) -> None:
        self._tickets = tickets
        self._http_base = http_base_provider
        self._fetch = fetch or fetch_pair_scopes
        self._clock = clock
        self._ttl = ttl
        self._timeout = relay_config.TICKET_TIMEOUT if timeout is None else timeout
        self._lock = threading.Lock()
        self._cache: Optional[dict[str, frozenset[str]]] = None
        self._fetched_at = 0.0

    def invalidate(self) -> None:
        """配对变化 / 收到 4003 时调用：下次判定重新拉取。"""
        with self._lock:
            self._cache = None
            self._fetched_at = 0.0

    def allowed(self, actor: Any) -> bool:
        if not isinstance(actor, dict):
            return False
        scopes = actor.get("scopes")
        if isinstance(scopes, (list, tuple, set, frozenset)):
            return REQUIRED_SCOPE in {str(s) for s in scopes}
        pairs = self._pairs()
        if not pairs:
            return False
        key = str(actor.get("phoneId") or actor.get("phone_id") or "").strip()
        if key:
            granted = pairs.get(key)
            return bool(granted and REQUIRED_SCOPE in granted)
        if len(pairs) == 1:
            only = next(iter(pairs.values()))
            return REQUIRED_SCOPE in only
        # 没有 phoneId 且不止一台手机：不猜
        return False

    # -- 内部 -------------------------------------------------------------- #
    def _pairs(self) -> Optional[dict[str, frozenset[str]]]:
        now = self._clock()
        with self._lock:
            if self._cache is not None and (now - self._fetched_at) < self._ttl:
                return self._cache
        try:
            ticket = self._tickets.ensure_fresh()
            base = (self._http_base() or "").rstrip("/")
            if not base:
                return None
            mapping = self._fetch(base, ticket.access_token, self._timeout)
        except Exception as exc:  # noqa: BLE001  网络/换票/解析失败都按无权限处理
            log.warning("拉取配对列表失败（%s），本次文件请求按无权限处理", exc)
            return None
        with self._lock:
            self._cache = mapping
            self._fetched_at = now
        return mapping


# --------------------------------------------------------------------------- #
# 路径与 Range（纯函数，单测直接打）
# --------------------------------------------------------------------------- #
def split_list_query(path: str) -> tuple[str, bool, bool]:
    """拆出 ``?__tb_list=1[&__tb_hidden=1]``。

    返回 ``(裸路径, 是否列目录, 是否返回隐藏项)``。

    中继把 ``X-Relay-Path`` **原样**放进 ``frame.path``（不解码、不规范化），
    列目录又只能靠 path（中继的请求头白名单里只有 ``range``），所以查询串只能
    由桌面自己拆。查询串里没有这两个参数时**整个字符串都当路径**（不吞字符）。
    """
    if not path:
        return "", False, False
    base, sep, query = path.partition("?")
    if not sep:
        return path, False, False
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    # 只有 __tb_hidden 而没有 __tb_list 时不能把 query 剥掉：那是一个普通文件名，
    # 剥掉会把请求指向另一个路径（或错误地当成目录请求）。
    if LIST_FLAG not in params:
        return path, False, False

    def _truthy(values: list[str]) -> bool:
        return any(str(v).strip().lower() not in ("", "0", "false", "no") for v in values)

    listed = _truthy(params.get(LIST_FLAG, []))
    hidden = listed and _truthy(params.get(HIDDEN_FLAG, []))
    return base, listed, hidden


_WIN_DRIVE_FORM_RE = re.compile(r"^/[A-Za-z]:(?:/|$)")


def normalize_relay_path(target: str) -> str:
    """把中继转发的 ``X-Relay-Path`` 转成桌面本地可用的绝对路径。

    中继要求路径必须以 ``/`` 开头、不得含反斜杠、空格必须编码成 ``%20``
    （见 ``RelayPathHeader``），所以 Windows 绝对路径到达时是 ``/C:/dir/file``
    这种形态（``C:`` 前多一个 ``/``，分隔符是 ``/``）。这里做两件还原：

    * 百分号解码（协议约定「客户端负责 URL 编码，桌面负责路径合法性」）；
    * Windows 下去掉盘符路径前导的 ``/``（``/C:/dir`` → ``C:/dir``）。

    还原结果仍必须过 :func:`resolve_within_roots` 的白名单校验（realpath +
    commonpath），解码出 ``..`` 也逃不出白名单。
    """
    try:
        decoded = urllib.parse.unquote(target, errors="replace")
    except Exception:  # noqa: BLE001
        decoded = target
    if os.name == "nt" and _WIN_DRIVE_FORM_RE.match(decoded):
        decoded = decoded[1:]
    return decoded


def resolve_within_roots(target: str, roots: list[str]) -> str:
    """把 ``target`` 解析成 realpath；不在任一白名单根下 → ``path_not_allowed``。"""
    if not target or not target.strip():
        raise TunnelError("path_not_allowed", "path_not_allowed: 空路径")
    target = normalize_relay_path(target)
    if any(ord(ch) < 0x20 for ch in target):
        raise TunnelError("path_not_allowed", "path_not_allowed: 路径含控制字符")
    if not roots:
        # 空白名单 = 文件隧道整体禁用，绝不回落到用户目录
        raise TunnelError("path_not_allowed", "path_not_allowed: 未配置可访问目录")
    if not os.path.isabs(target):
        raise TunnelError("path_not_allowed", "path_not_allowed: 只接受绝对路径")
    try:
        real = os.path.realpath(target)
    except (OSError, ValueError):
        raise TunnelError("path_not_allowed", "path_not_allowed: 路径无法解析")
    for root in roots:
        try:
            real_root = os.path.realpath(root)
            if not os.path.isabs(real_root):
                continue
            common = os.path.commonpath([real, real_root])
        except (OSError, ValueError):
            # 不同盘符（Windows）或一边是相对路径 → commonpath 抛 ValueError，跳过这个根
            continue
        if os.path.normcase(common) == os.path.normcase(real_root):
            return real
    raise TunnelError("path_not_allowed", "path_not_allowed: 不在可访问目录内")


# --------------------------------------------------------------------------- #
# 工作区生成文件：虚拟路径 /__tb_workspace/<workspace_id>/outputs/<relative_path>
# --------------------------------------------------------------------------- #
def _decode_relay_target(target: str) -> str:
    """对 ``target`` 做**且只做一次**百分号解码（UTF-8，非法序列替换为 U+FFFD）。

    虚拟路径与普通路径共用客户端「整体百分号编码」的约定；统一在这里解一次，
    避免调用方先解码后函数内再解一次造成双重解码（``%252e%252e`` 之类的绕过）。
    """
    try:
        return urllib.parse.unquote(str(target or ""), errors="replace")
    except Exception:  # noqa: BLE001
        return str(target or "")


def is_workspace_virtual_path(target: str) -> bool:
    """``target``（未解码的原始形态，已去掉查询串）是否属于工作区虚拟路径命名空间。

    只认精确前缀 ``/__tb_workspace``（大小写敏感）：既匹配裸前缀本身，也匹配
    ``/__tb_workspace/...``；``/__tb_workspace_evil/...`` 不算。
    """
    decoded = _decode_relay_target(target)
    return decoded == WORKSPACE_PATH_PREFIX or decoded.startswith(_WORKSPACE_PREFIX_SLASH)


def default_workspaces_root() -> str:
    """默认工作区根目录：``<WORKSPACE_HOME>/data/user/workspaces``。

    与后端 ``PathService`` / ``WorkspaceCatalogMixin._managed_root`` 的默认布局一致
    （桌面 bash 用 ``--home <WORKSPACE_HOME>`` 启动后端）。延迟 import ``runtime``
    避免 relay 包与启动模块之间出现循环导入，也保证读取的是最终生效的
    ``WORKSPACE_HOME``（尊重 ``DEEPTUTOR_DESKTOP_HOME``）。
    """
    from .. import runtime as rt

    return os.path.join(str(rt.WORKSPACE_HOME), "data", "user", "workspaces")


def _is_within(path: str, parent: str) -> bool:
    """``path`` 是否等于或位于 ``parent`` 之内（normcase + commonpath，非字符串前缀）。"""
    try:
        common = os.path.commonpath([path, parent])
    except ValueError:
        # 不同盘符（Windows）等 → commonpath 抛 ValueError
        return False
    return os.path.normcase(common) == os.path.normcase(parent)


def _workspace_rel_segments(rel: str) -> list[str]:
    """校验并切分工作区相对路径（已解码）；任何不合规都抛 ``path_not_allowed``。"""
    if not rel.startswith(_WORKSPACE_OUTPUTS_SEG + "/"):
        raise TunnelError(
            "path_not_allowed", "path_not_allowed: 只允许访问工作区 outputs 下的文件"
        )
    if "\\" in rel or ":" in rel:
        raise TunnelError("path_not_allowed", "path_not_allowed: 非法工作区相对路径")
    segments = rel.split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise TunnelError("path_not_allowed", "path_not_allowed: 非法工作区相对路径")
        # Windows 会吞掉路径段末尾的点/空格（".. " → ".."、"..." → ""），而
        # os.path.realpath 对不存在的路径只做词法归一（不经过 Win32 规范化），
        # 词法上合法的 ".. " 会在随后 os.stat/open 时被系统当成 ".." 逃出 outputs。
        if seg.endswith(".") or seg.endswith(" "):
            raise TunnelError("path_not_allowed", "path_not_allowed: 非法工作区相对路径")
        # 设备名（CON/NUL/COM1…，含 CON.txt 这种带扩展名写法）不是普通文件
        if _WIN_DEVICE_RE.match(seg.split(".", 1)[0].rstrip(" ")):
            raise TunnelError("path_not_allowed", "path_not_allowed: 非法工作区相对路径")
    return segments


def resolve_workspace_request(target: str, workspaces_root: str) -> str:
    """把虚拟路径 ``/__tb_workspace/<workspace_id>/outputs/<rel>`` 解析成真实文件路径。

    ``target`` 是**未解码**的原始形态（与 :func:`split_list_query` 拆出的第一段一致，
    可带 ``%XX`` 编码）；函数内部只做一次百分号解码，然后：

    * 要求解码后以 ``/__tb_workspace/`` 开头；
    * ``workspace_id`` 必须匹配 ``^ws_[A-Za-z0-9_-]{1,64}$``；
    * 相对路径必须以 ``outputs/`` 开头（精确小写）并逐段校验（见
      :func:`_workspace_rel_segments`）；
    * ``workspace_dir = realpath(<workspaces_root>/<ws_id>)`` 必须真在
      ``realpath(workspaces_root)`` 之内且目录名仍是 ``workspace_id``（防软链/junction
      把工作区别名到别的工作区或根外）；``outputs_dir = realpath(<workspace_dir>/outputs)``
      必须在 ``workspace_dir`` 之内；最终 ``realpath`` 必须位于 ``outputs_dir`` 内
      （防 outputs 内的软链逃逸）。

    只解析不碰文件是否存在：文件不存在留给 ``_serve_file`` 的 ``os.stat`` →
    ``path_not_found``；目录列表不存在留给 ``_serve_listing``。任何校验失败统一
    ``TunnelError("path_not_allowed", ...)``，message 不含任何本机绝对路径。
    """
    decoded = _decode_relay_target(target)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
        raise TunnelError("path_not_allowed", "path_not_allowed: 路径含控制字符")
    if not decoded.startswith(_WORKSPACE_PREFIX_SLASH):
        raise TunnelError("path_not_allowed", "path_not_allowed: 非法工作区虚拟路径")
    rest = decoded[len(_WORKSPACE_PREFIX_SLASH):]
    workspace_id, sep, rel = rest.partition("/")
    if not sep or not rel:
        raise TunnelError("path_not_allowed", "path_not_allowed: 缺少工作区相对路径")
    if not _WORKSPACE_ID_RE.match(workspace_id):
        raise TunnelError("path_not_allowed", "path_not_allowed: 非法工作区 ID")
    segments = _workspace_rel_segments(rel)

    if not isinstance(workspaces_root, str) or not workspaces_root.strip():
        raise TunnelError("path_not_allowed", "path_not_allowed: 工作区目录不可用")
    try:
        if not os.path.isabs(workspaces_root):
            raise TunnelError("path_not_allowed", "path_not_allowed: 工作区目录不可用")
        root_real = os.path.realpath(workspaces_root)
        if not os.path.isdir(root_real):
            raise TunnelError("path_not_allowed", "path_not_allowed: 工作区目录不可用")
        workspace_dir = os.path.realpath(os.path.join(root_real, workspace_id))
        outputs_dir = os.path.realpath(os.path.join(workspace_dir, _WORKSPACE_OUTPUTS_SEG))
        real = os.path.realpath(os.path.join(workspace_dir, *segments))
    except TunnelError:
        raise
    except (OSError, ValueError):
        raise TunnelError("path_not_allowed", "path_not_allowed: 路径无法解析")

    # 工作区目录必须就是 root_real 下同名的那一个（拒绝 ws_xxx 软链到根外/别的工作区）
    if (
        os.path.normcase(os.path.basename(workspace_dir)) != os.path.normcase(workspace_id)
        or os.path.normcase(workspace_dir) == os.path.normcase(root_real)
        or not _is_within(workspace_dir, root_real)
    ):
        raise TunnelError("path_not_allowed", "path_not_allowed: 不在可访问目录内")
    if (
        not _is_within(outputs_dir, workspace_dir)
        or os.path.normcase(outputs_dir) == os.path.normcase(workspace_dir)
    ):
        raise TunnelError("path_not_allowed", "path_not_allowed: 不在可访问目录内")
    if not _is_within(real, outputs_dir):
        raise TunnelError("path_not_allowed", "path_not_allowed: 不在可访问目录内")
    return real


def parse_range(header: Optional[str], size: int) -> tuple[str, int, int]:
    """解析单区间 ``Range``（闭区间）。

    返回：

    * ``("full", 0, size)`` —— 没有/不合法/多区间（按 RFC 7233 忽略 Range，回整份）；
    * ``("partial", start, end)`` —— ``end`` 已截到 ``size - 1``；
    * ``("unsatisfiable", 0, 0)`` —— 越界，调用方回 ``416`` + ``content-range: bytes */<total>``。
    """
    if not header:
        return "full", 0, size
    match = _RANGE_RE.match(str(header))
    if not match:
        return "full", 0, size
    spec = match.group(1).strip()
    if "," in spec or "-" not in spec:
        return "full", 0, size
    first, _, last = spec.partition("-")
    first, last = first.strip(), last.strip()
    try:
        if first == "":
            if last == "":
                return "full", 0, size
            suffix = int(last)
            if suffix <= 0 or size <= 0:
                return "unsatisfiable", 0, 0
            start = max(0, size - suffix)
            return "partial", start, size - 1
        start = int(first)
        if start < 0 or size <= 0 or start >= size:
            return "unsatisfiable", 0, 0
        if last == "":
            end = size - 1
        else:
            end = int(last)
            if end < start:
                return "full", 0, size   # last < first：语法无效 → 忽略 Range
            end = min(end, size - 1)
        return "partial", start, end
    except ValueError:
        return "full", 0, size


def build_directory_listing(
    real_path: str, *, include_hidden: bool, limit: int = LIST_ENTRY_LIMIT
) -> tuple[bytes, int, bool]:
    """列目录 → ``(json bytes, 扫描到的条目数, 是否截断)``。

    * ``type`` 只能是 ``file`` / ``dir``；``size`` 目录为 0；``mtime`` 是 epoch 秒；
    * 排序：**目录在前，各自按名字升序**；
    * 以 ``.`` 开头的条目默认不返回，``include_hidden`` 才返回；
    * 超过 ``limit`` 条截断并置 ``truncated: true``。
    """
    entries: list[dict[str, Any]] = []
    truncated = False
    scanned = 0
    with os.scandir(real_path) as it:
        for entry in it:
            name = entry.name
            if not include_hidden and name.startswith("."):
                continue
            scanned += 1
            if scanned > _SCAN_CAP:
                truncated = True
                break
            try:
                st = entry.stat(follow_symlinks=True)
            except OSError:
                continue  # 悬空软链 / 权限不足：列出来也点不开，跳过
            is_dir = stat.S_ISDIR(st.st_mode)
            entries.append(
                {
                    "name": name,
                    "type": "dir" if is_dir else "file",
                    "size": 0 if is_dir else int(st.st_size),
                    "mtime": int(st.st_mtime),
                }
            )
    entries.sort(key=lambda e: (0 if e["type"] == "dir" else 1, e["name"]))
    total = len(entries)
    if len(entries) > limit:
        entries = entries[:limit]
        truncated = True
    payload = {"path": real_path, "truncated": truncated, "entries": entries}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), total, truncated


def _clean_headers(headers: dict[str, Any]) -> dict[str, str]:
    """只放行响应头白名单（小写键），其余一律丢弃；值里带控制字符的整条拒绝。"""
    out: dict[str, str] = {}
    for key, value in (headers or {}).items():
        name = str(key).lower()
        if name not in RESPONSE_HEADER_WHITELIST or value is None:
            continue
        text = str(value)
        # CR/LF/NUL 及其它 C0/DEL：响应头注入（HTTP 响应被中继原样 set 到手机响应里）
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
            log.debug("文件隧道：响应头 %s 含控制字符，已拒绝", name)
            continue
        out[name] = text
    return out


class _Stream:
    """一条 ``sid`` 的运行态（credit / 取消标志 / 发送线程 / 打开的文件句柄）。"""

    __slots__ = (
        "sid",
        "credit",
        "wake",
        "cancelled",
        "done",
        "thread",
        "sent",
        "seq",
        "method",
        "handle",
    )

    def __init__(self, sid: str, method: str) -> None:
        self.sid = sid
        self.method = method
        self.credit = 0
        self.wake = threading.Event()
        self.cancelled = False
        self.done = False
        self.thread: Optional[threading.Thread] = None
        self.sent = 0
        self.seq = 0
        # 当前正在读的文件句柄（abort_streams 要能立刻关掉它，释放 Windows 文件锁）
        self.handle: Any = None


# --------------------------------------------------------------------------- #
# FileTunnel
# --------------------------------------------------------------------------- #
class FileTunnel:
    """``relay.http.*`` 帧的桌面处理端。``handle_frame`` 供读循环线程调用（非阻塞）。"""

    def __init__(
        self,
        *,
        send_to_relay: Callable[[str], bool],
        tickets: RelayTicketManager,
        roots_provider: Optional[Callable[[], list[str]]] = None,
        workspaces_root_provider: Optional[Callable[[], str]] = None,
        http_base_provider: Optional[Callable[[], str]] = None,
        stop_event: Optional[threading.Event] = None,
        authorizer: Optional[ScopeAuthorizer] = None,
        chunk_size: int = MAX_CHUNK_BYTES,
        clock: Callable[[], float] = time.time,
        idle_timeout: Optional[float] = None,
    ) -> None:
        self._send = send_to_relay
        self._tickets = tickets
        self._roots_provider = roots_provider or relay_config.resolve_allowed_roots
        # 工作区生成文件的根（<WORKSPACE_HOME>/data/user/workspaces）；每次请求现取，
        # 测试可注入临时目录。与可访问目录白名单相互独立。
        self._workspaces_root_provider = (
            workspaces_root_provider or default_workspaces_root
        )
        self._http_base = http_base_provider or relay_config.resolve_device_relay_http
        # 自己的停止事件由 stop() 控制；外部传进来的 stop_event 只监听、永不 set
        # （worker 的 _stop 是共享的，旧实现 stop() 会把它一起 set 掉，污染重连/重启判断）。
        self._stop = threading.Event()
        self._watch_stop = stop_event
        # 硬上限：单块 ≤ 256 KiB（中继按 credit 记账，块大了会 credit_violated）
        self._chunk = max(1, min(int(chunk_size), MAX_CHUNK_BYTES))
        self._clock = clock
        self._idle_timeout = (
            STREAM_IDLE_TIMEOUT if idle_timeout is None else float(idle_timeout)
        )
        self.authorizer = authorizer or ScopeAuthorizer(
            tickets, http_base_provider=lambda: self._http_base()
        )
        self._lock = threading.Lock()
        self._streams: dict[str, _Stream] = {}
        self._cancelled_early: set[str] = set()
        # abort_streams 清掉 _streams 后，线程对象留一份给 stop() 做有界 join
        self._aborted_threads: list[threading.Thread] = []
        self._body_queue: "queue.Queue[tuple[str, dict]]" = queue.Queue(
            maxsize=_BODY_QUEUE_MAX
        )
        self._body_workers_started = False
        self._log_roots()

    # -- 生命周期 ---------------------------------------------------------- #
    def _log_roots(self) -> None:
        try:
            roots = list(self._roots_provider() or [])
        except Exception:  # noqa: BLE001
            roots = []
        if not roots:
            log.info(
                "文件隧道：未配置可访问目录（%s 或 relay_config.json 的 allowed_roots）"
                "——文件隧道整体禁用",
                relay_config.ROOTS_ENV,
            )
            self._log_workspace_prefix()
            return
        resolved: list[str] = []
        for root in roots:
            try:
                resolved.append(os.path.realpath(root))
            except (OSError, ValueError):
                resolved.append(str(root))
        log.info("文件隧道可访问目录 %d 个：%s", len(roots), " | ".join(resolved))
        self._log_workspace_prefix()

    @staticmethod
    def _log_workspace_prefix() -> None:
        """启动日志：说明工作区生成文件的虚拟路径（不触碰文件系统、不打印绝对路径）。"""
        log.info(
            "文件隧道：工作区生成文件虚拟路径 %s/<workspace_id>/outputs/... 可用"
            "（仅限工作区 outputs 目录，不受可访问目录白名单影响）",
            WORKSPACE_PATH_PREFIX,
        )

    def _workspaces_root(self) -> str:
        """取当前工作区根目录；读取失败/异常一律返回空串（由解析函数判为不可用）。"""
        try:
            value = self._workspaces_root_provider()
        except Exception as exc:  # noqa: BLE001  配置读取失败不许把流线程带走
            log.warning("文件隧道：读取工作区根目录失败（%s）", type(exc).__name__)
            return ""
        return value if isinstance(value, str) else ("" if value is None else str(value))

    def invalidate_auth(self) -> None:
        """配对变化 / 收到 4003：清掉 scopes 回落缓存。"""
        try:
            self.authorizer.invalidate()
        except Exception:  # noqa: BLE001
            log.debug("清 scopes 缓存失败（忽略）", exc_info=True)

    def _stopping(self) -> bool:
        if self._stop.is_set():
            return True
        watch = self._watch_stop
        return watch is not None and watch.is_set()

    @staticmethod
    def _close_handle(stream: _Stream) -> None:
        handle, stream.handle = stream.handle, None
        if handle is not None:
            try:
                handle.close()
            except Exception:  # noqa: BLE001  关句柄失败不影响收尾
                pass

    def abort_streams(self, reason: str = "") -> None:
        """中止全部在途流但不停止隧道本身（连接断开/重连前调用）。

        标 cancelled、唤醒等 credit 的线程、立刻清空 ``_streams``（释放槽位）、
        关闭已打开的文件句柄；**不** set 停止事件，同一对象仍可在下次连接继续用。
        """
        with self._lock:
            streams = list(self._streams.values())
            self._streams.clear()
            for stream in streams:
                stream.cancelled = True
                stream.wake.set()
                if stream.thread is not None:
                    self._aborted_threads.append(stream.thread)
        for stream in streams:
            self._close_handle(stream)
        if streams:
            log.info(
                "文件隧道：中止 %d 条在途流 reason=%s（槽位已释放）", len(streams), reason or "-"
            )

    def stop(self, timeout: float = 2.0) -> None:
        """停止全部在途流（退出 / stop_worker 时调用）。"""
        self._stop.set()
        with self._lock:
            streams = list(self._streams.values())
            for stream in streams:
                stream.cancelled = True
                stream.wake.set()
            self._streams.clear()
            threads = [s.thread for s in streams if s.thread is not None]
            threads.extend(self._aborted_threads)
            self._aborted_threads.clear()
        for stream in streams:
            self._close_handle(stream)
        deadline = time.monotonic() + timeout
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    # -- 帧入口（读循环线程调用，必须立刻返回） ---------------------------- #
    def handle_frame(self, payload: dict) -> bool:
        """处理 ``relay.http.*`` 帧。返回 True 表示已认领（调用方不要再当业务帧透传）。"""
        frame_type = str(payload.get("type") or "")
        if not frame_type.startswith(HTTP_NAMESPACE):
            return False
        sid = str(payload.get("sid") or "")
        if frame_type == "relay.http.req":
            self._on_request(payload)
        elif frame_type == "relay.http.ack":
            self._on_ack(sid, payload)
        elif frame_type == "relay.http.cancel":
            self._on_cancel(sid, str(payload.get("reason") or ""))
        elif frame_type == "relay.http.req.body":
            # v1 无上行：base64 校验也放到有界执行器里做，别在读循环里解码 341 KiB，
            # 也不为每一帧无限起线程
            self._submit_request_body(sid, payload)
        else:
            log.debug("文件隧道：忽略未识别的帧 %s", frame_type)
        return True

    def _on_request(self, payload: dict) -> None:
        sid = str(payload.get("sid") or "")
        if not sid:
            log.warning("文件隧道：req 缺 sid，已忽略")
            return
        method = str(payload.get("method") or "").upper()
        with self._lock:
            if sid in self._streams:
                log.warning("文件隧道：sid=%s 重复 req，已忽略", sid)
                return
            if len(self._streams) >= _MAX_STREAMS:
                log.warning("文件隧道：并发流已达上限 %d，拒绝 sid=%s", _MAX_STREAMS, sid)
                thread = None
                send_err = True
            else:
                stream = _Stream(sid, method)
                self._streams[sid] = stream
                thread = threading.Thread(
                    target=self._serve_stream,
                    args=(stream, payload),
                    daemon=True,
                    name="dt-tunnel-%s" % sid[:8],
                )
                stream.thread = thread
                send_err = False
        if send_err:
            self._send_err(sid, "internal_error", "too_many_streams")
            return
        thread.start()

    def _on_ack(self, sid: str, payload: dict) -> None:
        try:
            n = int(payload.get("bytes") or 0)
        except (TypeError, ValueError):
            n = 0
        with self._lock:
            stream = self._streams.get(sid)
            if stream is None:
                # 流刚关时的在途 ack 是正常竞态，不报警
                log.debug("文件隧道：ack 对应流已结束 sid=%s bytes=%s", sid, n)
                return
            if n > 0:
                stream.credit += n
            stream.wake.set()

    def _on_cancel(self, sid: str, reason: str) -> None:
        with self._lock:
            stream = self._streams.get(sid)
            if stream is None:
                if len(self._cancelled_early) < _CANCELLED_EARLY_MAX:
                    self._cancelled_early.add(sid)
                log.info(
                    "文件隧道：cancel sid=%s reason=%s（流尚未开始，记下跳过）", sid, reason
                )
                return
            stream.cancelled = True
            stream.wake.set()
        log.info("文件隧道：收到取消 sid=%s reason=%s —— 立即停止读文件", sid, reason)

    def _submit_request_body(self, sid: str, payload: dict) -> None:
        with self._lock:
            if not self._body_workers_started:
                for idx in range(_BODY_WORKERS):
                    threading.Thread(
                        target=self._body_worker,
                        daemon=True,
                        name=f"dt-tunnel-reqbody-{idx}",
                    ).start()
                self._body_workers_started = True
        try:
            self._body_queue.put_nowait((sid, payload))
        except queue.Full:
            log.warning("文件隧道：req.body 队列已满，丢弃 sid=%s", sid)

    def _body_worker(self) -> None:
        while True:
            sid, payload = self._body_queue.get()
            try:
                self._on_request_body(sid, payload)
            except Exception:  # noqa: BLE001  worker 线程不许死
                log.exception("文件隧道：处理 req.body 异常 sid=%s", sid)

    def _on_request_body(self, sid: str, payload: dict) -> None:
        """v1 明确不做上行：校验 ``bytes`` 自洽后一律回 err（不落盘）。"""
        data_b64 = payload.get("data")
        try:
            raw = base64.b64decode(str(data_b64 or ""), validate=True)
        except (binascii.Error, ValueError):
            self._send_err(sid, "body_length_mismatch", "req.body 的 data 不是合法 base64")
            return
        try:
            declared = int(payload.get("bytes"))
        except (TypeError, ValueError):
            declared = -1
        if declared != len(raw):
            self._send_err(
                sid,
                "body_length_mismatch",
                f"声明 {declared} 字节，实际解码 {len(raw)} 字节",
            )
            return
        if len(raw) > _MAX_REQ_BODY_BYTES:
            self._send_err(sid, "internal_error", "req_body_too_large")
            return
        # 字节自洽但 v1 没有上行通道：明确报错让中继关流，绝不能假装收下了
        self._send_err(sid, "internal_error", "uploads_not_supported")
        with self._lock:
            self._cancelled_early.discard(sid)

    # -- 单条流的线程体 ---------------------------------------------------- #
    def _serve_stream(self, stream: _Stream, req: dict) -> None:
        try:
            self._serve(stream, req)
        except TunnelError as exc:
            self._send_err(stream.sid, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001  绝不让流线程把异常抛给无人区
            log.exception("文件隧道：处理流异常 sid=%s", stream.sid)
            # 附录 B：internal_error 的 message 只放异常类型名，不放绝对路径与堆栈
            self._send_err(stream.sid, "internal_error", type(exc).__name__)
        finally:
            # 所有退出路径（正常结束 / 取消 / 发送失败 / 超时 / 异常）都在这里收尾：
            # 关句柄 + 从 _streams 移除（释放槽位），保证不会泄漏线程与文件锁
            self._cleanup_stream(stream)

    def _cleanup_stream(self, stream: _Stream) -> None:
        self._close_handle(stream)
        with self._lock:
            stream.done = True
            if self._streams.get(stream.sid) is stream:
                self._streams.pop(stream.sid, None)
        stream.wake.set()

    def _serve(self, stream: _Stream, req: dict) -> None:
        sid = stream.sid
        with self._lock:
            cancelled_early = sid in self._cancelled_early
            self._cancelled_early.discard(sid)
        if cancelled_early:
            log.info("文件隧道：sid=%s 开始前已被取消，直接放弃", sid)
            return

        method = str(req.get("method") or "").upper()
        if method not in ("GET", "HEAD"):
            raise TunnelError("internal_error", "method_not_allowed")
        headers = req.get("headers") if isinstance(req.get("headers"), dict) else {}
        raw_path = str(req.get("path") or "")

        if not self.authorizer.allowed(req.get("actor")):
            log.warning("文件隧道：拒绝 —— actor 无 %s 授权 sid=%s", REQUIRED_SCOPE, sid)
            raise TunnelError("path_not_allowed", "path_not_allowed: 无 remote.file 授权")

        target, is_list, include_hidden = split_list_query(raw_path)
        if is_workspace_virtual_path(target):
            # 工作区生成文件：虚拟前缀不走 allowed_roots 白名单（白名单为空也可用），
            # 只允许 <workspaces_root>/<ws_id>/outputs/...；边界校验在解析函数里。
            real = resolve_workspace_request(target, self._workspaces_root())
        else:
            roots = list(self._roots_provider() or [])
            real = resolve_within_roots(target, roots)

        if is_list:
            self._serve_listing(stream, real, include_hidden, method)
            return
        self._serve_file(stream, real, method, headers)

    def _serve_listing(
        self, stream: _Stream, real: str, include_hidden: bool, method: str = "GET"
    ) -> None:
        if not os.path.exists(real):
            raise TunnelError("path_not_found", "path_not_found")
        if not os.path.isdir(real):
            raise TunnelError("path_not_a_directory", "path_not_a_directory")
        data, total, truncated = build_directory_listing(real, include_hidden=include_hidden)
        log.info(
            "文件隧道：sid=%s 列目录 %s（%d 条%s）",
            stream.sid,
            real,
            total,
            "，已截断" if truncated else "",
        )
        if not self._send_head(
            stream,
            200,
            {"content-type": LIST_CONTENT_TYPE, "content-length": str(len(data))},
        ):
            return
        if method.upper() == "HEAD":
            # 与文件 HEAD 一致：头 + 零字节 last:true，目录项只在 GET 时给
            self._send_last_empty(stream)
            return
        self._pump_bytes(stream, data)

    def _serve_file(
        self, stream: _Stream, real: str, method: str, headers: dict
    ) -> None:
        sid = stream.sid
        try:
            st = os.stat(real)
        except FileNotFoundError:
            raise TunnelError("path_not_found", "path_not_found")
        except PermissionError:
            raise TunnelError("path_not_allowed", "path_not_allowed: 无权限读取")
        except OSError as exc:
            raise TunnelError("internal_error", type(exc).__name__)
        if not stat.S_ISREG(st.st_mode):
            # 目录被当文件读 / 管道 / 设备文件 —— 一律拒绝（否则 read() 会永久阻塞）
            raise TunnelError("not_a_file", "not_a_file")

        size = int(st.st_size)
        if method == "HEAD":
            # HEAD 与 GET 同一条流：200 + 头（content-length）→ 立刻空 body last:true
            if self._send_head(stream, 200, self._file_headers(real, size, st)):
                self._send_last_empty(stream)
            return

        range_header = ""
        for key, value in headers.items():
            if str(key).lower() == "range":
                range_header = str(value or "")
                break

        kind, start, end = parse_range(range_header, size)
        if kind == "unsatisfiable":
            if self._send_head(
                stream,
                416,
                {"content-range": f"bytes */{size}", "content-length": "0"},
            ):
                self._send_last_empty(stream)
            return

        if kind == "partial":
            length = end - start + 1
            resp_headers = self._file_headers(real, length, st)
            resp_headers["content-range"] = f"bytes {start}-{end}/{size}"
            status = 206
        else:
            start = 0
            length = size
            resp_headers = self._file_headers(real, length, st)
            status = 200

        try:
            handle = open(real, "rb")
        except FileNotFoundError:
            raise TunnelError("path_not_found", "path_not_found")
        except PermissionError:
            raise TunnelError("path_not_allowed", "path_not_allowed: 无权限读取")
        except OSError as exc:
            raise TunnelError("internal_error", type(exc).__name__)

        # 句柄挂在 stream 上：abort_streams / _serve_stream 的 finally 都能关掉它
        stream.handle = handle
        if not self._send_head(stream, status, resp_headers):
            # 头帧没发出去：不再泵 body（credit 从 0 起，泵了也只会等不到 ack 而挂死）
            log.info("文件隧道：sid=%s 响应头发送失败，中止该流", sid)
            return
        log.info(
            "文件隧道：sid=%s 发送文件 %s（%d 字节，offset=%d，status=%d）",
            sid,
            os.path.basename(real),
            length,
            start,
            status,
        )
        self._pump_file(stream, handle, start, length)

    # -- 发送侧 ------------------------------------------------------------ #
    def _send_head(self, stream: _Stream, status: int, headers: dict[str, Any]) -> bool:
        stream.seq = 1
        return self._send_json(
            {
                "type": "relay.http.res",
                "sid": stream.sid,
                "seq": 1,
                "status": int(status),
                "headers": _clean_headers(headers),
            }
        )

    def _pump_file(self, stream: _Stream, handle, offset: int, length: int) -> None:
        """从 ``offset`` 起读 ``length`` 字节，按 credit 分块发完（最后一块带 ``last:true``）。"""
        if length <= 0:
            self._send_last_empty(stream)
            return
        try:
            handle.seek(offset)
        except (OSError, ValueError) as exc:
            if not stream.cancelled:
                self._send_err(stream.sid, "internal_error", type(exc).__name__)
            return
        remaining = length
        while remaining > 0:
            if not self._wait_credit(stream, remaining):
                return
            with self._lock:
                grant = stream.credit
                take = min(grant, remaining, self._chunk)
                take = max(0, take)
                stream.credit -= take
            if take <= 0:
                continue
            try:
                chunk = handle.read(take)
            except (OSError, ValueError) as exc:
                if stream.cancelled:
                    return  # abort_streams 关掉了句柄：安静退出
                log.warning("文件隧道：sid=%s 读文件失败（%s）", stream.sid, type(exc).__name__)
                self._send_err(stream.sid, "internal_error", type(exc).__name__)
                return
            if not chunk:
                # 文件在读完之前被截短：明确报错，不能发 last:true 让手机以为下载完了
                log.warning(
                    "文件隧道：sid=%s 文件提前结束，剩余 %d 字节未发出", stream.sid, remaining
                )
                self._send_err(stream.sid, "internal_error", "file_shrunk")
                return
            if len(chunk) < take:
                # 只按实际读到的字节记 credit（多扣的还回去，否则窗口慢慢漏光）
                with self._lock:
                    stream.credit += take - len(chunk)
            remaining -= len(chunk)
            if not self._send_chunk(stream, chunk, last=(remaining == 0), remaining_after=remaining):
                return

    def _pump_bytes(self, stream: _Stream, data: bytes) -> None:
        """把一段内存里的字节按 credit 分块发完（列目录结果走这条）。"""
        if not data:
            self._send_last_empty(stream)
            return
        remaining = len(data)
        pos = 0
        while remaining > 0:
            if not self._wait_credit(stream, remaining):
                return
            with self._lock:
                take = max(0, min(stream.credit, remaining, self._chunk))
                stream.credit -= take
            if take <= 0:
                continue
            chunk = data[pos : pos + take]
            pos += len(chunk)
            remaining -= len(chunk)
            if not self._send_chunk(stream, chunk, last=(remaining == 0), remaining_after=remaining):
                return

    def _wait_credit(self, stream: _Stream, remaining: int) -> bool:
        """等到 credit > 0 才返回 True；被取消/停止/空闲超时返回 False。

        这就是"发 256 KiB → 等 ack → 再发"的那个「等」：日志里会看到一条
        「暂停发送，等待 relay.http.ack」。最多等 ``STREAM_IDLE_TIMEOUT``（默认 65s，
        必须大于中继 60s 隧道超时），超时后返回 False 让调用方走清理，不能永久挂起。
        """
        logged_wait = False
        wait_started = time.monotonic()
        while True:
            if self._stopping():
                log.info("文件隧道：收到停止信号，终止 sid=%s（已发 %d 字节）", stream.sid, stream.sent)
                return False
            with self._lock:
                if stream.cancelled:
                    log.info(
                        "文件隧道：sid=%s 已取消，停止读取（已发 %d 字节，剩余 %d）",
                        stream.sid,
                        stream.sent,
                        remaining,
                    )
                    return False
                credit = stream.credit
            if credit > 0:
                return True
            if not logged_wait:
                log.info(
                    "文件隧道：sid=%s 暂停发送，等待 relay.http.ack（credit=0，已发 %d 字节，剩余 %d）",
                    stream.sid,
                    stream.sent,
                    remaining,
                )
                logged_wait = True
            elapsed = time.monotonic() - wait_started
            if elapsed >= self._idle_timeout:
                log.warning(
                    "文件隧道：sid=%s 等待 relay.http.ack 空闲超时（%.1fs），终止发送"
                    "（已发 %d 字节，剩余 %d）",
                    stream.sid,
                    elapsed,
                    stream.sent,
                    remaining,
                )
                return False
            wait_slice = min(0.2, max(0.0, self._idle_timeout - elapsed))
            stream.wake.wait(wait_slice)
            stream.wake.clear()

    def _send_chunk(
        self, stream: _Stream, chunk: bytes, *, last: bool, remaining_after: int = 0
    ) -> bool:
        stream.seq += 1
        frame = {
            "type": "relay.http.res.body",
            "sid": stream.sid,
            "seq": stream.seq,
            # bytes = base64 解码后的原始字节数（不是 data 字符串长度）
            "bytes": len(chunk),
            "last": bool(last),
            "data": base64.b64encode(chunk).decode("ascii"),
        }
        if not self._send_json(frame):
            log.info("文件隧道：sid=%s 发送失败（连接已断），终止", stream.sid)
            with self._lock:
                stream.cancelled = True
            return False
        stream.sent += len(chunk)
        log.info(
            "文件隧道：sid=%s 发出 body seq=%d bytes=%d last=%s 累计=%d 剩余=%d",
            stream.sid,
            stream.seq,
            len(chunk),
            bool(last),
            stream.sent,
            remaining_after,
        )
        return True

    def _send_last_empty(self, stream: _Stream) -> None:
        """结束帧（bytes:0,last:true）—— 空文件 / HEAD / 416 也必须发。"""
        self._send_chunk(stream, b"", last=True, remaining_after=0)

    def _send_err(self, sid: str, code: str, message: str) -> None:
        safe_message = str(message or "")[:300]
        log.info("文件隧道：sid=%s 回错误 code=%s message=%s", sid, code, safe_message)
        if not sid:
            return
        self._send_json(
            {
                "type": "relay.http.err",
                "sid": sid,
                "code": code,
                "message": safe_message,
            }
        )

    def _send_json(self, frame: dict) -> bool:
        try:
            text = json.dumps(frame, ensure_ascii=False)
            return bool(self._send(text))
        except Exception:  # noqa: BLE001  发送路径不许把流线程带走
            log.exception("文件隧道：发送帧异常（忽略）")
            return False

    def _file_headers(self, real: str, length: int, st: os.stat_result) -> dict[str, str]:
        ctype = mimetypes.guess_type(real)[0] or "application/octet-stream"
        headers: dict[str, str] = {
            "content-type": ctype,
            "content-length": str(int(length)),
            "accept-ranges": "bytes",
        }
        try:
            headers["last-modified"] = email.utils.formatdate(st.st_mtime, usegmt=True)
        except (TypeError, ValueError, OverflowError):
            pass
        headers["etag"] = f'"{int(st.st_mtime)}-{int(st.st_size)}"'
        return headers


__all__ = [
    "FileTunnel",
    "HTTP_NAMESPACE",
    "MAX_CHUNK_BYTES",
    "RESPONSE_HEADER_WHITELIST",
    "STREAM_IDLE_TIMEOUT",
    "ScopeAuthorizer",
    "TunnelError",
    "WORKSPACE_PATH_PREFIX",
    "build_directory_listing",
    "default_workspaces_root",
    "is_workspace_virtual_path",
    "normalize_relay_path",
    "parse_range",
    "resolve_workspace_request",
    "resolve_within_roots",
    "split_list_query",
]
