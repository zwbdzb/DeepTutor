"""relay 票的本地存储：DPAPI 加密 + **独立文件** ``relay.json``。

为什么必须独立文件（不是洁癖）：
``auth.json`` 是**平台登录令牌**的文件，用户点"退出登录"会清它。遥控配对关系
（relay refresh token，90 天有效）不该被平台登出顺带清掉——混在一起的 bug 只会
在"登出→重新登录"这条路径上出现一次：用户重新登录后还得重新配一遍手机。

存储形态与 ``auth/store.py`` 一致：整份 JSON 用 ``CryptProtectData`` 加密后
base64 存盘，仅当前 Windows 用户可解。非 Windows 环境（DPAPI 不可用）降级为
明文并打一条可见告警 —— 与 TokenStore 的降级行为同构，不另造一套。

**日志纪律**：``refresh_token`` 是 90 天有效的明文凭据，任何情况下不进日志。
本模块只暴露 :meth:`RelayTicket.redacted`，日志里只出现 device_id / role / 有效期。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .. import runtime as rt

try:  # DPAPI 是 Windows 专有；mac/Linux 上导入不报错、调用会失败，走明文降级
    from ..auth.store import _dpapi_protect, _dpapi_unprotect
except Exception:  # noqa: BLE001  极端情况下 store.py 变更导致导入失败，不拖垮通道
    _dpapi_protect = None  # type: ignore[assignment]
    _dpapi_unprotect = None  # type: ignore[assignment]

log = logging.getLogger("dt.relay.credentials")

FILE_NAME = "relay.json"
_FILE_VERSION = 1


def _harden_permissions(path: Path) -> None:
    """posix 下把票据文件收紧到 0600、所在目录收紧到 0700（Windows 走 DPAPI，直接返回）。

    非 Windows 环境票据是明文 JSON（见模块 docstring），90 天有效的 refresh token
    不能给同机其它用户读。失败只打一条 warning，绝不因为 chmod 失败让保存/清除抛异常。
    """
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o600)
        os.chmod(path.parent, 0o700)
    except OSError as exc:
        log.warning("票据文件权限收紧失败：%s", type(exc).__name__)


@dataclass(frozen=True)
class RelayTicket:
    """一次换票的结果。``expires_at`` / ``refresh_expires_at`` 是 **epoch 秒**。"""

    access_token: str
    refresh_token: str = ""
    device_id: str = ""
    role: str = "desktop"
    account_id: str = ""
    expires_at: float = 0.0
    refresh_expires_at: float = 0.0

    def access_usable(self, skew: float = 0.0, now: Optional[float] = None) -> bool:
        """access token 还能用吗（``skew`` 秒的提前量，避免刚好在握手时过期）。"""
        if not self.access_token:
            return False
        if not self.expires_at:
            return False
        return self.expires_at - skew > (time.time() if now is None else now)

    def refresh_usable(self, now: Optional[float] = None) -> bool:
        if not self.refresh_token:
            return False
        if not self.refresh_expires_at:
            # 中继若没返回 refresh_expires_in，按"可用"处理：由服务端最终裁决，
            # 拒绝时再降级到 platform 换票，比本地猜一个更安全。
            return True
        return self.refresh_expires_at > (time.time() if now is None else now)

    def redacted(self) -> str:
        """**唯一**允许进日志的表示。"""
        left = max(0.0, self.expires_at - time.time()) if self.expires_at else 0.0
        return (
            f"device_id={self.device_id or '-'} role={self.role} "
            f"account_id={self.account_id or '-'} access_expires_in={int(left)}s"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "device_id": self.device_id,
            "role": self.role,
            "account_id": self.account_id,
            "expires_at": self.expires_at,
            "refresh_expires_at": self.refresh_expires_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Optional["RelayTicket"]:
        if not isinstance(data, dict):
            return None
        access = str(data.get("access_token") or "")
        if not access:
            return None
        try:
            expires_at = float(data.get("expires_at") or 0.0)
            refresh_expires_at = float(data.get("refresh_expires_at") or 0.0)
        except (TypeError, ValueError):
            expires_at = refresh_expires_at = 0.0
        return cls(
            access_token=access,
            refresh_token=str(data.get("refresh_token") or ""),
            device_id=str(data.get("device_id") or ""),
            role=str(data.get("role") or "desktop"),
            account_id=str(data.get("account_id") or ""),
            expires_at=expires_at,
            refresh_expires_at=refresh_expires_at,
        )


class RelayCredentialStore:
    """``%LOCALAPPDATA%\\ThinkBuddy\\relay.json`` 的读写。

    ``device_id`` 与票**同一个文件**但是两条独立记录：登出/换票失败时只清票，
    ``device_id`` 必须留着——中继侧的设备注册、手机侧的设备标识都以它为准，
    变了就等于换了一台电脑（手机会连到一个"新设备"上）。
    """

    def __init__(self, root: Optional[Path] = None) -> None:
        self._root = Path(root) if root is not None else rt.ROOT
        self._path = self._root / FILE_NAME
        try:
            self._root.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.warning("relay 配置目录创建失败：%s", self._root)
        self._lock = threading.RLock()
        self._cache: Optional[RelayTicket] = None
        self._loaded = False
        self._device_id = ""

    # -- 底层读写 ---------------------------------------------------------- #
    def _read_body(self) -> dict[str, Any]:
        if not self._path.exists():
            return {}
        try:
            body = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("relay.json 读取失败，视为未配对")
            return {}
        if not isinstance(body, dict):
            return {}
        try:
            if body.get("encrypted"):
                if _dpapi_unprotect is None:
                    return {}
                cipher = base64.b64decode(body.get("blob") or "")
                text = _dpapi_unprotect(cipher).decode("utf-8")
            else:
                text = str(body.get("blob") or "")
            payload = json.loads(text) if text else {}
        except Exception as exc:  # noqa: BLE001  换机器/换用户后 DPAPI 解不开是常见情形
            log.warning("relay.json 解密失败（可能换了 Windows 用户），视为未配对：%s", exc)
            return {}
        return payload if isinstance(payload, dict) else {}

    def _write_body(self, payload: dict[str, Any]) -> None:
        payload = dict(payload)
        payload["version"] = _FILE_VERSION
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        body: dict[str, Any]
        if _dpapi_protect is not None:
            try:
                blob = _dpapi_protect(text.encode("utf-8"))
                body = {"encrypted": True, "blob": base64.b64encode(blob).decode("ascii")}
            except Exception as exc:  # noqa: BLE001
                log.warning("DPAPI 加密失败，relay 票将明文降级存储（%s）", exc)
                body = {"encrypted": False, "blob": text}
        else:
            log.warning("DPAPI 不可用（非 Windows 环境），relay 票将明文存储")
            body = {"encrypted": False, "blob": text}
        tmp = self._path.with_suffix(".json.tmp")
        if os.name == "posix":
            # 创建临时文件时就带 0600，避免"先按默认 umask 宽权限创建、再 chmod"的窗口
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(body, f, ensure_ascii=False, indent=2)
        else:
            tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    # -- 设备标识 ---------------------------------------------------------- #
    def device_id(self) -> str:
        """稳定持久的 device_id（首次调用生成并落盘）。

        中继侧没有"机器绑定"（``web/PlatformGrantHandler.java`` 直接用请求体里的
        device_id），所以这个值的稳定性完全由客户端负责：它同时是手机找电脑的键、
        中继注册表的键。生成后不再变化，除非用户手动删 relay.json。
        """
        with self._lock:
            if self._device_id:
                return self._device_id
            payload = self._read_body()
            stored = str(payload.get("device_id") or "").strip()
            if stored:
                self._device_id = stored
                return stored
            self._device_id = "m_" + uuid.uuid4().hex[:12]
            payload["device_id"] = self._device_id
            try:
                self._write_body(payload)
            except OSError:
                log.warning("device_id 落盘失败（本次进程内仍然可用）")
            return self._device_id

    # -- 票 ---------------------------------------------------------------- #
    def load(self) -> Optional[RelayTicket]:
        with self._lock:
            if self._loaded:
                return self._cache
            payload = self._read_body()
            if payload.get("device_id") and not self._device_id:
                self._device_id = str(payload["device_id"])
            self._cache = RelayTicket.from_dict(payload.get("ticket"))
            self._loaded = True
            return self._cache

    def save(self, ticket: RelayTicket) -> None:
        with self._lock:
            payload = self._read_body()
            # device_id 以**本地**为准，绝不用票里的值覆盖：中继只是把请求体里的
            # device_id 回显回来（PlatformGrantHandler 没有机器绑定）。若哪天回显了
            # 别的值，跟着改就等于"本机偷偷变成另一台设备"——手机侧与中继注册表
            # 全对不上，且不报错。
            device_id = str(payload.get("device_id") or "").strip() or self.device_id()
            payload["device_id"] = device_id
            payload["ticket"] = ticket.to_dict()
            try:
                self._write_body(payload)
            except OSError as exc:
                log.warning("relay 票落盘失败（本次进程内仍然有效）：%s", exc)
            _harden_permissions(self._path)
            self._cache = ticket
            self._loaded = True
            self._device_id = device_id

    def clear(self) -> None:
        """只清票，**保留 device_id**（否则等于把本机变成一台新设备）。"""
        with self._lock:
            payload = self._read_body()
            payload.pop("ticket", None)
            try:
                self._write_body(payload)
            except OSError:
                pass
            _harden_permissions(self._path)
            self._cache = None
            self._loaded = True
