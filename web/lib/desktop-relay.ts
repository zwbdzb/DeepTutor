/**
 * desktop-relay — 手机遥控在「设置 → 个人 → 手机遥控」里的壳桥封装。
 *
 * 桌面壳（ThinkBuddy）通过 pywebview 的 `js_api` 暴露 `Api.relay_*`
 * （desktop-shell/desktop/main.py）。v2 起配对码申领入口已下线，页面只用
 * 「允许移动设备远程连接」开关：
 *   * `relay_get_remote_enabled()` 只读壳本地配置（不打网络）；
 *   * `relay_set_remote_enabled(enabled)` 写本地配置并 PUT 到中继，响应回显
 *     实际生效值（`remote_enabled`）。
 *
 * 壳里所有方法都返回普通对象、不向 JS 抛异常；失败统一
 * `{ ok: false, error, error_code, status, retryable }`。这里只做两件事：
 * 1. 浏览器直开（没有壳桥）时明确返回 `errorCode: "unavailable"`，页面据此
 *    给出「仅桌面端可用」占位，而不是假装成功；
 * 2. 把壳下发的 snake_case 字段归一成前端好用的 camelCase，并对坏数据兜底
 *    （缺 `remote_enabled` 布尔值一律视为非法响应，页面按失败处理）。
 */

export type RelayFailure = {
  ok: false;
  error: string;
  errorCode: string;
  status: number;
  retryable: boolean;
};

export type RelayResult<T> = ({ ok: true } & T) | RelayFailure;

type RelayBridge = {
  relay_get_remote_enabled?: () => unknown;
  relay_set_remote_enabled?: (enabled: boolean) => unknown;
};

// 不与 lib/system-confirm.ts 的 `declare global { interface Window }` 冲突：
// 那里只声明了 `pywebview.api.confirm`，这里按需做结构化读取。
function relayBridge(): RelayBridge | null {
  if (typeof window === "undefined") return null;
  const api = (
    window as unknown as { pywebview?: { api?: RelayBridge } }
  ).pywebview?.api;
  return api && typeof api === "object" ? api : null;
}

/** 页面是否具备遥控开关桥（壳里才有；浏览器直开返回 false）。 */
export function hasDesktopRelayBridge(): boolean {
  const api = relayBridge();
  return Boolean(
    api &&
      typeof api.relay_get_remote_enabled === "function" &&
      typeof api.relay_set_remote_enabled === "function",
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function toNumber(value: unknown, fallback = 0): number {
  const num = typeof value === "number" ? value : Number(value);
  return Number.isFinite(num) ? num : fallback;
}

function failure(
  error: string,
  errorCode: string,
  status = 0,
  retryable = false,
): RelayFailure {
  return { ok: false, error, errorCode, status, retryable };
}

function asFailure(raw: unknown, fallbackError: string): RelayFailure {
  if (isRecord(raw)) {
    const error =
      typeof raw.error === "string" && raw.error.trim()
        ? raw.error
        : fallbackError;
    return {
      ok: false,
      error,
      errorCode: typeof raw.error_code === "string" ? raw.error_code : "",
      status: Math.max(0, Math.round(toNumber(raw.status))),
      retryable: raw.retryable === true,
    };
  }
  return failure(fallbackError, "invalid_response");
}

async function invoke<T>(
  method: keyof RelayBridge,
  args: unknown[],
  normalize: (raw: Record<string, unknown>) => T | null,
  fallbackError: string,
): Promise<RelayResult<T>> {
  const api = relayBridge();
  const fn = api?.[method];
  if (typeof fn !== "function") {
    return failure("desktop bridge unavailable", "unavailable");
  }
  let raw: unknown;
  try {
    raw = await (fn as (...params: unknown[]) => unknown).apply(api, args);
  } catch (err) {
    return failure(
      err instanceof Error ? err.message : String(err),
      "bridge_error",
      0,
      true,
    );
  }
  if (!isRecord(raw)) return asFailure(raw, fallbackError);
  if (raw.ok !== true) return asFailure(raw, fallbackError);
  const normalized = normalize(raw);
  if (normalized === null) {
    return failure("invalid response from desktop shell", "invalid_response");
  }
  return { ok: true, ...normalized };
}

function parseRemoteEnabled(raw: Record<string, unknown>): {
  remoteEnabled: boolean;
} | null {
  return typeof raw.remote_enabled === "boolean"
    ? { remoteEnabled: raw.remote_enabled }
    : null;
}

/** 读取「允许移动设备远程连接」开关（只读壳本地配置，缺省为开）。 */
export async function getRemoteEnabled(): Promise<
  RelayResult<{ remoteEnabled: boolean }>
> {
  return invoke(
    "relay_get_remote_enabled",
    [],
    parseRemoteEnabled,
    "Could not read the remote connection setting",
  );
}

/** 写「允许移动设备远程连接」开关并同步到中继；成功返回中继回显的生效值。 */
export async function setRemoteEnabled(
  enabled: boolean,
): Promise<RelayResult<{ remoteEnabled: boolean }>> {
  const flag = Boolean(enabled);
  return invoke(
    "relay_set_remote_enabled",
    [flag],
    (raw) => parseRemoteEnabled(raw) ?? { remoteEnabled: flag },
    "Could not update the remote connection setting",
  );
}
