import { useEffect, useState, type ReactNode } from "react";
import { Alert, Button, Spin } from "antd";
import { useTranslation } from "react-i18next";
import {
  enterpriseApi,
  type EnterpriseChallenge,
} from "../../api/modules/enterprise";
import { apiErrorMessage, parseApiError } from "../../utils/apiError";
import styles from "./enterprise.module.less";
import { enterpriseVerificationUrl } from "../../utils/enterpriseApproval";

export default function EnterpriseLogin({
  logo,
  onSuccess,
}: {
  logo?: ReactNode;
  onSuccess: (token: string, locale: string) => void | Promise<void>;
}) {
  const { t } = useTranslation();
  const [challenge, setChallenge] = useState<EnterpriseChallenge | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const begin = async () => {
    setBusy(true);
    setError("");
    try {
      const next = await enterpriseApi.begin(
        t(
          (window as Window & { __DORA_CLIENT__?: boolean }).__DORA_CLIENT__
            ? "companion.deviceName"
            : "enterprise.deviceName",
        ),
      );
      // The desktop bridge opens this in the system browser. Prefer the
      // one-click direct Feishu OAuth entry when the center provides it.
      window.open(
        enterpriseVerificationUrl(
          next.direct_login_uri || next.verification_uri,
          next.user_code,
        ),
        "_blank",
        "noopener,noreferrer",
      );
      setChallenge(next);
    } catch (err) {
      setError(apiErrorMessage(err, t("enterprise.failed"), t));
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    if (!challenge) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const result = await enterpriseApi.poll(challenge.login_id);
        if (cancelled) return;
        if (result.status === "expired") {
          setChallenge(null);
          setError(t("enterprise.expired"));
          return;
        }
        if (
          result.status === "approved" &&
          result.access_token &&
          result.user
        ) {
          await onSuccess(result.access_token, result.user.locale);
          return;
        }
        // A desktop sign-in must never approve a request to link a local account.
        if (result.status !== "pending") {
          setChallenge(null);
          setError(t("enterprise.failed"));
          return;
        }
        setError("");
      } catch (err) {
        if (cancelled) return;
        setError(apiErrorMessage(err, t("enterprise.failed"), t));
        const code = parseApiError(err)?.code;
        if (code && code !== "ENTERPRISE_UNAVAILABLE") {
          setChallenge(null);
          return;
        }
      }
      if (!cancelled)
        timer = setTimeout(() => void poll(), challenge.interval * 1000);
    };
    timer = setTimeout(() => void poll(), challenge.interval * 1000);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [challenge, onSuccess, t]);

  return (
    <main className={styles.page}>
      <div className={styles.loginCard}>
        {logo}
        {error && <Alert role="alert" type="error" message={error} />}
        {challenge ? (
          <>
            <div role="status" className={styles.waiting}>
              <Spin size="small" />
              {t(
                challenge.direct_login_uri
                  ? "enterprise.waiting"
                  : "enterprise.browserStepHint",
              )}
            </div>
            <div className={styles.loginActions}>
              <Button
                type="link"
                href={enterpriseVerificationUrl(
                  challenge.direct_login_uri || challenge.verification_uri,
                  challenge.user_code,
                )}
                target="_blank"
                rel="noopener noreferrer"
              >
                {t("enterprise.openCenter")}
              </Button>
              <Button
                type="text"
                onClick={() => {
                  setChallenge(null);
                  setError("");
                }}
              >
                {t("enterprise.cancel")}
              </Button>
            </div>
          </>
        ) : (
          <Button
            type="primary"
            size="large"
            block
            onClick={() => void begin()}
            loading={busy}
          >
            {t("enterprise.signIn")}
          </Button>
        )}
      </div>
    </main>
  );
}
