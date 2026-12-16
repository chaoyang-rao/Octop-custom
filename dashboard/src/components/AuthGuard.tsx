import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Spin } from "antd";
import { clearAuthToken, getAuthToken } from "../api/request";
import { authApi, type OctopUser } from "../api/modules/auth";
import { applyUserLocale } from "../utils/locale";
import { isNetworkFetchError } from "../utils/networkError";
import { CurrentUserProvider } from "../hooks/useCurrentUser";
import BootOfflinePanel from "./BootOfflinePanel";
import { startChatFaultReporting } from "../utils/chatFaultReporting";

interface AuthGuardProps {
  children: React.ReactNode;
  loginPath?: string;
}

/**
 * Gate every protected route on (a) the initial admin existing and
 * (b) a valid JWT in localStorage. Octop always requires auth — there is
 * no "password protection disabled" mode like finnie had.
 *
 * Always wait for ``/api/setup/status`` (and ``/auth/me`` when a token
 * exists) before mounting children. Optimistic shell render with a stale
 * token would fire ``/api/agents`` / capabilities / update probes and get
 * 503'd by setup lockdown on first boot.
 *
 * When unauthenticated we must NOT render children: MainLayout / AgentProvider
 * would fire authenticated APIs, trip the 401 interceptor, and race the
 * navigate back to ``/login``.
 *
 * When the backend is unreachable (offline / Failed to fetch), show an
 * explicit offline panel with Retry instead of mounting a blank shell.
 *
 * Auth is checked on mount, credential changes, and explicit offline retry. Do not put
 * ``navigate`` in the effect deps: under ``BrowserRouter``, React Router's
 * navigate identity changes with the location, which would re-run the gate
 * on every sidebar click and flash a full-page spinner.
 */
export default function AuthGuard({
  children,
  loginPath = "/login",
}: AuthGuardProps) {
  const navigate = useNavigate();
  const navigateRef = useRef(navigate);
  navigateRef.current = navigate;
  const loginPathRef = useRef(loginPath);
  loginPathRef.current = loginPath;

  const [checking, setChecking] = useState(true);
  const [authed, setAuthed] = useState(false);
  const [user, setUser] = useState<OctopUser | null>(null);
  const [offline, setOffline] = useState(false);
  const [retryKey, setRetryKey] = useState(0);
  const [companyAuthority, setCompanyAuthority] = useState<string | null>(null);
  const userId = user?.id;
  useEffect(() => {
    if (authed && companyAuthority && userId !== undefined)
      return startChatFaultReporting(companyAuthority, userId);
  }, [authed, companyAuthority, userId]);
  const tokenRef = useRef(getAuthToken());
  const verifiedUserId = useRef<number | null>(null);
  const restartAuth = useCallback(() => {
    setChecking(true);
    setAuthed(false);
    setUser(null);
    setOffline(false);
    setRetryKey((key) => key + 1);
  }, []);

  useEffect(() => {
    const checkChangedToken = () => {
      const token = getAuthToken();
      if (token === tokenRef.current) return;
      tokenRef.current = token;
      restartAuth();
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === "auth_token" || event.key === null) checkChangedToken();
    };
    window.addEventListener("storage", onStorage);
    window.addEventListener("focus", checkChangedToken);
    return () => {
      window.removeEventListener("storage", onStorage);
      window.removeEventListener("focus", checkChangedToken);
    };
  }, [restartAuth]);

  useEffect(() => {
    let cancelled = false;

    const check = async () => {
      setOffline(false);
      try {
        const status = await authApi.getAuthStatus();
        if (cancelled) return;

        // No admin yet → push to setup wizard; drop any leftover JWT from a
        // previous install so background prefetch cannot stampede lockdown.
        if (status.setup_required) {
          clearAuthToken();
          if (!cancelled) navigateRef.current("/setup", { replace: true });
          return;
        }

        // Setup done. Need a token.
        const token = getAuthToken();
        tokenRef.current = token;
        if (!token) {
          if (!cancelled) {
            setAuthed(false);
            // Stay on the spinner until navigation away completes — do not
            // flip ``checking`` off or children would mount and 401→/login.
            navigateRef.current(loginPathRef.current, { replace: true });
          }
          return;
        }

        // Validate the token by hitting /auth/me. On 401 the request.ts
        // interceptor already kicks the user back to /login, so we just
        // need to swallow the throw here.
        try {
          const me = await authApi.me();
          if (cancelled) return;
          if (getAuthToken() !== token) {
            tokenRef.current = getAuthToken();
            restartAuth();
            return;
          }
          await applyUserLocale(me.locale);
          if (cancelled) return;
          if (getAuthToken() !== token) {
            tokenRef.current = getAuthToken();
            restartAuth();
            return;
          }
          if (
            verifiedUserId.current !== null &&
            verifiedUserId.current !== me.id
          ) {
            // A full load also drops module-level private caches from the previous user.
            window.location.reload();
            return;
          }
          verifiedUserId.current = me.id;
          setCompanyAuthority(
            status.enterprise_login
              ? status.enterprise_authority_url ?? null
              : null,
          );
          setUser(me);
          setAuthed(true);
          setChecking(false);
        } catch (err) {
          if (cancelled) return;
          if (isNetworkFetchError(err)) {
            setOffline(true);
            setChecking(false);
            setAuthed(false);
            return;
          }
          setAuthed(false);
          navigateRef.current(loginPathRef.current, { replace: true });
        }
      } catch (err) {
        if (cancelled) return;
        // Backend unreachable (or setup/status otherwise failed) — do not
        // mount MainLayout with a null user (that produced a blank white
        // shell with no recovery action).
        void err;
        setOffline(true);
        setChecking(false);
        setAuthed(false);
      }
    };

    void check();
    return () => {
      cancelled = true;
    };
  }, [retryKey, restartAuth]);

  if (offline) {
    return (
      <BootOfflinePanel
        onRetry={() => {
          setChecking(true);
          setAuthed(false);
          setOffline(false);
          setRetryKey((k) => k + 1);
        }}
      />
    );
  }

  if (checking || !authed) {
    return (
      <div
        style={{
          height: "100dvh",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          background: "var(--fn-bg-layout)",
        }}
      >
        <Spin size="large" />
      </div>
    );
  }

  return (
    <CurrentUserProvider user={user} setUser={setUser}>
      {children}
    </CurrentUserProvider>
  );
}
