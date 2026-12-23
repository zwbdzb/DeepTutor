import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import RemoteControlSettingsSection from "@/features/settings/sections/RemoteControlSettingsSection";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, vars?: Record<string, unknown>) =>
      vars
        ? key.replace(/\{\{(\w+)\}\}/g, (_, name: string) => String(vars[name] ?? ""))
        : key,
  }),
}));

type BridgeApi = {
  relay_get_remote_enabled: ReturnType<typeof vi.fn>;
  relay_set_remote_enabled: ReturnType<typeof vi.fn>;
};

function makeBridge(overrides: Partial<BridgeApi> = {}): BridgeApi {
  return {
    relay_get_remote_enabled: vi.fn().mockResolvedValue({ ok: true, remote_enabled: true }),
    relay_set_remote_enabled: vi.fn().mockImplementation(async (enabled: boolean) => ({
      ok: true,
      remote_enabled: enabled,
    })),
    ...overrides,
  };
}

function installBridge(api: BridgeApi) {
  (window as unknown as { pywebview?: { api: BridgeApi } }).pywebview = { api };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

const ON_TEXT =
  "Phones signed in to the same account can discover this computer and connect with one tap.";
const OFF_TEXT =
  "Phones cannot connect to this computer right now. Existing phone connections are disconnected; turning this back on lets them connect again without re-pairing.";

beforeEach(() => {
  delete (window as unknown as { pywebview?: unknown }).pywebview;
});

afterEach(() => {
  delete (window as unknown as { pywebview?: unknown }).pywebview;
  vi.restoreAllMocks();
});

describe("RemoteControlSettingsSection", () => {
  it("浏览器直开时显示仅桌面端可用占位，不发起任何桥调用", async () => {
    render(<RemoteControlSettingsSection />);
    expect(
      await screen.findByText("Available only in the desktop app"),
    ).toBeTruthy();
    expect(screen.getByText("Remote control")).toBeTruthy();
    expect(screen.getByText(/When enabled, phones signed in to the same account/)).toBeTruthy();
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.queryByText("Pairing code")).toBeNull();
  });

  it("默认开启：读取开关并展示 On 与开启说明；页面无配对码/已配对手机/踢出入口", async () => {
    const api = makeBridge();
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const toggle = await screen.findByRole("switch");
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    expect(api.relay_get_remote_enabled).toHaveBeenCalledTimes(1);
    expect(screen.getByText("On")).toBeTruthy();
    expect(screen.getByText(ON_TEXT)).toBeTruthy();
    expect(screen.getByText("Allow mobile devices to connect remotely")).toBeTruthy();

    // v2 拍板不做踢出：设置页不出现配对码、已配对手机列表与解绑按钮
    for (const banned of ["Pairing code", "Paired phones", "Unpair", "Get pairing code"]) {
      expect(screen.queryByText(banned)).toBeNull();
    }
  });

  it("读取为关闭时展示 Off 与关闭说明", async () => {
    const api = makeBridge({
      relay_get_remote_enabled: vi.fn().mockResolvedValue({
        ok: true,
        remote_enabled: false,
      }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const toggle = await screen.findByRole("switch");
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText("Off")).toBeTruthy();
    expect(screen.getByText(OFF_TEXT)).toBeTruthy();
  });

  it("切换关闭：调用 IPC 并回显关闭态", async () => {
    const api = makeBridge();
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const toggle = await screen.findByRole("switch");
    await act(async () => {
      fireEvent.click(toggle);
    });

    expect(api.relay_set_remote_enabled).toHaveBeenCalledWith(false);
    await waitFor(() =>
      expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("false"),
    );
    expect(screen.getByText("Off")).toBeTruthy();
    expect(screen.getByText(OFF_TEXT)).toBeTruthy();
  });

  it("切换开启：调用 IPC 并回显开启态", async () => {
    const api = makeBridge({
      relay_get_remote_enabled: vi.fn().mockResolvedValue({
        ok: true,
        remote_enabled: false,
      }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const toggle = await screen.findByRole("switch");
    await act(async () => {
      fireEvent.click(toggle);
    });

    expect(api.relay_set_remote_enabled).toHaveBeenCalledWith(true);
    await waitFor(() =>
      expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("true"),
    );
    expect(screen.getByText("On")).toBeTruthy();
  });

  it("保存中：开关禁用并显示保存中提示", async () => {
    const pending = deferred<{ ok: true; remote_enabled: boolean }>();
    const api = makeBridge({
      relay_set_remote_enabled: vi.fn().mockReturnValue(pending.promise),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const toggle = await screen.findByRole("switch");
    fireEvent.click(toggle);

    await waitFor(() => {
      expect(screen.getByRole("switch")).toBeDisabled();
      expect(screen.getByRole("status").textContent).toContain("Saving…");
    });

    await act(async () => {
      pending.resolve({ ok: true, remote_enabled: false });
    });
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("false");
  });

  it("上报中继失败：显示错误提示，并按壳本地真值回显开关（本地已写入则保持新值）", async () => {
    const api = makeBridge({
      relay_set_remote_enabled: vi.fn().mockResolvedValue({
        ok: false,
        error: "网络错误：HTTP 500",
        error_code: "unexpected",
        status: 500,
        retryable: true,
      }),
      // 壳先写本地再上报：上报失败时本地已是 false
      relay_get_remote_enabled: vi
        .fn()
        .mockResolvedValueOnce({ ok: true, remote_enabled: true })
        .mockResolvedValueOnce({ ok: true, remote_enabled: false }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const toggle = await screen.findByRole("switch");
    await act(async () => {
      fireEvent.click(toggle);
    });

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(
      "The network or service is temporarily unavailable. Try again later.",
    );
    expect(alert.textContent).toContain("网络错误：HTTP 500");
    expect(api.relay_get_remote_enabled).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText("Off")).toBeTruthy();
  });

  it("上报被拒（403）：提示重新登录，本地未写入时开关回滚到原值", async () => {
    const api = makeBridge({
      relay_set_remote_enabled: vi.fn().mockResolvedValue({
        ok: false,
        error: "HTTP 403",
        error_code: "device_mismatch",
        status: 403,
        retryable: false,
      }),
      // 本地写失败/未生效：真值仍是 true
      relay_get_remote_enabled: vi
        .fn()
        .mockResolvedValue({ ok: true, remote_enabled: true }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const toggle = await screen.findByRole("switch");
    await act(async () => {
      fireEvent.click(toggle);
    });

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(
      "Your sign-in has expired. Sign in again and try.",
    );
    expect(alert.textContent).toContain("HTTP 403");
    expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("true");
    expect(screen.getByText("On")).toBeTruthy();
  });

  it("初始读取失败：显示错误与重试，重试成功后展示开关", async () => {
    const api = makeBridge({
      relay_get_remote_enabled: vi
        .fn()
        .mockResolvedValueOnce({
          ok: false,
          error: "HTTP 500",
          error_code: "unexpected",
          status: 500,
          retryable: true,
        })
        .mockResolvedValueOnce({ ok: true, remote_enabled: false }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(
      "The network or service is temporarily unavailable. Try again later.",
    );
    expect(screen.queryByRole("switch")).toBeNull();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    });
    const toggle = await screen.findByRole("switch");
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(api.relay_get_remote_enabled).toHaveBeenCalledTimes(2);
  });
});
