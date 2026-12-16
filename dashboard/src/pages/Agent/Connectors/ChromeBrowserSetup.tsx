import { useEffect, useState } from "react";
import { Alert, Button, Space } from "antd";
import { useTranslation } from "react-i18next";

import {
  browserApi,
  type ChromeDevToolsStatus,
} from "../../../api/modules/browser";

export function ChromeBrowserSetup({ instanceId }: { instanceId?: string }) {
  const { t } = useTranslation();
  const [status, setStatus] = useState<ChromeDevToolsStatus>();
  const [pending, setPending] = useState<"install" | "open">();
  const [failed, setFailed] = useState<"status" | "install" | "open">();

  useEffect(() => {
    let active = true;
    void browserApi.chromeDevToolsStatus().then(
      (value) => {
        if (active) setStatus(value);
      },
      () => {
        if (active) setFailed("status");
      },
    );
    return () => {
      active = false;
    };
  }, []);

  async function install() {
    setPending("install");
    setFailed(undefined);
    try {
      const result = await browserApi.installChromeDevToolsBrowser();
      setStatus(result);
      if (!result.chrome_version) setFailed("install");
    } catch {
      setFailed("install");
    } finally {
      setPending(undefined);
    }
  }

  async function open() {
    if (!instanceId) return;
    setPending("open");
    setFailed(undefined);
    try {
      await browserApi.openChromeDevTools(instanceId);
    } catch {
      setFailed("open");
    } finally {
      setPending(undefined);
    }
  }

  const statusText = !status
    ? t("connectors.chrome.checking")
    : status.chrome_version
    ? t("connectors.chrome.ready", { version: status.chrome_version })
    : t("connectors.chrome.missing");

  return (
    <Alert
      type={failed ? "error" : status?.chrome_version ? "success" : "info"}
      showIcon
      message={
        pending === "install"
          ? t("connectors.chrome.installing")
          : failed
          ? t(`connectors.chrome.error.${failed}`)
          : statusText
      }
      description={
        <Space direction="vertical" size="small">
          {status?.desktop && !status.chrome_version && (
            <>
              <span>{t("connectors.chrome.installHelp")}</span>
              <Button
                loading={pending === "install"}
                disabled={Boolean(pending)}
                onClick={() => void install()}
              >
                {t("connectors.chrome.install")}
              </Button>
            </>
          )}
          {status?.chrome_version &&
            (status.runtime_ready ? (
              <>
                <span>
                  {t(
                    instanceId
                      ? "connectors.chrome.loginHelp"
                      : "connectors.chrome.saveFirst",
                  )}
                </span>
                {instanceId && (
                  <Button
                    loading={pending === "open"}
                    disabled={Boolean(pending)}
                    onClick={() => void open()}
                  >
                    {t("connectors.chrome.open")}
                  </Button>
                )}
              </>
            ) : (
              <span>{t("connectors.chrome.runtimeMissing")}</span>
            ))}
        </Space>
      }
    />
  );
}
