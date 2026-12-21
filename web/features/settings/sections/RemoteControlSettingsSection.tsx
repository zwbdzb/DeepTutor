"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Check,
  Clock,
  Loader2,
  RefreshCw,
  ShieldCheck,
  Smartphone,
  TriangleAlert,
  Unlink,
} from "lucide-react";
import Modal from "@/components/common/Modal";
import {
  SettingSection,
  SettingsPageHeader,
  subPanelClass,
} from "@/components/settings/shared";
import {
  getCurrentPairingCode,
  hasDesktopRelayBridge,
  listPairedPhones,
  requestPairingCode,
  unpairPhone,
  type RelayFailure,
  type RelayPairingCode,
  type RelayPhone,
} from "@/lib/desktop-relay";

const actionClass =
  "inline-flex items-center justify-center gap-1.5 rounded-lg px-2.5 py-2 text-xs text-[var(--muted-foreground)] transition-colors hover:bg-[var(--muted)] hover:text-[var(--foreground)] disabled:opacity-50";
const primaryClass =
  "inline-flex items-center justify-center gap-1.5 rounded-lg bg-[var(--foreground)] px-3.5 py-2 text-sm font-medium text-[var(--background)] transition-opacity hover:opacity-90 disabled:opacity-50";
const dangerGhostClass =
  "inline-flex shrink-0 items-center justify-center gap-1.5 rounded-lg px-2.5 py-2 text-xs font-medium text-[var(--destructive)] transition-colors hover:bg-[color-mix(in_srgb,var(--destructive)_10%,transparent)] disabled:opacity-50";
const dangerSolidClass =
  "inline-flex items-center justify-center gap-1.5 rounded-lg bg-[var(--destructive)] px-3.5 py-2 text-sm font-medium text-[var(--destructive-foreground)] transition-opacity hover:opacity-90 disabled:opacity-50";

function formatRemaining(totalSeconds: number): string {
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

function formatPairedAt(value: string): string {
  const raw = value.trim();
  if (!raw) return "";
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  try {
    return parsed.toLocaleString(undefined, {
      dateStyle: "medium",
      timeStyle: "short",
    });
  } catch {
    return parsed.toLocaleString();
  }
}

function RelayAlert({
  message,
  detail,
  className = "",
}: {
  message: string;
  detail?: string;
  className?: string;
}) {
  return (
    <div
      role="alert"
      className={`flex items-start gap-2 rounded-lg border border-[color-mix(in_srgb,var(--destructive)_32%,transparent)] bg-[color-mix(in_srgb,var(--destructive)_7%,transparent)] px-3 py-2.5 text-[13px] leading-relaxed text-[var(--destructive)] ${className}`}
    >
      <TriangleAlert size={15} className="mt-0.5 shrink-0" />
      <div className="min-w-0">
        <p className="break-words">{message}</p>
        {detail && detail !== message && (
          <p className="mt-0.5 break-words text-[11.5px] text-[var(--muted-foreground)]">
            {detail}
          </p>
        )}
      </div>
    </div>
  );
}

export default function RemoteControlSettingsSection() {
  const { t } = useTranslation();

  const [bridgeReady, setBridgeReady] = useState(false);
  const [bridgeAvailable, setBridgeAvailable] = useState(false);

  const [code, setCode] = useState<RelayPairingCode | null>(null);
  const [codeLoaded, setCodeLoaded] = useState(false);
  const [requesting, setRequesting] = useState(false);
  const [codeError, setCodeError] = useState<RelayFailure | null>(null);
  const [now, setNow] = useState(() => Date.now());

  const [phones, setPhones] = useState<RelayPhone[] | null>(null);
  const [phonesError, setPhonesError] = useState<RelayFailure | null>(null);
  const [loadingPhones, setLoadingPhones] = useState(false);

  const [unpairTarget, setUnpairTarget] = useState<RelayPhone | null>(null);
  const [unpairing, setUnpairing] = useState(false);
  const [unpairError, setUnpairError] = useState<RelayFailure | null>(null);

  const [notice, setNotice] = useState("");

  // window 只在客户端存在：放进 effect 再判定，避免 SSR / 首帧 hydration 不一致。
  useEffect(() => {
    setBridgeAvailable(hasDesktopRelayBridge());
    setBridgeReady(true);
  }, []);

  const errorText = useCallback(
    (failure: RelayFailure): string => {
      if (failure.errorCode === "device_relay_unset") {
        return t("Remote control is not configured on this computer.");
      }
      if (
        failure.status === 401 ||
        failure.status === 403 ||
        failure.errorCode === "unauthorized" ||
        failure.errorCode === "forbidden" ||
        failure.errorCode === "auth_required" ||
        failure.errorCode === "auth_rejected"
      ) {
        return t("Your sign-in has expired. Sign in again and try.");
      }
      if (
        failure.retryable ||
        failure.status === 0 ||
        failure.status >= 500 ||
        failure.errorCode === "network_error" ||
        failure.errorCode === "bridge_error"
      ) {
        return t(
          "The network or service is temporarily unavailable. Try again later.",
        );
      }
      return t("Request failed.");
    },
    [t],
  );

  // 初始读取：当前配对码（只读壳内状态，不打网络）+ 已配对手机列表。
  useEffect(() => {
    if (!bridgeAvailable) return;
    let cancelled = false;
    void (async () => {
      const result = await getCurrentPairingCode();
      if (cancelled) return;
      if (result.ok) {
        setCode(result.code);
      } else {
        setCodeError(result);
      }
      setCodeLoaded(true);
    })();
    return () => {
      cancelled = true;
    };
  }, [bridgeAvailable]);

  const loadPhones = useCallback(async () => {
    setLoadingPhones(true);
    try {
      const result = await listPairedPhones();
      if (result.ok) {
        setPhones(result.phones);
        setPhonesError(null);
      } else {
        setPhonesError(result);
      }
    } finally {
      setLoadingPhones(false);
    }
  }, []);

  useEffect(() => {
    if (!bridgeAvailable) return;
    void loadPhones();
  }, [bridgeAvailable, loadPhones]);

  // 倒计时：只在展示有效配对码时走秒。
  useEffect(() => {
    if (!code) return;
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(id);
  }, [code]);

  const remaining = useMemo(() => {
    if (!code) return 0;
    return Math.max(0, Math.ceil((code.expiresAt - now) / 1000));
  }, [code, now]);
  const expired = Boolean(code) && remaining <= 0;

  useEffect(() => {
    if (!notice) return;
    const id = window.setTimeout(() => setNotice(""), 4000);
    return () => window.clearTimeout(id);
  }, [notice]);

  const handleRequestCode = useCallback(async () => {
    if (requesting) return;
    setRequesting(true);
    setCodeError(null);
    setNotice("");
    try {
      const result = await requestPairingCode();
      if (result.ok) {
        setCode(result.code);
        setNow(Date.now());
        setCodeLoaded(true);
      } else {
        setCodeError(result);
      }
    } finally {
      setRequesting(false);
    }
  }, [requesting]);

  const phoneName = useCallback(
    (phone: RelayPhone) => phone.phoneLabel.trim() || t("Unnamed phone"),
    [t],
  );

  const openUnpair = useCallback((phone: RelayPhone) => {
    setUnpairTarget(phone);
    setUnpairError(null);
  }, []);

  const closeUnpair = useCallback(() => {
    if (unpairing) return;
    setUnpairTarget(null);
    setUnpairError(null);
  }, [unpairing]);

  const confirmUnpair = useCallback(async () => {
    if (!unpairTarget || unpairing) return;
    const target = unpairTarget;
    const name = target.phoneLabel.trim() || t("Unnamed phone");
    setUnpairing(true);
    setUnpairError(null);
    try {
      const result = await unpairPhone(target.phoneId);
      if (!result.ok) {
        setUnpairError(result);
        return;
      }
      setPhones((previous) =>
        previous
          ? previous.filter((item) => item.phoneId !== target.phoneId)
          : previous,
      );
      setUnpairTarget(null);
      setNotice(t("Unpaired {{name}}", { name }));
    } finally {
      setUnpairing(false);
    }
  }, [t, unpairing, unpairTarget]);

  const header = (
    <SettingsPageHeader
      title={t("Remote control")}
      description={t(
        "Pair your phone with this computer and manage paired phones",
      )}
    />
  );

  if (!bridgeReady) {
    return (
      <div>
        {header}
        <div
          aria-busy="true"
          className="h-44 animate-pulse rounded-xl bg-[var(--muted)]/40"
        />
      </div>
    );
  }

  if (!bridgeAvailable) {
    return (
      <div>
        {header}
        <div
          className={`${subPanelClass} flex flex-col items-center gap-2 px-6 py-10 text-center`}
        >
          <span className="flex h-11 w-11 items-center justify-center rounded-full bg-[var(--accent)] text-[var(--muted-foreground)]">
            <Smartphone size={20} strokeWidth={1.6} />
          </span>
          <p className="text-[14px] font-medium text-[var(--foreground)]">
            {t("Available only in the desktop app")}
          </p>
          <p className="max-w-md text-[13px] leading-relaxed text-[var(--muted-foreground)]">
            {t(
              "Phone remote control is available in the ThinkBuddy desktop app. Open this page there to pair your phone and manage paired devices.",
            )}
          </p>
        </div>
      </div>
    );
  }

  const unpairTargetName = unpairTarget ? phoneName(unpairTarget) : "";

  return (
    <div>
      {header}

      {notice && (
        <p
          role="status"
          className="mb-6 flex items-center gap-2 rounded-lg border border-emerald-500/25 bg-emerald-500/10 px-3 py-2.5 text-[13px] text-emerald-700 dark:text-emerald-300"
        >
          <Check size={15} className="shrink-0" />
          <span className="break-words">{notice}</span>
        </p>
      )}

      <SettingSection
        title={t("Pairing code")}
        description={t(
          "Enter this 6-digit code in the mobile app to pair it with this computer.",
        )}
      >
        <div className={`${subPanelClass} mt-4 p-4 sm:p-5`}>
          {!codeLoaded ? (
            <div
              aria-busy="true"
              className="h-[64px] animate-pulse rounded-lg bg-[var(--muted)]/50"
            />
          ) : (
            <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
              <div className="min-w-0">
                {code ? (
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                    <span
                      className={`select-all font-mono text-[30px] font-semibold leading-none tracking-[0.24em] tabular-nums sm:text-[34px] ${
                        expired
                          ? "text-[var(--muted-foreground)] opacity-50"
                          : "text-[var(--foreground)]"
                      }`}
                    >
                      {code.code}
                    </span>
                    {expired ? (
                      <span className="rounded-full bg-[var(--muted)] px-2 py-0.5 text-[11px] font-medium text-[var(--muted-foreground)]">
                        {t("Expired")}
                      </span>
                    ) : (
                      <span
                        className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium tabular-nums ${
                          remaining <= 60
                            ? "bg-amber-500/15 text-amber-700 dark:text-amber-300"
                            : "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                        }`}
                      >
                        <Clock size={12} />
                        {t("Expires in {{time}}", {
                          time: formatRemaining(remaining),
                        })}
                      </span>
                    )}
                  </div>
                ) : (
                  <div>
                    <p className="text-[14px] font-medium text-[var(--foreground)]">
                      {t("No pairing code yet")}
                    </p>
                    <p className="mt-1 text-[13px] text-[var(--muted-foreground)]">
                      {t("Generate a code to pair your phone.")}
                    </p>
                  </div>
                )}
              </div>
              <div className="flex shrink-0 items-center gap-2">
                <button
                  type="button"
                  onClick={() => void handleRequestCode()}
                  disabled={requesting}
                  aria-busy={requesting}
                  className={primaryClass}
                >
                  {requesting ? (
                    <Loader2 size={15} className="animate-spin" />
                  ) : code ? (
                    <RefreshCw size={15} />
                  ) : (
                    <ShieldCheck size={15} />
                  )}
                  {requesting
                    ? t("Requesting…")
                    : code
                      ? t("Refresh code")
                      : t("Get pairing code")}
                </button>
              </div>
            </div>
          )}
          <p className="mt-4 text-[12px] leading-relaxed text-[var(--muted-foreground)]">
            {t(
              "Each refresh issues a new code and invalidates the previous one. The code expires automatically when the countdown ends.",
            )}
          </p>
          {codeError && (
            <RelayAlert
              className="mt-3"
              message={errorText(codeError)}
              detail={codeError.error}
            />
          )}
        </div>
      </SettingSection>

      <SettingSection
        title={t("Paired phones")}
        description={t(
          "Phones that can control this computer. After unpairing, a phone needs a new pairing code to connect again.",
        )}
      >
        <div className="flex items-center justify-end py-3">
          <button
            type="button"
            onClick={() => void loadPhones()}
            disabled={loadingPhones}
            aria-busy={loadingPhones}
            className={actionClass}
          >
            {loadingPhones ? (
              <Loader2 size={14} className="animate-spin" />
            ) : (
              <RefreshCw size={14} />
            )}
            {t("Refresh list")}
          </button>
        </div>

        {phones === null ? (
          phonesError ? (
            <div className="flex flex-col items-center gap-3 border-t border-[color-mix(in_srgb,var(--border)_60%,transparent)] py-8 text-center">
              <RelayAlert
                message={t("Could not load paired phones.")}
                detail={phonesError.error}
              />
              <button
                type="button"
                onClick={() => void loadPhones()}
                disabled={loadingPhones}
                className={actionClass}
              >
                {t("Retry")}
              </button>
            </div>
          ) : (
            <div
              aria-busy="true"
              className="divide-y divide-[color-mix(in_srgb,var(--border)_50%,transparent)] border-t border-[color-mix(in_srgb,var(--border)_60%,transparent)]"
            >
              {[0, 1].map((row) => (
                <div key={row} className="flex items-center gap-3 py-4">
                  <div className="h-9 w-9 animate-pulse rounded-full bg-[var(--muted)]" />
                  <div className="flex-1 space-y-2">
                    <div className="h-3.5 w-32 animate-pulse rounded bg-[var(--muted)]" />
                    <div className="h-3 w-48 animate-pulse rounded bg-[var(--muted)]" />
                  </div>
                </div>
              ))}
            </div>
          )
        ) : (
          <>
            {phonesError && (
              <RelayAlert
                className="mb-3"
                message={t("Could not load paired phones.")}
                detail={phonesError.error}
              />
            )}
            {phones.length === 0 ? (
              <div className="flex flex-col items-center gap-2 border-t border-[color-mix(in_srgb,var(--border)_60%,transparent)] py-10 text-center">
                <span className="flex h-11 w-11 items-center justify-center rounded-full bg-[var(--muted)] text-[var(--muted-foreground)]">
                  <Smartphone size={20} strokeWidth={1.4} />
                </span>
                <p className="text-[14px] font-medium text-[var(--foreground)]">
                  {t("No paired phones yet")}
                </p>
                <p className="max-w-sm text-[13px] leading-relaxed text-[var(--muted-foreground)]">
                  {t(
                    "Pair your phone with the pairing code above. Paired phones will appear here.",
                  )}
                </p>
              </div>
            ) : (
              <ul className="border-t border-[color-mix(in_srgb,var(--border)_60%,transparent)]">
                {phones.map((phone) => {
                  const name = phoneName(phone);
                  const pairedAt = formatPairedAt(phone.createdAt);
                  return (
                    <li
                      key={phone.phoneId}
                      className="flex flex-wrap items-start justify-between gap-3 border-b border-[color-mix(in_srgb,var(--border)_50%,transparent)] py-4 last:border-b-0"
                    >
                      <div className="flex min-w-0 flex-1 items-start gap-3">
                        <span className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-[var(--muted)] text-[var(--muted-foreground)]">
                          <Smartphone size={16} strokeWidth={1.7} />
                        </span>
                        <div className="min-w-0 flex-1">
                          <h3 className="break-words text-[14px] font-medium text-[var(--foreground)]">
                            {name}
                          </h3>
                          <p className="mt-0.5 select-all break-all font-mono text-[11.5px] leading-relaxed text-[var(--muted-foreground)]">
                            {phone.phoneId}
                          </p>
                          {(pairedAt || phone.scopes.length > 0) && (
                            <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[12px] text-[var(--muted-foreground)]">
                              {pairedAt && (
                                <span className="inline-flex items-center gap-1">
                                  <Clock size={12} />
                                  {t("Paired {{time}}", { time: pairedAt })}
                                </span>
                              )}
                              {phone.scopes.map((scope) => (
                                <span
                                  key={scope}
                                  className="rounded-md bg-[var(--muted)] px-1.5 py-0.5 font-mono text-[10.5px]"
                                >
                                  {scope}
                                </span>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => openUnpair(phone)}
                        disabled={unpairing || loadingPhones}
                        className={dangerGhostClass}
                      >
                        <Unlink size={14} />
                        {t("Unpair")}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </>
        )}
      </SettingSection>

      <Modal
        isOpen={unpairTarget !== null}
        onClose={closeUnpair}
        title={t("Unpair")}
        width="sm"
        closeOnBackdrop={!unpairing}
        closeOnEscape={!unpairing}
        footer={
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={closeUnpair}
              disabled={unpairing}
              className={actionClass}
            >
              {t("Cancel")}
            </button>
            <button
              type="button"
              onClick={() => void confirmUnpair()}
              disabled={unpairing}
              aria-busy={unpairing}
              className={dangerSolidClass}
            >
              {unpairing && <Loader2 size={14} className="animate-spin" />}
              {unpairing ? t("Unpairing…") : t("Unpair")}
            </button>
          </div>
        }
      >
        <div className="space-y-3 px-4 py-4">
          <p className="text-[14px] leading-relaxed text-[var(--foreground)]">
            {t("Unpair phone {{name}}?", { name: unpairTargetName })}
          </p>
          <p className="text-[13px] leading-relaxed text-[var(--muted-foreground)]">
            {t(
              "The phone will need to enter a new pairing code from this computer before it can connect again.",
            )}
          </p>
          {unpairError && (
            <RelayAlert
              message={errorText(unpairError)}
              detail={unpairError.error}
            />
          )}
        </div>
      </Modal>
    </div>
  );
}
