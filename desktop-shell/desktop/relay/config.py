"""设备遥控中继（device relay）的运行时配置。

**命名隔离是硬要求**：``desktop/auth/config.py`` 里已有一个 ``relay_base``，它指的是
**LLM 网关**（默认 ``http://127.0.0.1:3000/v1``），配套的 ``normalize_relay()`` 会给地址
补 ``/v1``、做域名推导。设备遥控中继是另一回事（WS 长连接 + 换票），复用那个词会同时
触发三种故障：地址被改写（``https://host/v1`` → WS 打 ``/v1/ws/device`` 404）、本地覆盖
串到另一条通道、日志里的 source 撒谎。

所以本模块只做两件事：

1. 转出地址解析的**唯一实现** —— ``desktop/auth/config.py::resolve_device_relay()``，
   因为 ``endpoints.json`` 的读取逻辑在那一层，本模块不重复实现一套解析链；
2. 收拢中继运行时用到的其余开关（超时、退避、代理策略、本机回环地址），让业务代码
   不散落魔法数字。

配置优先级（高 → 低）：环境变量 ``DEVICE_RELAY_BASE`` > ``endpoints.json`` 的
``device_relay_base`` > 内置生产域名 ``DEFAULT_DEVICE_RELAY_BASE``（见
``desktop/auth/config.py``）；显式把地址设成空串时遥控通道才不启用。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

from ..auth.config import (  # noqa: F401  转出给 relay 包内其他模块
    DEVICE_RELAY_ENV,
    DEVICE_RELAY_KEY,
    device_relay_base,
    resolve_device_relay,
    resolve_device_relay_http,
)

log = logging.getLogger("dt.relay.config")

# --------------------------------------------------------------------------- #
# 代理策略：两条路必须一致
# --------------------------------------------------------------------------- #
# 换票走 urllib（受环境变量 HTTP(S)_PROXY 影响），长连接走 websockets（库默认
# proxy=True 也会读环境变量）。两条路各读一次、读到的可能不是同一个代理，症状是
# **"票换到了、WS 连不上"**——正是 desktop/process.py:43 记过的那个教训。
#
# M1 取 False：本机/内网中继直连，躲开 Clash 一类代理对 wss 的处理差异。
# 若将来要在企业代理后使用，只改这一个常量——换票的 opener 与 connect(proxy=...)
# 同时引用它，不允许任何一处单独写死。
USE_SYSTEM_PROXY = False


def proxy_arg():
    """``websockets.connect(proxy=...)`` 的取值。

    **实测坑（websockets 17.4）**：这个参数的类型是 ``str | True | None``，
    传 ``False`` 会抛 ``InvalidProxy: False isn't a valid proxy`` —— 文档/方案里写的
    ``proxy=False`` 在这个版本上是**建连直接失败**，不是"关闭代理"。关闭代理的正确
    写法是 ``None``。所以这里做一次翻译，让上层只认 ``USE_SYSTEM_PROXY`` 这一个布尔。
    """
    return True if USE_SYSTEM_PROXY else None

# --------------------------------------------------------------------------- #
# 时间参数（秒）
# --------------------------------------------------------------------------- #
# 建连握手超时。5s 与契约卡 §2.1 的 hello 超时同值：握手和 hello 都是一次网络往返
# 级别的事，超过 5s 基本可以判这次连接失败，退避重连比继续等更划算。
CONNECT_OPEN_TIMEOUT = 5.0
# relay.hello 等待上限。**可能永远不来**（中继在客户端没带 Sec-WebSocket-Protocol 时
# 静默放行、dev 旁路模式也可能省掉 hello），所以只把它当"这次连接是否可用"的判据，
# 不当"中继坏了"的判据。
HELLO_TIMEOUT = 5.0
# 心跳：中继侧 pong 超时会以 1011 关闭半开连接，客户端自己也要探活。
PING_INTERVAL = 20.0
PING_TIMEOUT = 20.0

# 换票 HTTP 超时（秒）。取 10s：换票是用户在等的一步，但不能因为平台抖一下就把
# 遥测/遥控线程永久挂住。
TICKET_TIMEOUT = 10.0

# access token 提前量（秒）：剩余寿命小于它就当过期，避免"发给中继时刚好过期"，
# 那种失败表现为握手 401，要多一次重连才能恢复。
ACCESS_SKEW = 120.0

# --------------------------------------------------------------------------- #
# 退避参数（秒）
# --------------------------------------------------------------------------- #
BACKOFF_START = 1.0
# 普通故障（1011 半开、网络抖动、EOF）的上限
BACKOFF_MAX = 30.0
# 过载（1013 慢消费者）的上限更高：立刻重连是二次自杀，必须比普通故障更慢地回来
BACKOFF_MAX_OVERLOAD = 60.0
# 没有平台登录态 / refresh 票也失效时，等用户登录的最长间隔
AUTH_WAIT = 60.0
# 本地 /ws 失联（后端重启中）时的重连间隔
LOOPBACK_RETRY = 1.0


def loopback_ws_url(port: int, token: str = "") -> str:
    """本机后端 turn v2.0 的 WS 地址。

    后端 ``unified_ws.py:44`` 的 ``@router.websocket("/ws")``；``AUTH_ENABLED=false``
    时免票（``api/routers/auth.py:619``），本地 shell 托管模式就是这个分支，所以默认
    不带 token。真的开了后端鉴权时，token 走 query（后端只认 query/cookie）。
    """
    base = f"ws://127.0.0.1:{int(port)}/ws"
    if token:
        from urllib.parse import quote

        return f"{base}?token={quote(token, safe='')}"
    return base


def describe_device_relay(root: Optional[object] = None) -> str:
    """给日志用的一句话描述（不含任何票据）。"""
    ws_base = resolve_device_relay(root)  # type: ignore[arg-type]
    if not ws_base:
        return f"未配置（{DEVICE_RELAY_ENV} / endpoints.json:{DEVICE_RELAY_KEY}）"
    return f"{ws_base}（proxy={USE_SYSTEM_PROXY}）"


# --------------------------------------------------------------------------- #
# 文件隧道：可访问目录白名单（M3）
# --------------------------------------------------------------------------- #
# 优先级（高 → 低）：
#
#   1. 环境变量 ``RELAY_ALLOWED_ROOTS``（多个用 ``os.pathsep`` 分隔：Windows 是 ``;``）
#   2. ``<ROOT>/relay_config.json``：``roots``（[{"path","enabled"}]，托盘勾选写这里）
#      或直接手写的 ``allowed_roots`` 字符串列表（全部视为启用）
#   3. **空 —— 文件隧道整体禁用**
#
# 第 3 条是安全红线：空列表时**绝不能**回落到"整个用户目录"或"整个磁盘"。
# 白名单是用户显式授予的目录；没授权就是没有。
ROOTS_ENV = "RELAY_ALLOWED_ROOTS"
RELAY_CONFIG_FILE = "relay_config.json"
_ROOTS_KEY = "roots"
_LEGACY_ROOTS_KEY = "allowed_roots"


def relay_config_path(root: Optional[object] = None) -> Path:
    """``<ROOT>/relay_config.json`` 的路径（``root`` 仅测试注入）。"""
    if root is not None:
        base = Path(root)  # type: ignore[arg-type]
    else:
        from .. import runtime as rt

        base = rt.ROOT
    return base / RELAY_CONFIG_FILE


def _read_roots_config(root: Optional[object] = None) -> dict[str, Any]:
    path = relay_config_path(root)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("relay_config.json 解析失败，按未配置处理：%s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _write_config(data: dict[str, Any], root: Optional[object] = None) -> None:
    path = relay_config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------- #
# v2：允许移动设备远程连接（relay_config.json 的 remote_enabled）
# --------------------------------------------------------------------------- #
# 缺键 = True：新装与老配置升级都默认开启（手机「发现设备」不需要用户先做任何事）。
# 非布尔脏值同样按 True 处理——配置被手改坏不应该把用户锁在门外。
_REMOTE_ENABLED_KEY = "remote_enabled"


def resolve_remote_enabled(root: Optional[object] = None) -> bool:
    """本地持久化的「允许移动设备远程连接」开关（缺省/脏值一律 True）。"""
    cfg = _read_roots_config(root)
    value = cfg.get(_REMOTE_ENABLED_KEY)
    return value if isinstance(value, bool) else True


def set_remote_enabled(root: Optional[object], enabled: bool) -> None:
    """只写本地配置（原子替换）；是否成功上报中继由 ``PairingService`` 负责。"""
    cfg = _read_roots_config(root)
    cfg[_REMOTE_ENABLED_KEY] = bool(enabled)
    _write_config(cfg, root)


def _clean_roots(values: Any) -> list[str]:
    """去空白、去重（按 normcase+abspath 比），保持原顺序。"""
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(values, (list, tuple)):
        return out
    for value in values:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        try:
            key = os.path.normcase(os.path.abspath(text))
        except (OSError, ValueError):
            key = text
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def env_allowed_roots() -> Optional[list[str]]:
    """环境变量覆盖值；未设置返回 ``None``（与"设了但是空"区分——空也算覆盖）。"""
    raw = os.environ.get(ROOTS_ENV)
    if raw is None:
        return None
    return _clean_roots(raw.split(os.pathsep))


def resolve_allowed_roots(root: Optional[object] = None) -> list[str]:
    """当前生效的可访问目录白名单；**空列表 = 文件隧道禁用**。"""
    env = env_allowed_roots()
    if env is not None:
        return env
    cfg = _read_roots_config(root)
    entries = cfg.get(_ROOTS_KEY)
    if isinstance(entries, list):
        paths: list[str] = []
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                if bool(entry.get("enabled", True)):
                    paths.append(entry["path"])
        return _clean_roots(paths)
    legacy = cfg.get(_LEGACY_ROOTS_KEY)
    if isinstance(legacy, list):
        return _clean_roots(legacy)
    return []


class RelayRootStore:
    """托盘「可访问目录…」的读写：候选列表 + 每项启用状态，持久化到 ``relay_config.json``。

    两条约定：
    * 勾选/取消勾选写 ``enabled``，**不删条目** —— 否则取消勾选后就再也勾不回来（列表里没有它了）。
    * 环境变量 ``RELAY_ALLOWED_ROOTS`` 生效时托盘只展示、不写盘（环境变量优先级更高，
      此时写盘会让人以为改了但实际没生效）。
    """

    def __init__(self, root: Optional[object] = None) -> None:
        self._root = root

    def env_override(self) -> bool:
        return env_allowed_roots() is not None

    def _entries(self) -> list[dict[str, Any]]:
        cfg = _read_roots_config(self._root)
        entries = cfg.get(_ROOTS_KEY)
        out: list[dict[str, Any]] = []
        if isinstance(entries, list):
            seen: set[str] = set()
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                path = entry.get("path")
                if not isinstance(path, str) or not path.strip():
                    continue
                text = path.strip()
                key = os.path.normcase(os.path.abspath(text))
                if key in seen:
                    continue
                seen.add(key)
                out.append({"path": text, "enabled": bool(entry.get("enabled", True))})
            return out
        legacy = cfg.get(_LEGACY_ROOTS_KEY)
        if isinstance(legacy, list):
            for path in _clean_roots(legacy):
                out.append({"path": path, "enabled": True})
        return out

    def _save(self, entries: list[dict[str, Any]]) -> None:
        cfg = _read_roots_config(self._root)
        cfg[_ROOTS_KEY] = entries
        cfg.pop(_LEGACY_ROOTS_KEY, None)  # 迁移：统一写新形态
        _write_config(cfg, self._root)

    def known(self) -> list[tuple[str, bool]]:
        """全部候选目录及启用状态（含未勾选的）。"""
        return [(str(e["path"]), bool(e["enabled"])) for e in self._entries()]

    def is_enabled(self, path: str) -> bool:
        key = os.path.normcase(os.path.abspath(path))
        for entry in self._entries():
            if os.path.normcase(os.path.abspath(str(entry["path"]))) == key:
                return bool(entry["enabled"])
        return False

    def set_enabled(self, path: str, enabled: bool) -> None:
        entries = self._entries()
        key = os.path.normcase(os.path.abspath(path))
        hit = False
        for entry in entries:
            if os.path.normcase(os.path.abspath(str(entry["path"]))) == key:
                entry["enabled"] = bool(enabled)
                hit = True
        if not hit:
            entries.append({"path": path, "enabled": bool(enabled)})
        self._save(entries)

    def add(self, path: str) -> bool:
        """把一个目录加入配置并置为启用；已存在返回 ``False``（但会确保它是启用态）。"""
        text = (path or "").strip()
        if not text:
            return False
        entries = self._entries()
        key = os.path.normcase(os.path.abspath(text))
        for entry in entries:
            if os.path.normcase(os.path.abspath(str(entry["path"]))) == key:
                if not entry["enabled"]:
                    entry["enabled"] = True
                    self._save(entries)
                return False
        entries.append({"path": text, "enabled": True})
        self._save(entries)
        return True
