/**
 * desktop-relay — 手机遥控在「设置 → 个人 → 手机遥控」里的壳桥封装。
 *
 * 桌面壳（ThinkBuddy）通过 pywebview 的 `js_api` 暴露 `Api.relay_*`
 * （desktop-shell/desktop/main.py），语义与旧托盘入口一致：
 *   * `relay_current_pairing_code()` 只读壳进程内尚未过期的配对码，不打网络；
 *   * `relay_request_pairing_code()` 现领新码（旧码立即失效），成功后壳会顺带
 *     拉起已停止的遥控通道；
 *   * `relay_list_phones()` 拉本机已配对手机；
 *   * `relay_unpair_phone(phone_id)` 幂等解绑。
 *
 * 壳里所有方法都返回普通对象、不向 JS 抛异常；失败统一
 * `{ ok: false, error, error_code, status, retryable }`。这里只做两件事：
 * 1. 浏览器直开（没有壳桥）时明确返回 `errorCode: "unavailable"`，页面据此
 *    给出「仅桌面端可用」占位，而不是假装成功；
 * 2. 把壳下发的 snake_case 字段归一成前端好用的 camelCase，并对坏数据兜底
 *    （缺 code 的配对码、缺 phone_id 的手机条目一律丢弃）。
 */

export type RelayPairingCode = {
  code: string;
  expiresIn: number;
  remaining: number;
  /** 绝对到期时间（epoch 毫秒），页面按本地时钟倒计时。 */
  expiresAt: number;
  deviceId: string;
};

export type RelayPhone = {
  phoneId: string;
  phoneLabel: string;
  scopes: string[];
  createdAt: string;
};

export type RelayFailure = {
  ok: false;
  error: string;
  errorCode: string;
  status: number;
  retryable: boolean;
};

export type RelayResult<T> = ({ ok: true } & T) | RelayFailure;

export type RelayUnpairOutcome = {
  revoked: boolean;
  pairsRevoked: number;
  familiesRevoked: number;
  phonesClosed: number;
};

type RelayBridge = {
  relay_current_pairing_code?: () => unknown;
  relay_request_pairing_code?: () => unknown;
  relay_list_phones?: () => unknown;
  relay_unpair_phone?: (phoneId: string) => unknown;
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

/** 页面是否具备完整的遥控桥（壳里才有；浏览器直开返回 false）。 */
export function hasDesktopRelayBridge(): boolean {
  const api = relayBridge();
  return Boolean(
    api &&
      typeof api.relay_current_pairing_code === "function" &&
      typeof api.relay_request_pairing_code === "function" &&
      typeof api.relay_list_phones === "function" &&
      typeof api.relay_unpair_phone === "function",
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

function parseCode(raw: unknown): RelayPairingCode | null {
  if (!isRecord(raw)) return null;
  const code = typeof raw.code === "string" ? raw.code.trim() : "";
  if (!code) return null;
  const expiresIn = Math.max(0, Math.round(toNumber(raw.expires_in)));
  const remaining = Math.max(0, Math.round(toNumber(raw.remaining, expiresIn)));
  const issuedAt = toNumber(raw.issued_at);
  const expiresAtSeconds = toNumber(raw.expires_at);
  let expiresAt: number;
  if (expiresAtSeconds > 0) {
    expiresAt = Math.round(expiresAtSeconds * 1000);
  } else if (issuedAt > 0 && expiresIn > 0) {
    expiresAt = Math.round((issuedAt + expiresIn) * 1000);
  } else {
    // 壳没给绝对时间时，按收到响应时的本地时钟兜底
    expiresAt = Date.now() + remaining * 1000;
  }
  return {
    code,
    expiresIn,
    remaining,
    expiresAt,
    deviceId: typeof raw.device_id === "string" ? raw.device_id : "",
  };
}

function parsePhone(raw: unknown): RelayPhone | null {
  if (!isRecord(raw)) return null;
  const phoneId = typeof raw.phone_id === "string" ? raw.phone_id.trim() : "";
  if (!phoneId) return null;
  const scopes = Array.isArray(raw.scopes)
    ? raw.scopes.filter(
        (scope): scope is string => typeof scope === "string" && scope.length > 0,
      )
    : [];
  return {
    phoneId,
    phoneLabel: typeof raw.phone_label === "string" ? raw.phone_label : "",
    scopes,
    createdAt: typeof raw.created_at === "string" ? raw.created_at : "",
  };
}

/** 当前仍未过期的配对码（没有则 code 为 null）。 */
export async function getCurrentPairingCode(): Promise<
  RelayResult<{ code: RelayPairingCode | null }>
> {
  return invoke(
    "relay_current_pairing_code",
    [],
    (raw) => {
      if (raw.code === null || raw.code === undefined) return { code: null };
      const code = parseCode(raw.code);
      return code ? { code } : null;
    },
    "Could not read the current pairing code",
  );
}

/** 现领一个新配对码（旧码立即失效）。 */
export async function requestPairingCode(): Promise<
  RelayResult<{ code: RelayPairingCode }>
> {
  return invoke(
    "relay_request_pairing_code",
    [],
    (raw) => {
      const code = parseCode(raw.code);
      return code ? { code } : null;
    },
    "Could not request a pairing code",
  );
}

/** 本机已配对的手机列表（坏条目直接跳过，不影响其它条目）。 */
export async function listPairedPhones(): Promise<
  RelayResult<{ phones: RelayPhone[] }>
> {
  return invoke(
    "relay_list_phones",
    [],
    (raw) => {
      if (!Array.isArray(raw.phones)) return null;
      const phones: RelayPhone[] = [];
      for (const item of raw.phones) {
        const phone = parsePhone(item);
        if (phone) phones.push(phone);
      }
      return { phones };
    },
    "Could not load paired phones",
  );
}

/** 解除某台手机的配对（幂等）。 */
export async function unpairPhone(
  phoneId: string,
): Promise<RelayResult<RelayUnpairOutcome>> {
  const id = phoneId.trim();
  if (!id) {
    return failure("phone_id is empty", "invalid_phone_id");
  }
  return invoke(
    "relay_unpair_phone",
    [id],
    (raw) => ({
      revoked: raw.revoked === true,
      pairsRevoked: Math.max(0, Math.round(toNumber(raw.pairs_revoked))),
      familiesRevoked: Math.max(0, Math.round(toNumber(raw.families_revoked))),
      phonesClosed: Math.max(0, Math.round(toNumber(raw.phones_closed))),
    }),
    "Could not unpair the phone",
  );
}
