import React from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

vi.mock("@/components/common/Modal", () => ({
  default: ({
    isOpen,
    title,
    children,
    footer,
  }: {
    isOpen: boolean;
    title?: string;
    children?: React.ReactNode;
    footer?: React.ReactNode;
  }) =>
    isOpen ? (
      <div role="dialog" aria-label={title}>
        <h2>{title}</h2>
        {children}
        {footer}
      </div>
    ) : null,
}));

type BridgeApi = {
  relay_current_pairing_code: ReturnType<typeof vi.fn>;
  relay_request_pairing_code: ReturnType<typeof vi.fn>;
  relay_list_phones: ReturnType<typeof vi.fn>;
  relay_unpair_phone: ReturnType<typeof vi.fn>;
};

function makeBridge(overrides: Partial<BridgeApi> = {}): BridgeApi {
  return {
    relay_current_pairing_code: vi.fn().mockResolvedValue({ ok: true, code: null }),
    relay_request_pairing_code: vi.fn(),
    relay_list_phones: vi.fn().mockResolvedValue({ ok: true, phones: [] }),
    relay_unpair_phone: vi.fn().mockResolvedValue({
      ok: true,
      revoked: true,
      pairs_revoked: 1,
      families_revoked: 0,
      phones_closed: 1,
    }),
    ...overrides,
  };
}

function installBridge(api: BridgeApi) {
  (window as unknown as { pywebview?: { api: BridgeApi } }).pywebview = { api };
}

const ALICE = {
  phone_id: "ph-1",
  phone_label: "Alice 的 iPhone",
  scopes: ["chat"],
  created_at: "2026-12-16T02:00:00Z",
};
const BOB = {
  phone_id: "ph-2",
  phone_label: "",
  scopes: [],
  created_at: "",
};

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
    expect(screen.queryByRole("button", { name: "Get pairing code" })).toBeNull();
  });

  it("无配对码时显示引导，点击获取配对码后展示码与倒计时并可刷新", async () => {
    const nowMs = Date.now();
    const api = makeBridge({
      relay_request_pairing_code: vi
        .fn()
        .mockResolvedValueOnce({
          ok: true,
          code: {
            code: "864209",
            expires_in: 300,
            remaining: 300,
            issued_at: nowMs / 1000,
            expires_at: nowMs / 1000 + 300,
            device_id: "m_abc",
          },
        })
        .mockResolvedValueOnce({
          ok: true,
          code: {
            code: "123456",
            expires_in: 300,
            remaining: 300,
            issued_at: nowMs / 1000,
            expires_at: nowMs / 1000 + 300,
            device_id: "m_abc",
          },
        }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    expect(await screen.findByText("No pairing code yet")).toBeTruthy();
    const getButton = screen.getByRole("button", { name: "Get pairing code" });

    await act(async () => {
      fireEvent.click(getButton);
    });
    expect(await screen.findByText("864209")).toBeTruthy();
    expect(screen.getByText(/^Expires in \d+:\d\d$/)).toBeTruthy();
    expect(api.relay_request_pairing_code).toHaveBeenCalledTimes(1);

    const refreshButton = screen.getByRole("button", { name: "Refresh code" });
    await act(async () => {
      fireEvent.click(refreshButton);
    });
    expect(await screen.findByText("123456")).toBeTruthy();
    expect(screen.queryByText("864209")).toBeNull();
    expect(api.relay_request_pairing_code).toHaveBeenCalledTimes(2);
  });

  it("过期的配对码显示已过期徽章", async () => {
    const api = makeBridge({
      relay_current_pairing_code: vi.fn().mockResolvedValue({
        ok: true,
        code: {
          code: "000111",
          expires_in: 300,
          remaining: 0,
          issued_at: 1000,
          expires_at: 1300,
          device_id: "m_abc",
        },
      }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    expect(await screen.findByText("000111")).toBeTruthy();
    expect(screen.getByText("Expired")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Refresh code" })).toBeTruthy();
  });

  it("申领失败时按错误类型显示提示", async () => {
    const api = makeBridge({
      relay_request_pairing_code: vi.fn().mockResolvedValue({
        ok: false,
        error: "HTTP 403",
        error_code: "forbidden",
        status: 403,
        retryable: false,
      }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    const getButton = await screen.findByRole("button", {
      name: "Get pairing code",
    });
    await act(async () => {
      fireEvent.click(getButton);
    });
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(
      "Your sign-in has expired. Sign in again and try.",
    );
    expect(alert.textContent).toContain("HTTP 403");
    // 失败不产生配对码，按钮仍可重试
    expect(screen.getByRole("button", { name: "Get pairing code" })).toBeTruthy();
  });

  it("列出已配对手机：未命名手机有兜底名；取消解绑不发请求", async () => {
    const api = makeBridge({
      relay_list_phones: vi.fn().mockResolvedValue({ ok: true, phones: [ALICE, BOB] }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    expect(await screen.findByText("Alice 的 iPhone")).toBeTruthy();
    expect(screen.getByText("Unnamed phone")).toBeTruthy();
    expect(screen.getByText("ph-1")).toBeTruthy();
    expect(screen.getByText("ph-2")).toBeTruthy();

    const unpairButtons = screen.getAllByRole("button", { name: "Unpair" });
    expect(unpairButtons).toHaveLength(2);
    fireEvent.click(unpairButtons[0]);

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Unpair phone Alice 的 iPhone?")).toBeTruthy();

    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.relay_unpair_phone).not.toHaveBeenCalled();
    expect(screen.getByText("Alice 的 iPhone")).toBeTruthy();
  });

  it("确认解绑后调用桥、从列表移除并显示成功提示", async () => {
    const api = makeBridge({
      relay_list_phones: vi.fn().mockResolvedValue({ ok: true, phones: [ALICE, BOB] }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    expect(await screen.findByText("Alice 的 iPhone")).toBeTruthy();
    fireEvent.click(screen.getAllByRole("button", { name: "Unpair" })[0]);

    const dialog = await screen.findByRole("dialog");
    const confirmButtons = within(dialog).getAllByRole("button", { name: "Unpair" });
    await act(async () => {
      fireEvent.click(confirmButtons[confirmButtons.length - 1]);
    });

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(api.relay_unpair_phone).toHaveBeenCalledWith("ph-1");
    expect(screen.queryByText("Alice 的 iPhone")).toBeNull();
    expect(screen.getByText("ph-2")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toContain(
      "Unpaired Alice 的 iPhone",
    );
  });

  it("解绑失败时留在弹框内展示错误，列表不变", async () => {
    const api = makeBridge({
      relay_list_phones: vi.fn().mockResolvedValue({ ok: true, phones: [ALICE] }),
      relay_unpair_phone: vi.fn().mockResolvedValue({
        ok: false,
        error: "网络错误：HTTP 500",
        error_code: "unexpected",
        status: 500,
        retryable: true,
      }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    expect(await screen.findByText("Alice 的 iPhone")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Unpair" }));
    const dialog = await screen.findByRole("dialog");
    const confirmButtons = within(dialog).getAllByRole("button", { name: "Unpair" });
    await act(async () => {
      fireEvent.click(confirmButtons[confirmButtons.length - 1]);
    });

    const alert = await within(dialog).findByRole("alert");
    expect(alert.textContent).toContain(
      "The network or service is temporarily unavailable. Try again later.",
    );
    expect(alert.textContent).toContain("网络错误：HTTP 500");
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByText("Alice 的 iPhone")).toBeTruthy();
  });

  it("列表加载失败时可重试", async () => {
    const api = makeBridge({
      relay_list_phones: vi
        .fn()
        .mockResolvedValueOnce({
          ok: false,
          error: "HTTP 500",
          error_code: "unexpected",
          status: 500,
          retryable: true,
        })
        .mockResolvedValueOnce({ ok: true, phones: [ALICE] }),
    });
    installBridge(api);
    render(<RemoteControlSettingsSection />);

    expect(await screen.findByText("Could not load paired phones.")).toBeTruthy();
    const retry = screen.getByRole("button", { name: "Retry" });
    await act(async () => {
      fireEvent.click(retry);
    });
    expect(await screen.findByText("Alice 的 iPhone")).toBeTruthy();
    expect(api.relay_list_phones).toHaveBeenCalledTimes(2);
  });
});
