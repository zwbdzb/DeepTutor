import { afterEach, describe, expect, it, vi } from "vitest";

import {
  getCurrentPairingCode,
  hasDesktopRelayBridge,
  listPairedPhones,
  requestPairingCode,
  unpairPhone,
} from "@/lib/desktop-relay";

/**
 * desktop-relay 是设置页与桌面壳 `Api.relay_*` 之间唯一的桥。
 * 这里钉住：桥缺失 → `unavailable`；壳返回失败对象原样透出错误语义；
 * 壳抛异常 → `bridge_error`；坏数据（缺码 / 缺 phone_id）被丢弃而不是渲染成空行。
 */

type Bridge = {
  relay_current_pairing_code?: () => unknown;
  relay_request_pairing_code?: () => unknown;
  relay_list_phones?: () => unknown;
  relay_unpair_phone?: (phoneId: string) => unknown;
};

function installBridge(api: Bridge) {
  (window as unknown as { pywebview?: { api: Bridge } }).pywebview = { api };
}

afterEach(() => {
  delete (window as unknown as { pywebview?: unknown }).pywebview;
  vi.restoreAllMocks();
});

describe("desktop relay bridge detection", () => {
  it("没有壳桥时四个方法都返回 unavailable", async () => {
    expect(hasDesktopRelayBridge()).toBe(false);
    for (const result of [
      await getCurrentPairingCode(),
      await requestPairingCode(),
      await listPairedPhones(),
      await unpairPhone("ph-1"),
    ]) {
      expect(result.ok).toBe(false);
      if (!result.ok) expect(result.errorCode).toBe("unavailable");
    }
  });

  it("方法不全时不算具备桥", () => {
    installBridge({ relay_current_pairing_code: () => ({ ok: true, code: null }) });
    expect(hasDesktopRelayBridge()).toBe(false);
  });

  it("四个方法齐备时具备桥", () => {
    const noop = () => ({ ok: true });
    installBridge({
      relay_current_pairing_code: noop,
      relay_request_pairing_code: noop,
      relay_list_phones: noop,
      relay_unpair_phone: noop,
    });
    expect(hasDesktopRelayBridge()).toBe(true);
  });
});

describe("pairing code normalization", () => {
  it("当前没有配对码时 code 为 null", async () => {
    installBridge({
      relay_current_pairing_code: () => ({ ok: true, code: null }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    await expect(getCurrentPairingCode()).resolves.toEqual({ ok: true, code: null });
  });

  it("优先用 expires_at 绝对时间（秒 → 毫秒）", async () => {
    installBridge({
      relay_current_pairing_code: () => ({
        ok: true,
        code: {
          code: " 864209 ",
          expires_in: 300,
          remaining: 200,
          issued_at: 1000,
          expires_at: 1300,
          device_id: "m_0123456789ab",
        },
      }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const result = await getCurrentPairingCode();
    expect(result).toEqual({
      ok: true,
      code: {
        code: "864209",
        expiresIn: 300,
        remaining: 200,
        expiresAt: 1_300_000,
        deviceId: "m_0123456789ab",
      },
    });
  });

  it("缺 expires_at 时用 issued_at + expires_in 兜底", async () => {
    installBridge({
      relay_current_pairing_code: () => ({
        ok: true,
        code: { code: "111111", expires_in: 300, remaining: 250, issued_at: 2000 },
      }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const result = await getCurrentPairingCode();
    expect(result.ok).toBe(true);
    if (result.ok && result.code) expect(result.code.expiresAt).toBe(2_300_000);
  });

  it("绝对时间都缺时按本地时钟 + remaining 兜底", async () => {
    const now = Date.now();
    installBridge({
      relay_current_pairing_code: () => ({
        ok: true,
        code: { code: "222222", expires_in: 300, remaining: 60 },
      }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const result = await getCurrentPairingCode();
    expect(result.ok).toBe(true);
    if (result.ok && result.code) {
      expect(result.code.expiresAt).toBeGreaterThanOrEqual(now + 60_000 - 50);
      expect(result.code.expiresAt).toBeLessThanOrEqual(Date.now() + 60_000 + 50);
    }
  });

  it("缺 code 字段视为坏响应", async () => {
    installBridge({
      relay_current_pairing_code: () => ({ ok: true, code: { code: "   " } }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const result = await getCurrentPairingCode();
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.errorCode).toBe("invalid_response");
  });

  it("请求新配对码成功返回归一化结果", async () => {
    installBridge({
      relay_current_pairing_code: () => ({ ok: true, code: null }),
      relay_request_pairing_code: () => ({
        ok: true,
        code: {
          code: "654321",
          expires_in: 300,
          remaining: 300,
          issued_at: 500,
          expires_at: 800,
          device_id: "m_abc",
        },
      }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const result = await requestPairingCode();
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.code.code).toBe("654321");
      expect(result.code.expiresAt).toBe(800_000);
    }
  });
});

describe("failure mapping", () => {
  it("壳返回失败对象时保留 error / errorCode / status / retryable", async () => {
    installBridge({
      relay_current_pairing_code: () => ({
        ok: false,
        error: "HTTP 403",
        error_code: "forbidden",
        status: 403,
        retryable: false,
      }),
      relay_request_pairing_code: () => ({
        ok: false,
        error: "HTTP 500",
        error_code: "unexpected",
        status: 500,
        retryable: true,
      }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const current = await getCurrentPairingCode();
    expect(current).toEqual({
      ok: false,
      error: "HTTP 403",
      errorCode: "forbidden",
      status: 403,
      retryable: false,
    });
    const requested = await requestPairingCode();
    expect(requested).toEqual({
      ok: false,
      error: "HTTP 500",
      errorCode: "unexpected",
      status: 500,
      retryable: true,
    });
  });

  it("壳方法抛异常时转成可重试的 bridge_error", async () => {
    installBridge({
      relay_current_pairing_code: () => {
        throw new Error("pywebview gone");
      },
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const result = await getCurrentPairingCode();
    expect(result).toEqual({
      ok: false,
      error: "pywebview gone",
      errorCode: "bridge_error",
      status: 0,
      retryable: true,
    });
  });

  it("壳返回非对象（null / 字符串）视为无效响应", async () => {
    installBridge({
      relay_current_pairing_code: () => null,
      relay_request_pairing_code: () => "nope",
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const current = await getCurrentPairingCode();
    expect(current.ok).toBe(false);
    if (!current.ok) {
      expect(current.errorCode).toBe("invalid_response");
      expect(current.error).toBe("Could not read the current pairing code");
    }
    const requested = await requestPairingCode();
    expect(requested.ok).toBe(false);
    if (!requested.ok) expect(requested.errorCode).toBe("invalid_response");
  });
});

describe("paired phones", () => {
  it("坏条目被跳过，scopes 只留非空字符串", async () => {
    installBridge({
      relay_current_pairing_code: () => ({ ok: true, code: null }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({
        ok: true,
        phones: [
          { phone_id: "ph-1", phone_label: "Alice", scopes: ["chat", "", 3], created_at: "t" },
          { phone_id: "   " },
          null,
          "garbage",
          { phone_id: "ph-2" },
        ],
      }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    await expect(listPairedPhones()).resolves.toEqual({
      ok: true,
      phones: [
        { phoneId: "ph-1", phoneLabel: "Alice", scopes: ["chat"], createdAt: "t" },
        { phoneId: "ph-2", phoneLabel: "", scopes: [], createdAt: "" },
      ],
    });
  });

  it("phones 不是数组时视为无效响应", async () => {
    installBridge({
      relay_current_pairing_code: () => ({ ok: true, code: null }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: "oops" }),
      relay_unpair_phone: () => ({ ok: true }),
    });
    const result = await listPairedPhones();
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.errorCode).toBe("invalid_response");
  });

  it("空 phone_id 不发请求直接拒绝", async () => {
    const unpair = vi.fn();
    installBridge({
      relay_current_pairing_code: () => ({ ok: true, code: null }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: unpair,
    });
    const result = await unpairPhone("   ");
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.errorCode).toBe("invalid_phone_id");
    expect(unpair).not.toHaveBeenCalled();
  });

  it("解绑前裁掉 phone_id 空白并归一化计数", async () => {
    const unpair = vi.fn(() => ({
      ok: true,
      revoked: true,
      pairs_revoked: 1,
      families_revoked: 2,
      phones_closed: 3,
    }));
    installBridge({
      relay_current_pairing_code: () => ({ ok: true, code: null }),
      relay_request_pairing_code: () => ({ ok: true }),
      relay_list_phones: () => ({ ok: true, phones: [] }),
      relay_unpair_phone: unpair,
    });
    await expect(unpairPhone("  ph-1  ")).resolves.toEqual({
      ok: true,
      revoked: true,
      pairsRevoked: 1,
      familiesRevoked: 2,
      phonesClosed: 3,
    });
    expect(unpair).toHaveBeenCalledWith("ph-1");
  });
});
