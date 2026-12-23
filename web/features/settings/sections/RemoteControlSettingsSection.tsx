"use client";

import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Loader2, RefreshCw, Smartphone, TriangleAlert } from "lucide-react";
import {
  SettingSection,
  SettingsPageHeader,
  subPanelClass,
} from "@/components/settings/shared";
import { Toggle } from "@/components/settings/Toggle";
import {
  getRemoteEnabled,
  hasDesktopRelayBridge,
  setRemoteEnabled,
  type RelayFailure,
} from "@/lib/desktop-relay";

const actionClass =
  "inline-flex items-center justify-center gap-1.5 rounded-lg px-2.5 py-2 text-xs text-[var(--muted-foreground)] transition-colors hover:bg-[var(--muted)] hover:text-[var(--foreground)] disabled:opacity-50";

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

  // 缺省 true：与壳 relay_config.json 缺键默认开启保持一致，加载完成前不闪「关」。
  const [enabled, setEnabled] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<RelayFailure | null>(null);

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

  // 初始读取：只读壳本地配置（不打网络）。
  useEffect(() => {
    if (!bridgeAvailable) return;
    let cancelled = false;
    void (async () => {
      const result = await getRemoteEnabled();
      if (cancelled) return;
      if (result.ok) {
        setEnabled(result.remoteEnabled);
        setError(null);
        setLoaded(true);
      } else {
        setError(result);
        setLoaded(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bridgeAvailable]);

  const reload = useCallback(async () => {
    setError(null);
    const result = await getRemoteEnabled();
    if (result.ok) {
      setEnabled(result.remoteEnabled);
      setLoaded(true);
    } else {
      setError(result);
      setLoaded(false);
    }
  }, []);

  const handleToggle = useCallback(
    async (next: boolean) => {
      if (saving || !loaded) return;
      setSaving(true);
      setError(null);
      setEnabled(next);
      try {
        const result = await setRemoteEnabled(next);
        if (result.ok) {
          setEnabled(result.remoteEnabled);
          return;
        }
        setError(result);
        // 壳是「先写本地、再上报中继」：上报失败时本地值可能已经变了。
        // 重读本地真值，避免开关显示与磁盘配置相反（下次启动会按本地值对齐）。
        const truth = await getRemoteEnabled();
        if (truth.ok) setEnabled(truth.remoteEnabled);
      } finally {
        setSaving(false);
      }
    },
    [loaded, saving],
  );

  const header = (
    <SettingsPageHeader
      title={t("Remote control")}
      description={t(
        "When enabled, phones signed in to the same account can connect to this computer.",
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
              "Phone remote control is available in the ThinkBuddy desktop app. Open this page there to connect your phone.",
            )}
          </p>
        </div>
      </div>
    );
  }

  return (
    <div>
      {header}

      <SettingSection
        title={t("Allow mobile devices to connect remotely")}
      >
        <div className={`${subPanelClass} mt-4 p-4 sm:p-5`}>
          {!loaded && !error ? (
            <div
              aria-busy="true"
              className="flex items-center justify-between gap-4"
            >
              <div className="flex-1 space-y-2">
                <div className="h-4 w-24 animate-pulse rounded bg-[var(--muted)]/60" />
                <div className="h-3 w-full max-w-sm animate-pulse rounded bg-[var(--muted)]/50" />
              </div>
              <div className="h-5 w-9 animate-pulse rounded-full bg-[var(--muted)]/60" />
            </div>
          ) : !loaded && error ? (
            <div className="flex flex-col items-start gap-3">
              <RelayAlert
                className="w-full"
                message={errorText(error)}
                detail={error.error}
              />
              <button
                type="button"
                onClick={() => void reload()}
                className={actionClass}
              >
                <RefreshCw size={14} />
                {t("Retry")}
              </button>
            </div>
          ) : (
            <>
              <div className="flex items-start justify-between gap-4">
                <div className="min-w-0">
                  <p className="text-[14px] font-medium text-[var(--foreground)]">
                    {enabled ? t("On") : t("Off")}
                  </p>
                  <p className="mt-1 text-[13px] leading-relaxed text-[var(--muted-foreground)]">
                    {enabled
                      ? t(
                          "Phones signed in to the same account can discover this computer and connect with one tap.",
                        )
                      : t(
                          "Phones cannot connect to this computer right now. Existing phone connections are disconnected; turning this back on lets them connect again without re-pairing.",
                        )}
                  </p>
                </div>
                <div className="flex shrink-0 items-center gap-2 pt-0.5">
                  {saving && (
                    <Loader2
                      size={14}
                      className="animate-spin text-[var(--muted-foreground)]"
                    />
                  )}
                  <Toggle
                    checked={enabled}
                    disabled={saving}
                    onChange={(next) => void handleToggle(next)}
                  />
                </div>
              </div>
              {saving && (
                <p
                  role="status"
                  className="mt-3 text-[12px] text-[var(--muted-foreground)]"
                >
                  {t("Saving…")}
                </p>
              )}
              {error && (
                <RelayAlert
                  className="mt-3"
                  message={errorText(error)}
                  detail={error.error}
                />
              )}
            </>
          )}
        </div>
      </SettingSection>
    </div>
  );
}
