import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import {
  clearTokens,
  fetchMe,
  getStoredRefreshToken,
  loginAccount,
  logoutAccount,
  refreshAccessToken,
  registerAccount,
  setSessionExpiredHandler,
  setTokens,
} from "./api";
import type { UserInfo } from "./types";

interface AuthContextValue {
  user: UserInfo | null;
  initializing: boolean;
  authModalOpen: boolean;
  authModalMode: "login" | "register";
  openAuthModal: (mode?: "login" | "register") => void;
  closeAuthModal: () => void;
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [user, setUser] = useState<UserInfo | null>(null);
  const [initializing, setInitializing] = useState<boolean>(() => Boolean(getStoredRefreshToken()));
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [authModalMode, setAuthModalMode] = useState<"login" | "register">("login");

  useEffect(() => {
    setSessionExpiredHandler(() => {
      setUser(null);
    });
    return () => setSessionExpiredHandler(null);
  }, []);

  useEffect(() => {
    let active = true;
    const stored = getStoredRefreshToken();
    if (!stored) {
      setInitializing(false);
      return;
    }

    (async () => {
      try {
        const token = await refreshAccessToken();
        if (!token) {
          if (active) setUser(null);
          return;
        }
        const me = await fetchMe();
        if (active) setUser(me);
      } catch {
        // Keep refresh token only if transient network failure; clearTokens already ran on 401
        if (active) setUser(null);
      } finally {
        if (active) setInitializing(false);
      }
    })();

    return () => {
      active = false;
    };
  }, []);

  const openAuthModal = useCallback((mode: "login" | "register" = "login") => {
    setAuthModalMode(mode);
    setAuthModalOpen(true);
  }, []);

  const closeAuthModal = useCallback(() => {
    setAuthModalOpen(false);
  }, []);

  const login = useCallback(async (email: string, password: string) => {
    const res = await loginAccount(email.trim(), password);
    setTokens(res.access_token, res.refresh_token);
    setUser(res.user);
    setAuthModalOpen(false);
  }, []);

  const register = useCallback(async (email: string, password: string) => {
    const res = await registerAccount(email.trim(), password);
    setTokens(res.access_token, res.refresh_token);
    setUser(res.user);
    setAuthModalOpen(false);
  }, []);

  const logout = useCallback(async () => {
    const refreshToken = getStoredRefreshToken();
    clearTokens();
    setUser(null);
    await logoutAccount(refreshToken);
  }, []);

  return (
    <AuthContext.Provider
      value={{
        user,
        initializing,
        authModalOpen,
        authModalMode,
        openAuthModal,
        closeAuthModal,
        login,
        register,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}
