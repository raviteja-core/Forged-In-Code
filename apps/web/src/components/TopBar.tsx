import React from "react";
import { useAuth } from "../auth";

export type AppView = "workbench" | "history" | "system";

interface TopBarProps {
  activeView: AppView;
  onChangeView: (view: AppView) => void;
}

export const TopBar: React.FC<TopBarProps> = ({ activeView, onChangeView }) => {
  const { user, initializing, openAuthModal, logout } = useAuth();

  return (
    <header className="topbar">
      <div className="topbar-left">
        <button
          type="button"
          className="brand"
          onClick={() => onChangeView("workbench")}
          aria-label="ForgeRun Workbench"
        >
          <span className="brand-mark" aria-hidden="true">
            <span className="brand-mark-inner" />
          </span>
          <span className="brand-text">ForgeRun</span>
        </button>

        <nav className="topbar-nav" aria-label="Primary navigation">
          <button
            type="button"
            className={`nav-tab ${activeView === "workbench" ? "active" : ""}`}
            onClick={() => onChangeView("workbench")}
          >
            Problems
          </button>
          <button
            type="button"
            className={`nav-tab ${activeView === "history" ? "active" : ""}`}
            onClick={() => onChangeView("history")}
          >
            History
          </button>
          <button
            type="button"
            className={`nav-tab ${activeView === "system" ? "active" : ""}`}
            onClick={() => onChangeView("system")}
          >
            System
          </button>
        </nav>
      </div>

      <div className="topbar-right">
        {initializing ? (
          <span className="mono" style={{ fontSize: "11px", color: "var(--ink-muted)" }}>
            restoring...
          </span>
        ) : user ? (
          <>
            <span className="user-pill" title={user.email}>
              {user.email}
            </span>
            <button type="button" className="btn btn-sm" onClick={() => void logout()}>
              Sign out
            </button>
          </>
        ) : (
          <button
            type="button"
            className="btn btn-sm btn-primary"
            onClick={() => openAuthModal("login")}
          >
            Sign in
          </button>
        )}
      </div>
    </header>
  );
};
