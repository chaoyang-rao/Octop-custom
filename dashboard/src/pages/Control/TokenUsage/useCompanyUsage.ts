import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  companyUsageApi,
  type CompanyUsageSummary,
} from "../../../api/modules/companyUsage";
import { apiErrorMessage } from "../../../utils/apiError";

export function useCompanyUsage(query: string, enabled = true) {
  const { t } = useTranslation();
  const [data, setData] = useState<CompanyUsageSummary>();
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [paused, setPaused] = useState(document.visibilityState !== "visible");
  const [retry, setRetry] = useState(0);
  const refresh = useCallback(() => setRetry((value) => value + 1), []);
  const generation = useRef(0);
  const current = useRef<CompanyUsageSummary>();
  const queryRef = useRef(query);
  useEffect(() => {
    const id = ++generation.current;
    if (queryRef.current !== query) {
      current.current = undefined;
      setData(undefined);
      queryRef.current = query;
    }
    if (!enabled) {
      setPaused(true);
      setRefreshing(false);
      return;
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    let active = true;
    const fetchData = async () => {
      if (document.visibilityState !== "visible") {
        setPaused(true);
        return;
      }
      setPaused(false);
      controller?.abort();
      const requestController = new AbortController();
      controller = requestController;
      setLoading(!current.current);
      setRefreshing(true);
      try {
        const next = await companyUsageApi.summary(
          query,
          requestController.signal,
        );
        if (
          !active ||
          generation.current !== id ||
          requestController.signal.aborted
        )
          return;
        current.current = next;
        setData(next);
        setError("");
      } catch (err) {
        if (
          active &&
          generation.current === id &&
          !requestController.signal.aborted
        )
          setError(apiErrorMessage(err, t("companyUsage.loadFailed"), t));
      } finally {
        if (
          active &&
          generation.current === id &&
          controller === requestController
        ) {
          setLoading(false);
          setRefreshing(false);
          if (document.visibilityState === "visible")
            timer = setTimeout(() => void fetchData(), 30000);
        }
      }
    };
    const visibility = () => {
      clearTimeout(timer);
      if (document.visibilityState === "visible") void fetchData();
      else {
        controller?.abort();
        setPaused(true);
        setRefreshing(false);
      }
    };
    void fetchData();
    document.addEventListener("visibilitychange", visibility);
    return () => {
      active = false;
      generation.current += 1;
      clearTimeout(timer);
      controller?.abort();
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [query, retry, t, enabled]);
  return { data, loading, refreshing, error, paused, refresh };
}
