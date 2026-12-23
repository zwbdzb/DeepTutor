import { afterEach, describe, expect, it, vi } from "vitest";

import {
  getRemoteEnabled,
  hasDesktopRelayBridge,
  setRemoteEnabled,
} from "@/lib/desktop-relay";

/**
 * desktop-relay 是设置页与桌面壳 `Api.relay_*` 之间唯一的桥（v2：只暴露远程连接开关）。
 * 这里钉住：桥缺失 → `unavailable`；壳返回失败对象原样透出错误语义；
 * 壳抛异常 → `bridge_error`；坏响应（缺 remote_enabled 布尔）→ `invalid_response`。
 */

type Bridge = {
  relay_get_remote_enabled?: () => unknown;
  relay_set_remote_enabled?: (enabled: boolean) => unknown;
};

function installBridge(api: Bridge) {
  (window as unknown as { pywebview?: { api: Bridge } }).pywebview = { api };
}

afterEach(() => {
  delete (window as unknown as { pywebview?: unknown }).pywebview;
  vi.restoreAllMocks();
});

describe("desktop relay bridge detection", () => {
  it("没有壳桥时两个方法都返回 unavailable", async () => {
    expect(hasDesktopRelayBridge()).toBe(false);
    for (const result of [await getRemoteEnabled(), await setRemoteEnabled(false)]) {
      expect(result.ok).toBe(false);
      if (!result.ok) expect(result.errorCode).toBe("unavailable");
    }
  });

  it("方法不全时不算具备桥，缺失的方法返回 unavailable", async () => {
    installBridge({
      relay_get_remote_enabled: () => ({ ok: true, remote_enabled: true }),
    });
    expect(hasDesktopRelayBridge()).toBe(false);
    const get = await getRemoteEnabled();
    expect(get).toEqual({ ok: true, remoteEnabled: true });
    const set = await setRemoteEnabled(true);
    expect(set.ok).toBe(false);
    if (!set.ok) expect(set.errorCode).toBe("unavailable");
  });

  it("读写两个方法齐备时具备桥（旧配对码方法不再要求）", () => {
    installBridge({
      relay_get_remote_enabled: () => ({ ok: true, remote_enabled: true }),
      relay_set_remote_enabled: () => ({ ok: true, remote_enabled: true }),
    });
    expect(hasDesktopRelayBridge()).toBe(true);
  });
});

describe("remote enabled switch", () => {
  it("读取关/开：snake_case 归一为 remoteEnabled", async () => {
    installBridge({
      relay_get_remote_enabled: vi
        .fn()
        .mockReturnValueOnce({ ok: true, remote_enabled: true })
        .mockReturnValueOnce({ ok: true, remote_enabled: false }),
      relay_set_remote_enabled: () => ({ ok: true, remote_enabled: true }),
    });
    await expect(getRemoteEnabled()).resolves.toEqual({
      ok: true,
      remoteEnabled: true,
    });
    await expect(getRemoteEnabled()).resolves.toEqual({
      ok: true,
      remoteEnabled: false,
    });
  });

  it("写入：把布尔参数传给壳并回显壳返回值", async () => {
    const setFn = vi
      .fn()
      .mockReturnValueOnce({ ok: true, remote_enabled: false })
      .mockReturnValueOnce({ ok: true, remote_enabled: true });
    installBridge({
      relay_get_remote_enabled: () => ({ ok: true, remote_enabled: true }),
      relay_set_remote_enabled: setFn,
    });
    await expect(setRemoteEnabled(false)).resolves.toEqual({
      ok: true,
      remoteEnabled: false,
    });
    await expect(setRemoteEnabled(true)).resolves.toEqual({
      ok: true,
      remoteEnabled: true,
    });
    expect(setFn).toHaveBeenNthCalledWith(1, false);
    expect(setFn).toHaveBeenNthCalledWith(2, true);
  });

  it("壳成功但缺回显时按请求值兜底", async () => {
    installBridge({
      relay_get_remote_enabled: () => ({ ok: true, remote_enabled: true }),
      relay_set_remote_enabled: () => ({ ok: true }),
    });
    await expect(setRemoteEnabled(false)).resolves.toEqual({
      ok: true,
      remoteEnabled: false,
    });
  });

  it("壳返回失败对象：原样透出 error/error_code/status/retryable", async () => {
    installBridge({
      relay_get_remote_enabled: () => ({
        ok: false,
        error: "HTTP 403",
        error_code: "device_mismatch",
        status: 403,
        retryable: false,
      }),
      relay_set_remote_enabled: () => ({
        ok: false,
        error: "网络错误：HTTP 500",
        error_code: "unexpected",
        status: 500,
        retryable: true,
      }),
    });
    await expect(getRemoteEnabled()).resolves.toEqual({
      ok: false,
      error: "HTTP 403",
      errorCode: "device_mismatch",
      status: 403,
      retryable: false,
    });
    await expect(setRemoteEnabled(true)).resolves.toEqual({
      ok: false,
      error: "网络错误：HTTP 500",
      errorCode: "unexpected",
      status: 500,
      retryable: true,
    });
  });

  it("坏响应：读取缺 remote_enabled 布尔值视为 invalid_response（写入按请求值兜底）", async () => {
    installBridge({
      relay_get_remote_enabled: () => ({ ok: true, remote_enabled: "yes" }),
      relay_set_remote_enabled: () => ({ ok: true, remote_enabled: "no" }),
    });
    const get = await getRemoteEnabled();
    expect(get.ok).toBe(false);
    if (!get.ok) expect(get.errorCode).toBe("invalid_response");
    await expect(setRemoteEnabled(true)).resolves.toEqual({
      ok: true,
      remoteEnabled: true,
    });
  });

  it("壳返回非对象视为无效响应", async () => {
    installBridge({
      relay_get_remote_enabled: () => null,
      relay_set_remote_enabled: () => "nope",
    });
    const get = await getRemoteEnabled();
    expect(get.ok).toBe(false);
    if (!get.ok) {
      expect(get.errorCode).toBe("invalid_response");
      expect(get.error).toBe("Could not read the remote connection setting");
    }
    const set = await setRemoteEnabled(false);
    expect(set.ok).toBe(false);
    if (!set.ok) expect(set.errorCode).toBe("invalid_response");
  });

  it("壳抛异常 → bridge_error 且可重试", async () => {
    installBridge({
      relay_get_remote_enabled: () => {
        throw new Error("pywebview exploded");
      },
      relay_set_remote_enabled: () => {
        throw new Error("pywebview exploded");
      },
    });
    const get = await getRemoteEnabled();
    expect(get).toMatchObject({
      ok: false,
      error: "pywebview exploded",
      errorCode: "bridge_error",
      retryable: true,
    });
    const set = await setRemoteEnabled(false);
    expect(set).toMatchObject({
      ok: false,
      error: "pywebview exploded",
      errorCode: "bridge_error",
      retryable: true,
    });
  });
});
