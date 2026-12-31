"""AuthManager：桌面端登录流程的门面。

职责：登录触发 → 回环收码 → 换令牌 → 落地 model catalog → 状态查询 / 退出。
main.py 的 Api 桥、bootstrap 门控只与它交互。
"""
from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
import threading
import time
from typing import Any, Optional

from .. import runtime as rt
from . import config as cfg
from . import pkce
from .catalog import (
    ensure_tokengine_catalog,
    has_configured_token,
    remove_tokengine_catalog,
)
from .client import OAuthClient, OAuthError, fetch_relay_models
from .loopback import ERROR_HINTS, LoopbackServer
from .store import TokenStore

log = logging.getLogger("dt.auth.manager")

# 门控三种结果，bootstrap 依此决定是否放行
GATE_LOGIN = "login"      # 必须（或强烈建议）先登录
GATE_READY = "ready"      # 已有可用令牌，直接进


class AuthManager:
    def __init__(
        self, root: Optional[Path] = None, home: Optional[Path] = None,
        *, on_login: Callable[[str], None] | None = None,
    ) -> None:
        self._root = root or rt.ROOT
        self._home = home or rt.default_workspace()
        self._store = TokenStore(self._root)
        self._on_login = on_login

        # 端点优先级：环境变量 > <root>/endpoints.json > 内置默认。
        # endpoints.json 让打包版无需重建即可指向本地平台（联调期用）。
        self._ep = cfg.endpoints(self._root)
        # 显式写下的键（env/endpoints.json），与内置默认相区分——
        # 显式 relay_base 在与平台宣告域名冲突时获胜（见 cfg.resolve_relay）。
        self._explicit = cfg.explicit_overrides(self._root)
        self._local_relay_override = self._explicit.get("relay_base", "")
        self._client = OAuthClient(
            authorize_url=self._ep["authorize_url"],
            token_url=self._ep["token_url"],
            userinfo_url=self._ep["userinfo_url"],
            revoke_url=self._ep["revoke_url"],
        )
        # Tokengine 根地址（oauth 侧）：open_platform 与回环派生中继的基准。
        self._oauth_base = self._ep["oauth_base"]
        # 登录成功后浏览器最终跳回的 Tokengine 品牌成功页。
        self._login_success_url = (
            f"{self._oauth_base.rstrip('/')}{cfg.LOGIN_SUCCESS_PATH}"
        )
        self._fallback_relay = self._ep["relay_base"]
        self._lock = threading.Lock()

        # 一次登录尝试的中间态
        self._pending_verifier: Optional[str] = None
        self._pending_state: Optional[str] = None
        self._pending_url: Optional[str] = None
        self._loopback: Optional[LoopbackServer] = None

        # 门控等待（bootstrap 阻塞用）
        self._done = threading.Event()
        self._result: dict[str, Any] = {"ok": False, "error": "not_started"}

    # -- 只读状态 -------------------------------------------------------- #
    @property
    def home(self) -> Path:
        return self._home

    def machine_id(self) -> str:
        return self._store.machine_id()

    def is_logged_in(self) -> bool:
        return bool((self._store.load() or {}).get("token"))

    def has_usable_token(self) -> bool:
        """本地已有一份可用令牌（我们存的 或 用户在设置里手配的）。"""
        if self.is_logged_in():
            return True
        return has_configured_token(self.home)

    def gate_state(self) -> str:
        return GATE_READY if self.has_usable_token() else GATE_LOGIN

    def account(self) -> dict[str, Any]:
        payload = self._store.load()
        return dict(payload.get("account") or {})

    def provider_user_id(self) -> str:
        """Return the stable Tokengine subject saved from OAuth userinfo."""
        raw = self.account().get("raw")
        if not isinstance(raw, dict):
            return ""
        return str(raw.get("sub") or "").strip()

    def telemetry_access_token(self) -> str:
        """只读取本地 OAuth 凭证；不刷新、不联网，不使用 AI 业务令牌。"""
        payload = self._store.load()
        try:
            expires_at = float(payload.get("expires_at") or 0)
        except (TypeError, ValueError):
            return ""
        if expires_at and expires_at <= time.time():
            return ""
        return str(payload.get("access_token") or "")

    def status(self) -> dict[str, Any]:
        payload = self._store.load()
        account = dict(payload.get("account") or {})
        # username 平台放在 userinfo 里，落库时进了 account.raw；这里统一透出，
        # UI（按钮/菜单标题）优先显示用户名而非手机号。
        username = str(account.get("username")
                       or (account.get("raw") or {}).get("username")
                       or "").strip()
        return {
            "logged_in": bool(payload.get("token")),
            "configured": has_configured_token(self.home),
            "account": {
                "phone": account.get("phone") or "",
                "username": username,
                "balance": account.get("balance"),
                "models": account.get("models") or [],
            },
            # 登录后实际生效的中继域名（平台拉取的，或本地回退值）
            "relay_base": payload.get("relay_base") or self._fallback_relay,
            "relay_source": payload.get("relay_source") or "local-config",
            "login_supported": bool(self._client.authorize_url and self._client.token_url),
            "in_progress": self._done.is_set() is False and self._pending_url is not None,
        }

    def _derive(self, account: dict[str, Any]) -> tuple[str, str, str]:
        """从一份 account（可能刚拉的 userinfo）推导账号与中继信息。

        与登录落库的推导逻辑共用，供 refresh_models 复用（不重复实现）。
        返回 ``(phone, relay_base, relay_source)``。

        2026-09-24 起，模型名单不再从 userinfo 推导（也没有 DEFAULT_MODELS
        本地兜底）：唯一来源是中继 ``/v1/models``，由调用方经
        :func:`client.fetch_relay_models` 直接拉取。
        """
        phone = str(account.get(cfg.USERINFO_PHONE_FIELD) or "") or ""
        relay_base, relay_source = cfg.resolve_relay(
            api_base=self._oauth_base,
            userinfo=account,
            fallback=self._fallback_relay,
            local_override=self._local_relay_override,
        )
        return phone, relay_base, relay_source

    def _refresh_access_token(self, payload: dict[str, Any]) -> bool:
        """Rotate the OAuth session token when the stored access token expired.

        1.6.9 uses short-lived access tokens, while the business token used by
        DeepTutor remains unchanged. Refreshing here keeps userinfo-based
        account/balance/model sync working across restarts without requiring a
        fresh browser login.
        """
        refresh_token = str(payload.get("refresh_token") or "")
        if not refresh_token:
            return False
        try:
            tokens = self._client.refresh(
                refresh_token, self._store.machine_id()
            )
        except OAuthError as exc:
            log.warning("access_token refresh failed：%s", exc)
            return False
        access = str(tokens.get("access_token") or "")
        if not access:
            return False
        payload["access_token"] = access
        payload["refresh_token"] = str(tokens.get("refresh_token") or refresh_token)
        try:
            expires_in = int(tokens.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0
        payload["expires_at"] = int(time.time()) + expires_in if expires_in else 0
        return True

    # -- 端点对齐（启动时）---------------------------------------------- #
    def apply_endpoint_overrides(self) -> dict[str, Any]:
        """endpoints.json/环境变量改动后的启动对齐：把显式覆盖落到 catalog。

        场景：用户先登录（绑定当时解析出的中继域名），随后改了
        ``endpoints.json`` 指向另一套环境（如生产 → 测试）。若不重写，
        model_catalog 里那条 Tokengine 连接会一直指向旧域名，设置页里
        看到的绑定地址与 endpoints.json 对不上。

        规则（刻意保守）：
        * 仅当 ``relay_base`` 被**显式**配置（env/endpoints.json）且与
          已存绑定不同时才动 catalog——没写覆盖就维持「平台宣告优先」的
          既有行为；
        * 不访问网络，直接复用已存的令牌与模型列表，启动路径零延迟。

        返回 ``{"ok": bool, "changed": bool, "relay_base": str, ...}``。
        """
        with self._lock:
            payload = self._store.load()
            token = str(payload.get("token") or "")
            if not token:
                return {"ok": True, "changed": False, "reason": "not_logged_in"}
            override = self._local_relay_override
            if not override:
                return {"ok": True, "changed": False, "reason": "no_explicit_relay"}
            stored_relay = str(payload.get("relay_base") or "")
            if stored_relay.rstrip("/") == override.rstrip("/"):
                return {"ok": True, "changed": False, "reason": "already_in_sync"}

            # 不传 models：端点对齐只改地址/凭据，模型列表保持登录时
            # 按 model_type 分拣好的结果（传混合字符串会撤销分拣）。
            try:
                ensure_tokengine_catalog(
                    home=self._home, api_key=token, base_url=override)
            except Exception as exc:  # noqa: BLE001
                log.exception("端点对齐写 catalog 失败")
                return {"ok": False, "changed": False,
                        "error": "write_failed", "message": str(exc)}

            payload["relay_base"] = override
            payload["relay_source"] = "local-override"
            self._store.save(payload)
            log.info("端点对齐生效：中继 %s -> %s（endpoints.json 显式覆盖）",
                     stored_relay or "(空)", override)
            return {"ok": True, "changed": True,
                    "relay_base": override, "previous": stored_relay}

    # -- 刷新 / 平台入口（右键菜单用）---------------------------------- #
    def refresh_models(self) -> dict[str, Any]:
        """重拉 userinfo + /api/status → 重写 model_catalog → 回写账号信息。

        供右键菜单「刷新可用模型」调用；成功后 DeepTutor 重新读取刚写入的
        模型列表（调用方负责 reload 页面）。未登录时直接返回 not_logged_in。
        """
        with self._lock:
            payload = self._store.load()
            token = str(payload.get("token") or "")
            access = str(payload.get("access_token") or "")
            if not (token or access):
                return {"ok": False, "error": "not_logged_in",
                        "message": "尚未登录，无法刷新模型"}
            access_valid = self._refresh_access_token(payload)
            access = str(payload.get("access_token") or "")
            # userinfo 只认 access_token；失败/缺失则降级用本地已存账号
            fresh: dict[str, Any] = {}
            if access and self._client.userinfo_url:
                try:
                    fresh = self._client.userinfo(access)
                except Exception as exc:  # noqa: BLE001
                    log.warning("刷新时 userinfo 失败（将沿用本地账号）：%s", exc)
            if access_valid:
                self._store.save(payload)
            account = dict(payload.get("account") or {})
            account.update({k: v for k, v in fresh.items()
                            if v not in (None, "")})
            phone, relay_base, relay_source = self._derive(account)

            # 模型名单：唯一来源 = 中继 /v1/models（每项自带 model_type），
            # 无 userinfo 兜底。刷新的目的就是重算名单——拉取失败直接
            # 报错返回、不写盘，避免把 catalog 里现存的模型清空。
            try:
                models, model_types, context_windows = fetch_relay_models(relay_base, token)
            except OAuthError as exc:
                log.warning("刷新模型失败（名单保持不变）：%s", exc)
                return {"ok": False, "error": "fetch_failed",
                        "message": f"模型列表拉取失败：{exc}"}
            try:
                path = ensure_tokengine_catalog(
                    home=self._home, api_key=token,
                    base_url=relay_base, models=models,
                    model_types=model_types,
                    model_context_windows=context_windows,
                )
            except Exception as exc:  # noqa: BLE001
                log.exception("刷新模型写入 catalog 失败")
                return {"ok": False, "error": "write_failed",
                        "message": f"写入模型配置失败：{exc}"}

            # 回写 store，让 status()/菜单头行反映最新数据
            acc = dict(payload.get("account") or {})
            if models:
                acc["models"] = models
            if model_types:
                acc["model_types"] = model_types
            if not acc.get("phone") and phone:
                acc["phone"] = phone
            # 余额用平台最新值覆盖（曾只在缺值时回写，菜单头永远显示旧
            # 余额——2026-10-21 修复；fresh 为空的键已在上面 update 过滤）。
            if account.get("balance") is not None:
                acc["balance"] = account.get("balance")
            payload["account"] = acc
            payload["relay_base"] = relay_base
            payload["relay_source"] = relay_source
            self._store.save(payload)

            log.info("models refreshed: %d model(s) @ %s (relay=%s)",
                     len(models) if models else 0, phone or "?", relay_source)
            return {
                "ok": True, "models": models, "phone": phone,
                "relay_base": relay_base, "relay_source": relay_source,
                "path": str(path),
            }

    def refresh_user_info(self) -> dict[str, Any]:
        """轻量刷新：只重拉 /v1/userinfo，更新用户名/余额/手机号等展示字段。

        供账号菜单头行的「⟳ 刷新」图标调用，与 refresh_models 的分工：
          * 不拉 /v1/models、不重写 model_catalog、不需要 reload 页面——
            改动经 store 落盘后由 AccountStatusSync 轮询自动推到菜单头行；
          * 余额总是用平台最新值覆盖；
          * 不轮换业务令牌（ai_token 换发须同步 catalog，走完整刷新链路）。

        access_token 过期时先用 refresh_token 轮换（与 refresh_models 同一
        兜底，长会话也能刷）。未登录 / 无 access_token / 拉取失败一律
        ``ok=False`` + 用户可读 message。
        """
        with self._lock:
            payload = self._store.load()
            if not str(payload.get("token") or ""):
                return {"ok": False, "error": "not_logged_in",
                        "message": "尚未登录，无法刷新用户信息"}
            if self._refresh_access_token(payload):
                self._store.save(payload)
            access = str(payload.get("access_token") or "")
            if not (access and self._client.userinfo_url):
                return {"ok": False, "error": "no_access_token",
                        "message": "缺少平台访问令牌，请重新登录后重试"}
            try:
                fresh = self._client.userinfo(access)
            except Exception as exc:  # noqa: BLE001
                log.warning("刷新用户信息失败：%s", exc)
                return {"ok": False, "error": "fetch_failed",
                        "message": f"用户信息拉取失败：{exc}"}
            if not fresh:
                return {"ok": False, "error": "empty_userinfo",
                        "message": "平台未返回用户信息"}

            acc = dict(payload.get("account") or {})
            raw = dict(acc.get("raw") or {})
            for k, v in fresh.items():
                if v in (None, "") or k == cfg.USERINFO_AI_TOKEN_FIELD:
                    continue  # 业务令牌不在轻刷新里轮换（见 docstring）
                if k == "balance":
                    acc["balance"] = v
                else:
                    raw[k] = v
            acc["raw"] = raw
            phone = str(fresh.get(cfg.USERINFO_PHONE_FIELD) or "")
            if phone:
                acc["phone"] = phone
            payload["account"] = acc
            self._store.save(payload)
            log.info("user info refreshed: username=%s balance=%s",
                     raw.get("username") or "?", acc.get("balance"))
            return {"ok": True,
                    "username": str(raw.get("username") or ""),
                    "balance": acc.get("balance")}

    def open_platform(self) -> dict[str, Any]:
        """用系统浏览器打开 Tokengine 平台首页。"""
        try:
            import webbrowser
        except ImportError:  # pragma: no cover  环境异常时才可能走到
            return {"ok": False, "error": "no_webbrowser"}
        url = (self._oauth_base or self._fallback_relay or "").strip()
        if not url:
            return {"ok": False, "error": "no_platform_url", "message": "未配置平台地址"}
        webbrowser.open(url)
        log.info("opened platform: %s", url)
        return {"ok": True, "url": url}

    # -- 登录 ------------------------------------------------------------ #
    def start_login(self) -> dict[str, Any]:
        """发起登录：生成 PKCE 与回环服务，返回可打开的授权 URL。"""
        with self._lock:
            if self._pending_url:
                return {"ok": True, "url": self._pending_url, "in_progress": True}

            verifier = pkce.generate_verifier()
            challenge = pkce.s256_challenge(verifier)
            state = pkce.generate_state()
            machine_id = self._store.machine_id()

            self._pending_state = state
            self._pending_verifier = verifier

            try:
                loopback = LoopbackServer(
                    state,
                    port=cfg.CALLBACK_PORT,
                    success_url=self._login_success_url,
                )
                port = loopback.start()
            except Exception as exc:  # noqa: BLE001
                log.exception("loopback start failed")
                return {"ok": False, "error": f"本地回调启动失败：{exc}"}
            self._loopback = loopback

            redirect_uri = f"http://127.0.0.1:{port}{cfg.CALLBACK_PATH}"
            url = self._client.build_authorize_url(
                redirect_uri=redirect_uri,
                code_challenge=challenge,
                state=state,
                machine_id=machine_id,
                # 已登录状态下再发起 = 切换账号：带 prompt=login 让平台
                # 强制进授权页（否则平台会把当前会话 1 秒自动授权回来，
                # 用户根本没机会换账号）。首次登录不带，保持快路径。
                prompt="login" if self.is_logged_in() else "",
            )
            self._pending_url = url
            self._done.clear()

            threading.Thread(target=self._watchdog, args=(loopback, redirect_uri, machine_id),
                             daemon=True).start()
            log.info("login started; open:%s", url.split("?")[0])
            return {"ok": True, "url": url, "in_progress": True}

    def _finalize(self, result: dict[str, Any]) -> None:
        """收尾一次登录尝试：落结果、清中间态、放行门控。

        必须清掉 _pending_*：否则失败后用户再点一次「登录」，会命中
        start_login 的早返回分支，把**上一轮**的授权 URL（连带已经关闭的
        回环端口）原样重新打开，表现为「点了没反应 / 一直失败」。
        """
        self._result = result
        self._pending_url = None
        self._pending_verifier = None
        self._pending_state = None
        self._loopback = None
        self._done.set()

    def _settle_login(
        self, loopback: LoopbackServer, result: dict[str, Any]
    ) -> None:
        """放行浏览器回调响应并发布本次登录的最终结果。

        必须等凭证保存/配置写入结束后再调用：成功时 LoopbackServer 返回
        302 跳到平台品牌成功页，失败时返回本机错误页。
        """
        try:
            loopback.settle(result)
        except Exception:  # noqa: BLE001
            log.exception("settle loopback response failed")
        try:
            loopback.stop()
        except Exception:  # noqa: BLE001
            log.exception("stop loopback failed")
        self._finalize(result)

    def _watchdog(self, loopback: LoopbackServer, redirect_uri: str, machine_id: str) -> None:
        try:
            cb = loopback.wait(timeout=cfg.LOGIN_TIMEOUT)
        except TimeoutError:
            self._settle_login(loopback, {
                "ok": False,
                "error": "timeout",
                "message": "登录超时",
                "detail": "等待平台回调超时，请重新发起登录",
            })
            return

        if not cb.get("ok"):
            # 平台的 error / error_description 一路带到 UI，别再只显示一个 slug
            err = str(cb.get("error") or "callback_failed")
            desc = str(cb.get("error_description") or "")
            log.error("login callback failed: %s / %s", err, desc)
            self._settle_login(loopback, {
                "ok": False,
                "error": err,
                "message": ERROR_HINTS.get(err, "授权回调失败"),
                "detail": f"{err}: {desc}" if desc else err,
            })
            return

        verifier = self._pending_verifier
        if not verifier:
            self._settle_login(loopback, {
                "ok": False, "error": "session_lost",
                "message": "会话状态丢失", "detail": "请重新发起登录",
            })
            return

        try:
            tokens = self._client.exchange(
                cb["code"], verifier, redirect_uri=redirect_uri, machine_id=machine_id
            )
        except OAuthError as exc:
            self._settle_login(loopback, {
                "ok": False, "error": "exchange_failed",
                "message": "令牌交换失败", "detail": str(exc),
            })
            return

        # 可选：带 access_token 拉一次 userinfo，拿余额/AI token（业务令牌）
        account: dict[str, Any] = {}
        access_token = str(tokens.get("access_token") or "")
        if access_token and self._client.userinfo_url:
            try:
                account = self._client.userinfo(access_token)
                # 只记字段名不记值：便于按平台实际命名调整字段映射
                log.info("userinfo 字段：%s", sorted(account) if account else "(空)")
            except Exception as exc:  # noqa: BLE001
                log.warning("userinfo 失败（不影响登录）：%s", exc)
        elif not access_token:
            log.warning("平台未返回 access_token，跳过 userinfo（将拿不到 ai_token）")

        # 业务令牌（AI token，调中继的 sk-... 凭据）：按契约由 userinfo
        # 的 ai_token 字段下发；/oauth/token 只返回标准凭证字段。
        token = str(account.get(cfg.USERINFO_AI_TOKEN_FIELD) or "")
        if not token:
            self._settle_login(loopback, {
                "ok": False, "error": "no_token",
                "message": "平台未返回业务令牌",
                "detail": "userinfo 缺少 ai_token 字段",
            })
            return

        # 手机号 / 中继域名：复用 refresh_models 同款推导。
        # 中继域名只来自内置默认 + endpoints.json/env 显式覆盖 + userinfo
        # 下发（resolve_relay），不读取平台 /api/status 的宣告域名。
        phone, relay_base, relay_source = self._derive(account)
        log.info("中继域名解析：%s（来源 %s）", relay_base, relay_source)

        # 模型名单：唯一来源 = 中继 /v1/models（每项自带 model_type），
        # 无 userinfo 兜底。拉取失败不阻断登录（令牌已到手）：models=None
        # 时 ensure 只写令牌/域名，不碰现存模型列表。
        models: Optional[list[str]] = None
        model_types: Optional[dict[str, int]] = None
        context_windows: Optional[dict[str, int]] = None
        fetch_warning = ""
        try:
            models, model_types, context_windows = fetch_relay_models(relay_base, token)
        except OAuthError as exc:
            log.warning("登录后 /v1/models 拉取失败，模型列表保持现状：%s", exc)
            fetch_warning = "模型列表拉取失败，可稍后用「刷新可用模型」重试"

        payload = {
            "token": token,
            "access_token": access_token,
            "refresh_token": str(tokens.get("refresh_token") or ""),
            "expires_at": (
                int(time.time()) + int(tokens.get("expires_in") or 0)
                if tokens.get("expires_in") else 0
            ),
            "account": {
                "phone": phone,
                "balance": account.get("balance"),
                "models": models or [],
                "model_types": model_types or {},
                "raw": {k: v for k, v in account.items()
                        if k not in (cfg.USERINFO_MODELS_FIELD,
                                     cfg.USERINFO_PHONE_FIELD)},
            },
            "relay_base": relay_base,
            "relay_source": relay_source,
        }
        self._store.save(payload)

        if self._on_login is not None:
            try:
                self._on_login(access_token)
            except Exception:  # noqa: BLE001 — telemetry must never fail login
                log.debug("login report callback failed")

        # 落地到 DeepTutor：写业务令牌 + 中继域名 + 模型列表。
        # models 来自中继 /v1/models（网关当前暴露的全量名单，每项自带
        # model_type），catalog 按 model_type 权威分流：对话模型进
        # llm/task、向量模型进 embedding、图像/视频各归其位、重排序丢弃；
        # 缺类型的模型回退名称启发式。models=None（拉取失败）时不碰列表。
        try:
            ensure_tokengine_catalog(
                home=self._home, api_key=token, base_url=relay_base,
                models=models, model_types=model_types,
                model_context_windows=context_windows,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("write model_catalog failed")
            self._settle_login(loopback, {
                "ok": True, "token": token, "models": models or [], "phone": phone,
                "relay_base": relay_base, "message": "令牌已获取",
                "warning": f"令牌已获取，但写入 ThinkBuddy 配置失败：{exc}",
            })
            return

        log.info("login completed for %s with %d model(s) @ %s",
                 phone or "?", len(models) if models else 0, relay_base)
        result = {
            "ok": True, "token": token, "models": models or [],
            "phone": phone, "relay_base": relay_base, "account": self.account(),
        }
        if fetch_warning:
            result["warning"] = fetch_warning
        self._settle_login(loopback, result)

    def wait_done(self, timeout: float) -> dict[str, Any]:
        """门控等待登录完成；超时返回当前未完成状态。

        **消费语义**：返回结果后会重置完成标志，使下一次调用阻塞到
        **下一次**尝试结束。否则调用方（bootstrap 的重试循环）会在失败后
        立刻再次拿到同一个失败结果，形成忙等。
        """
        if not self._done.wait(timeout):
            return {"ok": False, "error": "timeout"}
        result = dict(self._result)
        self._done.clear()
        return result

    def skip(self) -> None:
        """用户选择『稍后再说』：结束门控放行（不写任何配置）。"""
        self._finalize({"ok": False, "error": "skipped",
                        "message": "已跳过登录", "detail": ""})

    def last_error(self) -> dict[str, Any]:
        """最近一次登录尝试的结果（供 UI 展示真实失败原因）。"""
        return dict(self._result)

    def pending_url(self) -> Optional[str]:
        return self._pending_url

    # -- 退出 ------------------------------------------------------------ #
    def logout(self) -> dict[str, Any]:
        payload = self._store.load()
        token = str(payload.get("token") or "")
        access = str(payload.get("access_token") or "")
        refresh = str(payload.get("refresh_token") or "")
        machine_id = self._store.machine_id()

        # 平台 /oauth/revoke 的实现（controller/oauth_provider.go::OAuthRevoke）是：
        #   先用 JWT 解出用户；只有拿到 userID 才会吊销「绑设备的业务令牌」。
        # 业务令牌（sk-...）不是 JWT，平台无法从它反查用户 → 只传它等于没吊销。
        # 所以必须把 access_token 一并送过去；refresh_token 由平台按值吊销。
        for candidate in (access, refresh):
            if candidate:
                try:
                    self._client.revoke(candidate, machine_id)
                except Exception:  # noqa: BLE001
                    pass
        if not access and token:
            # 没有 access_token（例如旧版落盘数据）时退而求其次，至少试一次业务令牌
            try:
                self._client.revoke(token, machine_id)
            except Exception:  # noqa: BLE001
                pass

        self._store.clear()

        # 清残留的登录等待状态（退出后必须停在门控页，直到一次全新登录）。
        # 上一次登录结果若无人消费——典型场景：应用内「切换账号」菜单再次
        # 登录成功时，会话主循环正在等退出信号而非 wait_done——_done 会保持
        # 置位并留着一份陈旧的 {"ok": True}。退出登录后门控等待 wait_done()
        # 会立刻拿到它直接放行，表现为「退出后闪回应用、根本不停在登录页」
        # （2026-09-18 事故根因：注销 7ms 后 navigating 回应用 → 401 僵尸会话）。
        # 同时清掉 _pending_*：注销瞬间若还有在途登录，其回调会因缺
        # verifier 得到 session_lost 失败结果，无法伪造出陈旧成功。
        self._pending_url = None
        self._pending_verifier = None
        self._pending_state = None
        self._result = {"ok": False, "error": "not_started"}
        self._done.clear()

        # 摘除我们写进 DeepTutor model_catalog 的 Tokengine 连接/配置，
        # 让应用不再拿已吊销的 token 去请求（"移除 catalog 连接"）。
        try:
            remove_tokengine_catalog(self._home, token=token)
            detached = True
        except Exception:  # noqa: BLE001
            log.exception("退出登录时摘除 catalog 失败")
            detached = False

        log.info("logged out (catalog detached=%s)", detached)
        return {"ok": True}
