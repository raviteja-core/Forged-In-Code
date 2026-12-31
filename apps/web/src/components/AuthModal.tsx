import React, { useEffect, useState } from "react";
import { X } from "lucide-react";
import { ApiError } from "../api";
import { useAuth } from "../auth";

export const AuthModal: React.FC = () => {
  const { authModalOpen, authModalMode, closeAuthModal, login, register } = useAuth();
  const [mode, setMode] = useState<"login" | "register">(authModalMode);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<{ message: string; correlationId?: string } | null>(null);

  useEffect(() => {
    if (authModalOpen) {
      setMode(authModalMode);
      setError(null);
    }
  }, [authModalOpen, authModalMode]);

  useEffect(() => {
    if (!authModalOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") closeAuthModal();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [authModalOpen, closeAuthModal]);

  if (!authModalOpen) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);

    if (!email.trim()) {
      setError({ message: "Email address is required." });
      return;
    }
    if (mode === "register" && password.length < 8) {
      setError({ message: "Password must be at least 8 characters." });
      return;
    }
    if (!password) {
      setError({ message: "Password is required." });
      return;
    }

    setSubmitting(true);
    try {
      if (mode === "login") {
        await login(email, password);
      } else {
        await register(email, password);
      }
      setPassword("");
    } catch (err) {
      if (err instanceof ApiError) {
        setError({ message: err.message, correlationId: err.correlationId });
      } else {
        setError({ message: "Authentication request failed." });
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="modal-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="auth-modal-title"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) closeAuthModal();
      }}
    >
      <div className="modal-card">
        <div className="modal-header">
          <h2 id="auth-modal-title" className="modal-title">
            {mode === "login" ? "Sign in to ForgeRun" : "Create ForgeRun account"}
          </h2>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={closeAuthModal}
            aria-label="Close dialog"
          >
            <X size={14} />
          </button>
        </div>

        <div className="modal-body">
          <div className="mode-switch" role="tablist">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "login"}
              className={mode === "login" ? "active" : ""}
              onClick={() => {
                setMode("login");
                setError(null);
              }}
            >
              Sign in
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "register"}
              className={mode === "register" ? "active" : ""}
              onClick={() => {
                setMode("register");
                setError(null);
              }}
            >
              Create account
            </button>
          </div>

          {error && (
            <div className="banner banner-err" role="alert">
              <div>
                <div>{error.message}</div>
                {error.correlationId && (
                  <div className="banner-meta">corr: {error.correlationId}</div>
                )}
              </div>
            </div>
          )}

          <form onSubmit={(e) => void handleSubmit(e)}>
            <div className="form-field">
              <label className="form-label" htmlFor="auth-email">
                Email
              </label>
              <input
                id="auth-email"
                type="email"
                className="input"
                autoComplete="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@example.com"
                autoFocus
                required
              />
            </div>

            <div className="form-field">
              <label className="form-label" htmlFor="auth-password">
                Password {mode === "register" ? "(min 8 characters)" : ""}
              </label>
              <input
                id="auth-password"
                type="password"
                className="input"
                autoComplete={mode === "login" ? "current-password" : "new-password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder={mode === "register" ? "At least 8 characters" : "Password"}
                required
              />
            </div>

            <button
              type="submit"
              className="btn btn-primary"
              style={{ width: "100%", height: "32px", marginTop: "4px" }}
              disabled={submitting}
            >
              {submitting
                ? mode === "login"
                  ? "Signing in..."
                  : "Creating account..."
                : mode === "login"
                  ? "Sign in"
                  : "Create account"}
            </button>
          </form>

          <div className="modal-hint">
            Local development environments may seed{" "}
            <span className="mono">demo@forgerun.io</span> when{" "}
            <span className="mono">DEMO_PASSWORD</span> is configured on the API.
          </div>
        </div>
      </div>
    </div>
  );
};
