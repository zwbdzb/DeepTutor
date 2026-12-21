# -*- coding: utf-8 -*-
"""文件隧道 · 工作区生成文件虚拟路径（``/__tb_workspace/``）测试。

运行：
    cd desktop-shell && .venv/Scripts/python.exe tools/test_relay_workspace_tunnel.py

协议约定（手机端 ⇄ 桌面端）：

    GET {base}/relay/http
    X-Relay-Path: /__tb_workspace/<workspace_id>/outputs/<relative_path>   （整条路径百分号编码）
    Authorization: Bearer <phone ticket>

桌面端把它映射到 ``<WORKSPACE_HOME>/data/user/workspaces/<ws_id>/outputs/<rel>``，
不走可访问目录白名单（白名单为空也可用），但必须通过 ``remote.file`` 授权，
且只允许 ``outputs/`` 之内的普通相对路径。

脚本式测试（复用 test_relay_m2m3.py 的帧级 harness，导入它不会自动跑 main）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))  # _fake_ws.py / test_relay_m2m3.py

import test_relay_m2m3 as base  # noqa: E402
from test_relay_m2m3 import (  # noqa: E402
    Capture,
    StubTickets,
    _AllowAll,
    _collect_body,
    _decode,
)
from desktop.relay.file_tunnel import (  # noqa: E402
    LIST_CONTENT_TYPE,
    MAX_CHUNK_BYTES,
    RESPONSE_HEADER_WHITELIST,
    WORKSPACE_PATH_PREFIX,
    FileTunnel,
    ScopeAuthorizer,
    TunnelError,
    default_workspaces_root,
    is_workspace_virtual_path,
    resolve_workspace_request,
)

WS_ID = "ws_270fa4f1ffff5cfd938eb090972a208c"
OTHER_WS = "ws_11111111111111111111111111111111"
REL_DIR = "outputs/chat/unified_1797851753519_1b89416d/turn_1797851767480_efccfaa990"
# 同时含中文与空格：客户端编码后会出现 %E9... 与 %20
FILE_NAME = "银川旅行攻略 3天2晚 冬季版.docx"
REL_FILE = REL_DIR + "/" + FILE_NAME
SMALL_NAME = "tiny 笔记.txt"
SMALL_REL = REL_DIR + "/" + SMALL_NAME
SMALL_BYTES = "第一行\n第二行 with spaces\n".encode("utf-8")
# 600 KiB+：跨 3 个 256 KiB 块，覆盖 credit/ack 分块
BIG_BYTES = ("银川旅行攻略 3 天 2 晚 · 冬季版\n".encode("utf-8") * 4000) + os.urandom(
    600 * 1024
)

_sid_counter = {"n": 0}


def _next_sid() -> str:
    _sid_counter["n"] += 1
    return "wrk%013d" % _sid_counter["n"]


def encode_path(path: str) -> str:
    """模拟手机端 RelayPathCodec.encode：百分号编码，斜杠保留。"""
    return urllib.parse.quote(path, safe="/")


def virtual_path(rel: str, ws_id: str = WS_ID) -> str:
    return f"{WORKSPACE_PATH_PREFIX}/{ws_id}/{rel}"


class WorkspaceHarness(base.TunnelHarness):
    """与 TunnelHarness 相同的收帧/驱动能力，额外注入临时工作区根。"""

    def __init__(
        self,
        roots,
        workspaces_root,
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
        ws_provider = (
            workspaces_root
            if callable(workspaces_root)
            else (lambda: str(workspaces_root))
        )
        self.tunnel = FileTunnel(
            send_to_relay=self._send,
            tickets=self.tickets,
            roots_provider=roots_provider,
            workspaces_root_provider=ws_provider,
            http_base_provider=lambda: "http://127.0.0.1:1",
            authorizer=authorizer or _AllowAll(),
            chunk_size=chunk_size,
        )


def build_fixture(tmp: Path) -> dict:
    workspaces_root = tmp / "home" / "data" / "user" / "workspaces"
    ws_dir = workspaces_root / WS_ID
    out_dir = ws_dir / REL_DIR
    out_dir.mkdir(parents=True)
    target = out_dir / FILE_NAME
    target.write_bytes(BIG_BYTES)
    (out_dir / SMALL_NAME).write_bytes(SMALL_BYTES)
    (out_dir / ".hidden.docx").write_text("hidden", encoding="utf-8")
    # 工作区内部但 outputs 之外的文件（绝不能通过虚拟路径读到）
    (ws_dir / "secret.txt").write_text("WS_ROOT_SECRET", encoding="utf-8")
    (ws_dir / ".deeptutor").mkdir()
    (ws_dir / ".deeptutor" / "x.json").write_text("DOT_SECRET", encoding="utf-8")
    (workspaces_root / "secret.txt").write_text("ROOT_SECRET", encoding="utf-8")
    other_out = workspaces_root / OTHER_WS / "outputs"
    other_out.mkdir(parents=True)
    (other_out / "other.docx").write_text("OTHER_WS_SECRET", encoding="utf-8")
    return {
        "workspaces_root": workspaces_root,
        "ws_dir": ws_dir,
        "out_dir": out_dir,
        "target": target,
        "small": out_dir / SMALL_NAME,
    }


def _download_all(h: base.TunnelHarness, sid: str, *, max_acks: int = 200) -> list[dict]:
    """逐块发 credit 直到该 sid 收到 ``last:true``（支持多块 body，m2m3 的
    ``_read_until_last`` 只适用于单块应答）。"""
    got: list[dict] = []
    for _ in range(max_acks):
        h.ack(sid, MAX_CHUNK_BYTES)
        need = len(got) + 1
        deadline = time.monotonic() + 5.0
        while True:
            with h.cond:
                bodies = [
                    f
                    for f in h.frames
                    if f.get("sid") == sid and f.get("type") == "relay.http.res.body"
                ]
            if len(bodies) >= need:
                got = bodies
                break
            if time.monotonic() >= deadline:
                raise AssertionError(f"没等到新的 body 帧（已有 {len(bodies)} 个）")
            time.sleep(0.005)
        if got[-1].get("last"):
            return got
    raise AssertionError("ack 次数超上限仍未结束")


def _expect_err(
    h: base.TunnelHarness,
    path: str,
    *,
    code: str = "path_not_allowed",
    method: str = "GET",
    headers=None,
    actor=None,
    sid: str | None = None,
) -> dict:
    sid = sid or _next_sid()
    h.req(sid, path, method=method, headers=headers, actor=actor)
    err = h.wait_for(lambda f: f.get("sid") == sid and f.get("type") == "relay.http.err")
    assert err["code"] == code, f"path={path!r} 期望 code={code} 实际 {err}"
    assert not any(
        f.get("type") == "relay.http.res" and f.get("sid") == sid for f in h.frames
    ), f"被拒路径不应发 res 头帧：{path!r}"
    h.wait_done(sid)
    return err


# --------------------------------------------------------------------------- #
# 纯函数：前缀识别 / 路径解析
# --------------------------------------------------------------------------- #
def test_virtual_prefix_detection() -> None:
    assert is_workspace_virtual_path("/__tb_workspace/ws_a/outputs/x.docx") is True
    assert is_workspace_virtual_path("/__tb_workspace") is True
    assert is_workspace_virtual_path("/__tb_workspace/") is True
    assert (
        is_workspace_virtual_path(
            "/__tb_workspace/ws_a/outputs/%E9%93%B6%E5%B7%9D%20a.docx"
        )
        is True
    )
    # 编码后的前缀（%5f → _）解码一次后同样识别
    assert is_workspace_virtual_path("/%5f_tb_workspace/ws_a/outputs/x") is True
    # 只认精确前缀：兄弟命名空间、普通路径、大小写不同都不算
    assert is_workspace_virtual_path("/__tb_workspace_evil/ws_a/outputs/x") is False
    assert is_workspace_virtual_path("/C:/Users/a/b.txt") is False
    assert is_workspace_virtual_path("/__TB_WORKSPACE/ws_a/outputs/x") is False
    assert is_workspace_virtual_path("") is False
    assert is_workspace_virtual_path("/data/__tb_workspace/ws_a/outputs/x") is False


def test_resolve_workspace_request_rules() -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        fx = build_fixture(tmp)
        ws_root = str(fx["workspaces_root"])
        target_real = os.path.realpath(fx["target"])

        # 合法：整条编码 / 未编码中文 / 空格 / 未编码空格都能解到同一真实文件
        for form in (
            encode_path(virtual_path(REL_FILE)),
            virtual_path(REL_FILE),
            virtual_path(REL_FILE.replace(" ", "%20")),
        ):
            real = resolve_workspace_request(form, ws_root)
            assert os.path.normcase(real) == os.path.normcase(target_real), (form, real)
        assert resolve_workspace_request(
            encode_path(virtual_path(REL_DIR)), ws_root
        ) == os.path.realpath(fx["out_dir"])

        # 失败统一 path_not_allowed，message 不含本机绝对路径 / 机密文件名
        bad_paths = [
            "",  # 空
            "/",  # 普通绝对路径但不是虚拟前缀
            WORKSPACE_PATH_PREFIX,  # /__tb_workspace
            WORKSPACE_PATH_PREFIX + "/",  # /__tb_workspace/
            virtual_path(""),  # ws_x/ 之后为空
            f"{WORKSPACE_PATH_PREFIX}/{WS_ID}",  # 缺相对路径
            f"{WORKSPACE_PATH_PREFIX}/{WS_ID}/",  # 相对路径为空
            virtual_path("outputs"),  # 没有 outputs/ 前缀
            virtual_path("outputs/"),  # 空段
            virtual_path("Outputs/chat/a.docx"),  # 大小写不符（精确小写）
            virtual_path("secret.txt"),  # outputs 之外的工作区文件
            virtual_path(".deeptutor/x.json"),  # 隐藏内部目录
            virtual_path("outputs/../secret.txt"),  # 词法穿越
            virtual_path("../secret.txt"),
            virtual_path("outputs/chat/../../secret.txt"),
            virtual_path("outputs/chat/../.deeptutor/x.json"),
            virtual_path("outputs/chat/.."),
            virtual_path("outputs/./chat/a.docx"),
            virtual_path("outputs//chat/a.docx"),
            virtual_path("outputs/chat/"),  # 尾斜杠（空段）
            virtual_path("outputs/chat\\..\\..\\secret.txt"),
            virtual_path("outputs/chat%5c..%5csecret.txt"),
            virtual_path("outputs/C:/Windows/win.ini"),
            virtual_path("outputs/chat/../../../../Windows/win.ini"),
            virtual_path("outputs/chat/%2e%2e/%2e%2e/%2e%2e/secret.txt"),
            virtual_path("outputs/chat/%2E%2E/secret.txt"),
            virtual_path("outputs/chat/%2e%2e%2f%2e%2e%2fsecret.txt"),
            virtual_path("outputs/chat/%2e%2e%5csecret.txt"),
            virtual_path("outputs/chat/a%00.docx"),
            virtual_path("outputs/chat/a%0ab.docx"),
            virtual_path("outputs/chat/a%7fb.docx"),
            virtual_path("outputs/CON"),
            virtual_path("outputs/chat/NUL"),
            virtual_path("outputs/chat/nul.txt"),
            virtual_path("outputs/chat/COM1.log"),
            virtual_path("outputs/chat/LPT9"),
            virtual_path("outputs/chat/.. /secret.txt"),  # 段尾空格
            virtual_path("outputs/chat/.../secret.txt"),  # 段尾点
            virtual_path("outputs/chat/..%20/secret.txt"),
            virtual_path("outputs/chat/..%2e/secret.txt"),
            # 非法 workspace_id
            "/__tb_workspace//outputs/x.docx",
            "/__tb_workspace/../secret.txt",
            "/__tb_workspace/../ws_other/outputs/x.docx",
            f"/__tb_workspace/{WS_ID}/../{OTHER_WS}/outputs/other.docx",
            f"/__tb_workspace/{WS_ID}/outputs/../../{OTHER_WS}/outputs/other.docx",
            f"/__tb_workspace/{WS_ID}:stream/outputs/x",
            "/__tb_workspace/C:/Windows/outputs/x",
            "/__tb_workspace/.ws/outputs/x",
            "/__tb_workspace/ws_/outputs/x",
            "/__tb_workspace/ws_.hidden/outputs/x",
            "/__tb_workspace/ws_a.b/outputs/x",
            "/__tb_workspace/ws_a b/outputs/x",
            "/__tb_workspace/ws_" + "a" * 65 + "/outputs/x",
            "/__tb_workspace/xs_0123/outputs/x",
            f"/__tb_workspace/ws_ok%2f..%2f{OTHER_WS}/outputs/other.docx",
            "/__tb_workspace/UNC//server/share/outputs/x",
            "/__tb_workspace/ws_a/%5c%5cserver%5cshare%5coutputs%5cx",
        ]
        for bad in bad_paths:
            try:
                resolve_workspace_request(bad, ws_root)
            except TunnelError as exc:
                assert exc.code == "path_not_allowed", (bad, exc.code, exc.message)
                msg = exc.message
                assert tmp_str not in msg and ws_root not in msg, (bad, msg)
                assert ws_root.replace("\\", "/") not in msg, (bad, msg)
                assert "SECRET" not in msg, (bad, msg)
                assert tmp.name not in msg, (bad, msg)
            else:
                raise AssertionError(f"不应放行：{bad!r}")

        # 工作区根配置非法 / 不存在 → path_not_allowed（message 不含路径）
        valid = encode_path(virtual_path(SMALL_REL))
        for bad_root in (
            "",
            "   ",
            "relative/workspaces",
            str(tmp / "no-such-home"),
            os.path.join(str(tmp), "home", "data", "user", "workspaces", WS_ID, "outputs", "x.docx"),
        ):
            try:
                resolve_workspace_request(valid, bad_root)
            except TunnelError as exc:
                assert exc.code == "path_not_allowed", (bad_root, exc)
                assert "工作区目录不可用" in exc.message, exc.message
                assert tmp_str not in exc.message, exc.message
            else:
                raise AssertionError(f"非法工作区根不应放行：{bad_root!r}")


# --------------------------------------------------------------------------- #
# 帧级：白名单为空时下载 / 分块 / Range / HEAD / 列目录
# --------------------------------------------------------------------------- #
def test_workspace_full_download_with_empty_whitelist() -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        fx = build_fixture(tmp)
        encoded = encode_path(virtual_path(REL_FILE))
        assert "%E9%93%B6" in encoded and "%20" in encoded, encoded
        assert "%2F" not in encoded, "斜杠由客户端保留不编码"

        with Capture() as cap:
            h = WorkspaceHarness([], str(fx["workspaces_root"]))
            sid = _next_sid()
            h.req(sid, encoded)
            head = h.wait_for(
                lambda f: f.get("sid") == sid and f.get("type") == "relay.http.res"
            )
            assert head["seq"] == 1 and head["status"] == 200, head
            headers = head["headers"]
            assert all(k == k.lower() for k in headers), headers
            assert set(headers) <= set(RESPONSE_HEADER_WHITELIST), headers
            assert (
                headers["content-type"]
                == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            ), headers
            assert headers["content-length"] == str(len(BIG_BYTES)), headers
            assert headers["accept-ranges"] == "bytes", headers

            body_frames = _download_all(h, sid)
            assert len(body_frames) >= 3, "600 KiB+ 应分至少 3 块发送"
            rejoined = b"".join(_decode(f) for f in body_frames)
            assert rejoined == BIG_BYTES, "下载字节必须与原文逐字节一致"
            assert body_frames[-1]["last"] is True
            assert all(f["bytes"] == len(_decode(f)) for f in body_frames)
            assert all(len(_decode(f)) <= MAX_CHUNK_BYTES for f in body_frames)
            # seq 从 2 连续递增（头帧 seq=1）
            assert [f["seq"] for f in body_frames] == list(
                range(2, 2 + len(body_frames))
            ), [f["seq"] for f in body_frames]
            assert not any(f.get("type") == "relay.http.err" for f in h.frames)
            h.wait_done(sid)

        logs = cap.text()
        assert "文件隧道整体禁用" in logs, logs
        assert WORKSPACE_PATH_PREFIX + "/" in logs, logs
        assert f"发送文件 {FILE_NAME}" in logs, logs
        assert "发出 body seq=2" in logs, logs

        # 小文件（单块）+ 中文 txt：content-type 与字节同样正确
        with Capture():
            h2 = WorkspaceHarness([], str(fx["workspaces_root"]))
            sid2 = _next_sid()
            h2.req(sid2, encode_path(virtual_path(SMALL_REL)))
            head2, body2 = _collect_body(h2, sid2)
            assert head2["status"] == 200 and body2 == SMALL_BYTES
            assert head2["headers"]["content-type"].startswith("text/plain"), head2
            h2.wait_done(sid2)


def test_workspace_range_head_and_listing() -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        fx = build_fixture(tmp)
        ws_root = str(fx["workspaces_root"])
        size = len(BIG_BYTES)

        with Capture():
            h = WorkspaceHarness([], ws_root)

            # 206 Partial Content
            sid1 = _next_sid()
            h.req(
                sid1,
                encode_path(virtual_path(REL_FILE)),
                headers={"Range": "bytes=1024-2047"},
            )
            head1, body1 = _collect_body(h, sid1)
            assert head1["status"] == 206, head1
            assert head1["headers"]["content-range"] == f"bytes 1024-2047/{size}", head1
            assert head1["headers"]["content-length"] == "1024", head1
            assert body1 == BIG_BYTES[1024:2048]
            h.wait_done(sid1)

            # 416 Range Not Satisfiable
            sid2 = _next_sid()
            h.req(
                sid2,
                encode_path(virtual_path(REL_FILE)),
                headers={"range": f"bytes={size + 10}-"},
            )
            head2 = h.wait_for(
                lambda f: f.get("sid") == sid2 and f.get("type") == "relay.http.res"
            )
            assert head2["status"] == 416, head2
            assert head2["headers"]["content-range"] == f"bytes */{size}", head2
            assert head2["headers"]["content-length"] == "0", head2
            last2 = h.wait_for(
                lambda f: f.get("sid") == sid2 and f.get("type") == "relay.http.res.body"
            )
            assert last2["seq"] == 2 and last2["bytes"] == 0 and last2["last"] is True
            h.wait_done(sid2)

            # 后缀区间
            sid3 = _next_sid()
            h.req(
                sid3,
                encode_path(virtual_path(SMALL_REL)),
                headers={"Range": "bytes=-5"},
            )
            head3, body3 = _collect_body(h, sid3)
            assert head3["status"] == 206, head3
            assert head3["headers"]["content-range"] == f"bytes {len(SMALL_BYTES) - 5}-{len(SMALL_BYTES) - 1}/{len(SMALL_BYTES)}"
            assert body3 == SMALL_BYTES[-5:]
            h.wait_done(sid3)

            # HEAD：200 + 头 + 零字节 last:true
            sid4 = _next_sid()
            h.req(sid4, encode_path(virtual_path(REL_FILE)), method="HEAD")
            head4 = h.wait_for(
                lambda f: f.get("sid") == sid4 and f.get("type") == "relay.http.res"
            )
            assert head4["status"] == 200 and head4["headers"]["content-length"] == str(size), head4
            last4 = h.wait_for(
                lambda f: f.get("sid") == sid4 and f.get("type") == "relay.http.res.body"
            )
            assert last4["seq"] == 2 and last4["bytes"] == 0 and last4["last"] is True, last4
            h.assert_no_new_frames(len(h.frames), 0.15)
            h.wait_done(sid4)

            # 列目录（虚拟路径指向 outputs/chat/... 目录）
            def listing(path_param: str, sid: str) -> dict:
                h.req(sid, path_param)
                head, body = _collect_body(h, sid)
                assert head["status"] == 200, head
                assert head["headers"]["content-type"] == LIST_CONTENT_TYPE, head["headers"]
                assert head["headers"]["content-length"] == str(len(body)), head["headers"]
                assert set(head["headers"]) <= set(RESPONSE_HEADER_WHITELIST)
                h.wait_done(sid)
                return json.loads(body.decode("utf-8"))

            payload = listing(
                encode_path(virtual_path(REL_DIR)) + "?__tb_list=1", _next_sid()
            )
            assert set(payload) == {"path", "truncated", "entries"}, payload
            assert os.path.normcase(payload["path"]) == os.path.normcase(
                os.path.realpath(fx["out_dir"])
            ), payload["path"]
            names = [e["name"] for e in payload["entries"]]
            assert names == sorted(names), names
            assert FILE_NAME in names and SMALL_NAME in names, names
            assert ".hidden.docx" not in names, names
            entry = next(e for e in payload["entries"] if e["name"] == FILE_NAME)
            assert entry["type"] == "file" and entry["size"] == size, entry

            payload_h = listing(
                encode_path(virtual_path(REL_DIR)) + "?__tb_list=1&__tb_hidden=1",
                _next_sid(),
            )
            names_h = [e["name"] for e in payload_h["entries"]]
            assert ".hidden.docx" in names_h, names_h

            # 列目录的虚拟路径同样受边界校验：outputs 之外 / 工作区根 → path_not_allowed
            _expect_err(
                h, encode_path(virtual_path("")) + "?__tb_list=1", code="path_not_allowed"
            )
            _expect_err(
                h,
                encode_path(virtual_path(".deeptutor")) + "?__tb_list=1",
                code="path_not_allowed",
            )
            # 指向文件的虚拟列出请求 → path_not_a_directory
            _expect_err(
                h,
                encode_path(virtual_path(REL_FILE)) + "?__tb_list=1",
                code="path_not_a_directory",
            )
            # 不存在目录 → path_not_found
            _expect_err(
                h,
                encode_path(virtual_path(REL_DIR + "/no-such-dir")) + "?__tb_list=1",
                code="path_not_found",
            )


# --------------------------------------------------------------------------- #
# 安全拒绝（帧级）：全部 path_not_allowed 且 message 不泄露路径
# --------------------------------------------------------------------------- #
def test_workspace_security_rejections() -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        fx = build_fixture(tmp)
        ws_root = str(fx["workspaces_root"])
        ws = WS_ID

        bad_paths = [
            # 词法穿越
            f"/__tb_workspace/{ws}/../secret.txt",
            f"/__tb_workspace/{ws}/outputs/../secret.txt",
            f"/__tb_workspace/{ws}/outputs/chat/../../secret.txt",
            f"/__tb_workspace/{ws}/outputs/chat/../../../../secret.txt",
            f"/__tb_workspace/../{ws}/outputs/other.docx",
            f"/__tb_workspace/{ws}/../{OTHER_WS}/outputs/other.docx",
            # 编码穿越（%2e%2e / %2f / %5c / 大写 / 混合）
            f"/__tb_workspace/{ws}/outputs/chat/%2e%2e/%2e%2e/%2e%2e/secret.txt",
            f"/__tb_workspace/{ws}/outputs/chat/%2E%2E/secret.txt",
            f"/__tb_workspace/{ws}/outputs/chat/%2e%2e%2f%2e%2e%2fsecret.txt",
            f"/__tb_workspace/{ws}/outputs/chat%5c..%5c..%5csecret.txt",
            f"/__tb_workspace/{ws}/outputs/chat/%5c%5cserver%5cshare%5csecret.txt",
            f"/__tb_workspace/{ws}/outputs/chat/..%20/secret.txt",
            f"/__tb_workspace/%2e%2e/secret.txt",
            # outputs 之外的工作区内部文件
            f"/__tb_workspace/{ws}/secret.txt",
            f"/__tb_workspace/{ws}/.deeptutor/x.json",
            f"/__tb_workspace/{ws}/outputs/../secret.txt",
            f"/__tb_workspace/{ws}/outputs/../.deeptutor/x.json",
            f"/__tb_workspace/{ws}/Outputs/chat/x.docx",
            # 非法 workspace_id / 空路径
            "/__tb_workspace/",
            WORKSPACE_PATH_PREFIX,
            "/__tb_workspace//outputs/x",
            f"/__tb_workspace/{ws}",
            f"/__tb_workspace/{ws}/outputs",
            f"/__tb_workspace/{ws}/outputs/",
            "/__tb_workspace/ws_/outputs/x",
            "/__tb_workspace/.ws/outputs/x",
            f"/__tb_workspace/{ws}.x/outputs/x",
            "/__tb_workspace/ws_a:b/outputs/x",
            "/__tb_workspace/C:/Windows/outputs/x",
            f"/__tb_workspace/{ws}/outputs/C:/Windows/win.ini",
            "/__tb_workspace/ws_ok%2f..%2fws_other/outputs/other.docx",
            # Windows 设备名 / 尾点尾空格 / 控制字符
            f"/__tb_workspace/{ws}/outputs/CON",
            f"/__tb_workspace/{ws}/outputs/chat/nul.txt",
            f"/__tb_workspace/{ws}/outputs/chat/COM1",
            f"/__tb_workspace/{ws}/outputs/chat/.../secret.txt",
            f"/__tb_workspace/{ws}/outputs/chat/a%00.docx",
            f"/__tb_workspace/{ws}/outputs/chat/a%0a.docx",
        ]

        with Capture() as cap:
            h = WorkspaceHarness([], ws_root)
            for bad in bad_paths:
                err = _expect_err(h, bad)
                msg = err["message"]
                assert msg.startswith("path_not_allowed"), (bad, msg)
                assert tmp_str not in msg and ws_root not in msg, (bad, msg)
                assert tmp_str.replace("\\", "/") not in msg, (bad, msg)
                assert "secret" not in msg.lower() and "SECRET" not in msg, (bad, msg)

            logs = cap.text()
            assert "WS_ROOT_SECRET" not in logs and "DOT_SECRET" not in logs
            assert "ROOT_SECRET" not in logs and "OTHER_WS_SECRET" not in logs
            # 被拒路径的绝对路径不进日志（日志里只可能有 "不在可访问目录内" 等固定文案）
            assert tmp_str not in logs, logs

        # 文件 / 工作区不存在 → path_not_found（由 _serve_file 的 os.stat 自然给出）
        with Capture():
            h2 = WorkspaceHarness([], ws_root)
            for missing in (
                encode_path(virtual_path(REL_DIR + "/missing.docx")),
                encode_path(virtual_path("outputs/other.docx", ws_id="ws_doesnotexist")),
            ):
                err = _expect_err(h2, missing, code="path_not_found")
                assert tmp_str not in err["message"] and ws_root not in err["message"]
            # 双重编码 %252e%252e：只解一次 → 字面量段名 "%2e%2e"，仍在 outputs 内，
            # 不会变成 ".." 逃逸；文件不存在 → path_not_found，绝不下发 secret 内容
            double_enc = (
                f"/__tb_workspace/{WS_ID}/outputs/chat/%252e%252e/%252e%252e/secret.txt"
            )
            err_d = _expect_err(h2, double_enc, code="path_not_found")
            assert "SECRET" not in err_d["message"]
            assert not any("SECRET" in json.dumps(f) for f in h2.frames)

        # 工作区根不存在 / 为 provider 异常 / provider 返回空 → path_not_allowed，且不泄露
        class _BoomProvider:
            def __call__(self) -> str:
                raise RuntimeError("boom at C:/Users/very-secret-dir")

        for provider in (
            lambda: str(tmp / "no-such-home"),
            lambda: "",
            lambda: None,
            _BoomProvider(),
        ):
            with Capture() as cap_bad:
                h3 = WorkspaceHarness([], provider)
                err3 = _expect_err(h3, encode_path(virtual_path(SMALL_REL)))
                assert "工作区目录不可用" in err3["message"], err3
                assert tmp_str not in err3["message"]
                assert "very-secret-dir" not in err3["message"]
                assert "boom" not in cap_bad.text().lower(), cap_bad.text()


# --------------------------------------------------------------------------- #
# 授权：虚拟路径仍必须通过 remote.file
# --------------------------------------------------------------------------- #
def test_workspace_authorization() -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        fx = build_fixture(tmp)
        ws_root = str(fx["workspaces_root"])
        good_path = encode_path(virtual_path(SMALL_REL))

        def fetch_denied(base_url, token, timeout):
            return {"p9": frozenset({"chat"})}

        def fetch_allowed(base_url, token, timeout):
            return {"p1": frozenset({"remote.file"})}

        with Capture() as cap:
            # 1) 回落配对列表无 remote.file：即使白名单为空、路径完全合法也拒绝
            tickets = StubTickets()
            denied = ScopeAuthorizer(
                tickets,
                http_base_provider=lambda: "https://relay.test",
                fetch=fetch_denied,
            )
            h = WorkspaceHarness([], ws_root, tickets=tickets, authorizer=denied)
            actor = {"account": "a", "role": "phone", "phoneId": "p9"}
            err = _expect_err(h, good_path, actor=actor)
            assert err["message"] == "path_not_allowed: 无 remote.file 授权", err
            # 2) 授权判定在路径解析之前：非法虚拟路径 + 无权限 actor → 仍报无授权
            err_bad = _expect_err(h, "/__tb_workspace/../secret.txt", actor=actor)
            assert err_bad["message"] == "path_not_allowed: 无 remote.file 授权", err_bad
            # 3) actor.scopes 明确没有 remote.file
            err_scope = _expect_err(
                h, good_path, actor={"scopes": ["chat"], "phoneId": "p1"}
            )
            assert err_scope["message"] == "path_not_allowed: 无 remote.file 授权"
            # 4) 非 dict actor（如字符串）→ 拒绝（TunnelHarness.req 会把 None 换成默认 actor，
            #    这里直接用非 dict 值验证 ScopeAuthorizer fail closed）
            sid = _next_sid()
            h.req(sid, good_path, actor="not-a-dict")
            err_nd = h.wait_for(
                lambda f: f.get("sid") == sid and f.get("type") == "relay.http.err"
            )
            assert err_nd["message"] == "path_not_allowed: 无 remote.file 授权", err_nd
            h.wait_done(sid)
            assert "拒绝" in cap.text() and "remote.file" in cap.text()

        # 5) 回落配对列表命中 remote.file → 放行
        with Capture():
            auth_ok = ScopeAuthorizer(
                StubTickets(),
                http_base_provider=lambda: "https://relay.test",
                fetch=fetch_allowed,
            )
            h2 = WorkspaceHarness([], ws_root, authorizer=auth_ok)
            sid2 = _next_sid()
            h2.req(
                sid2,
                good_path,
                actor={"account": "a", "role": "phone", "phoneId": "p1"},
            )
            head, body = _collect_body(h2, sid2)
            assert head["status"] == 200 and body == SMALL_BYTES
            h2.wait_done(sid2)

        # 6) actor 自带 scopes：有 remote.file → 放行（不触发回落拉取）；空 scopes → 拒绝
        with Capture():
            scoped_auth = ScopeAuthorizer(
                StubTickets(),
                http_base_provider=lambda: "https://relay.test",
                fetch=fetch_denied,  # 不走回落；若误触发回落会得到无权限
            )
            h3 = WorkspaceHarness([], ws_root, authorizer=scoped_auth)
            sid3 = _next_sid()
            h3.req(sid3, good_path, actor={"scopes": ["remote.file"]})
            head3, body3 = _collect_body(h3, sid3)
            assert head3["status"] == 200 and body3 == SMALL_BYTES
            h3.wait_done(sid3)
            err_empty = _expect_err(h3, good_path, actor={"scopes": []})
            assert err_empty["message"] == "path_not_allowed: 无 remote.file 授权"


# --------------------------------------------------------------------------- #
# 回归：普通白名单路径 / 启动日志 / 默认 provider / 软链逃逸
# --------------------------------------------------------------------------- #
def test_regression_whitelist_unchanged() -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        fx = build_fixture(tmp)
        ws_root = str(fx["workspaces_root"])
        allowed = tmp / "allowed"
        allowed.mkdir()
        plain = allowed / "普通 文件.txt"
        plain.write_text("hello-whitelist", encoding="utf-8")

        with Capture() as cap:
            # 白名单非空：普通路径照旧可下载 / 列目录
            h = WorkspaceHarness([str(allowed)], ws_root)
            sid1 = _next_sid()
            h.req(sid1, str(plain))
            head1, body1 = _collect_body(h, sid1)
            assert head1["status"] == 200 and body1 == b"hello-whitelist", head1
            h.wait_done(sid1)

            sid2 = _next_sid()
            h.req(sid2, str(allowed) + "?__tb_list=1")
            head2, body2 = _collect_body(h, sid2)
            assert head2["status"] == 200
            assert head2["headers"]["content-type"] == LIST_CONTENT_TYPE
            names = [e["name"] for e in json.loads(body2.decode("utf-8"))["entries"]]
            assert names == ["普通 文件.txt"], names
            h.wait_done(sid2)

            # 白名单非空时虚拟路径同样可用
            sid3 = _next_sid()
            h.req(sid3, encode_path(virtual_path(SMALL_REL)))
            head3, body3 = _collect_body(h, sid3)
            assert head3["status"] == 200 and body3 == SMALL_BYTES
            h.wait_done(sid3)

            # 白名单外普通路径（包括工作区真实绝对路径）仍被白名单拒绝
            err_out = _expect_err(h, str(fx["target"]))
            assert "不在可访问目录内" in err_out["message"], err_out
            assert tmp_str not in err_out["message"]

            logs = cap.text()
            assert "文件隧道可访问目录 1 个" in logs, logs
            assert WORKSPACE_PATH_PREFIX + "/" in logs, logs

        # 白名单为空：普通路径仍报「未配置可访问目录」
        with Capture():
            h2 = WorkspaceHarness([], ws_root)
            err_plain = _expect_err(h2, str(plain))
            assert "未配置可访问目录" in err_plain["message"], err_plain
            # 而虚拟路径不受影响
            sid4 = _next_sid()
            h2.req(sid4, encode_path(virtual_path(SMALL_REL)))
            head4, body4 = _collect_body(h2, sid4)
            assert head4["status"] == 200 and body4 == SMALL_BYTES
            h2.wait_done(sid4)


def test_default_workspaces_root_and_startup_logs() -> None:
    from desktop import runtime as rt

    expected = os.path.join(
        str(rt.WORKSPACE_HOME), "data", "user", "workspaces"
    )
    assert default_workspaces_root() == expected, (default_workspaces_root(), expected)
    assert os.path.isabs(default_workspaces_root())

    # 默认 provider（不注入）：读取 WORKSPACE_HOME 布局，不强求目录存在、不抛异常
    with Capture() as cap:
        tunnel = FileTunnel(
            send_to_relay=lambda _text: True,
            tickets=StubTickets(),
            roots_provider=lambda: [],
            http_base_provider=lambda: "http://127.0.0.1:1",
            authorizer=_AllowAll(),
        )
        assert tunnel._workspaces_root() == expected
    logs = cap.text()
    # 旧断言依赖的文案保留
    assert "文件隧道整体禁用" in logs, logs
    # 新增一行虚拟前缀说明
    assert "文件隧道：工作区生成文件虚拟路径 /__tb_workspace/<workspace_id>/outputs/..." in logs, logs

    with Capture() as cap2:
        tunnel2 = FileTunnel(
            send_to_relay=lambda _text: True,
            tickets=StubTickets(),
            roots_provider=lambda: [str(Path(expected).parent)],
            http_base_provider=lambda: "http://127.0.0.1:1",
            authorizer=_AllowAll(),
        )
        assert tunnel2._workspaces_root() == expected
    logs2 = cap2.text()
    assert "文件隧道可访问目录 1 个" in logs2, logs2
    assert WORKSPACE_PATH_PREFIX + "/" in logs2, logs2


def test_workspace_symlink_escape_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        fx = build_fixture(tmp)
        ws_root = fx["workspaces_root"]
        out_dir = fx["out_dir"]
        ws_dir = fx["ws_dir"]

        # 1) outputs 内的软链指向工作区内部 outputs 之外的文件 → realpath 跳出 outputs
        link_file = out_dir / "escape-link.txt"
        # 2) outputs 内的目录软链指向别的目录（如工作区根）
        link_dir = out_dir / "escape-dir"
        # 3) 工作区别名 ws_alias → 其它工作区
        alias_ws = ws_root / "ws_alias"
        made = False
        try:
            os.symlink(str(ws_dir / "secret.txt"), str(link_file))
            os.symlink(str(ws_dir / ".deeptutor"), str(link_dir), target_is_directory=True)
            os.symlink(str(ws_root / OTHER_WS), str(alias_ws), target_is_directory=True)
            made = True
        except (OSError, NotImplementedError):
            made = False
        if not made:
            print("       （当前环境无创建软链权限，跳过软链逃逸用例）")
            return

        with Capture():
            h = WorkspaceHarness([], str(ws_root))
            for bad in (
                encode_path(virtual_path("outputs/chat/unified_1797851753519_1b89416d/turn_1797851767480_efccfaa990/escape-link.txt")),
                encode_path(virtual_path("outputs/chat/unified_1797851753519_1b89416d/turn_1797851767480_efccfaa990/escape-dir/x.json")),
                encode_path(virtual_path("outputs/other.docx", ws_id="ws_alias")),
            ):
                err = _expect_err(h, bad)
                assert tmp_str not in err["message"], (bad, err)
                assert "SECRET" not in json.dumps(h.frames, ensure_ascii=False)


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
