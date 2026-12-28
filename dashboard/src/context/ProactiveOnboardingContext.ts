import { createContext, useContext } from "react";

export const ProactiveOnboardingContext = createContext<{
  open: () => void;
  migrationAvailable: boolean;
} | null>(null);

export function useProactiveOnboarding() {
  return useContext(ProactiveOnboardingContext);
}
