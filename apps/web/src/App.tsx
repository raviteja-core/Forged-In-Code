import React, { useState } from "react";
import { AuthProvider } from "./auth";
import { AuthModal } from "./components/AuthModal";
import { HistoryView } from "./components/HistoryView";
import { SystemView } from "./components/SystemView";
import { TopBar, type AppView } from "./components/TopBar";
import { WorkbenchView } from "./components/WorkbenchView";

const AppShell: React.FC = () => {
  const [activeView, setActiveView] = useState<AppView>("workbench");
  const [selectedProblemSlug, setSelectedProblemSlug] = useState<string | null>(null);
  const [workbenchKey, setWorkbenchKey] = useState(0);

  const handleOpenProblem = (slug: string) => {
    setSelectedProblemSlug(slug);
    setWorkbenchKey((k) => k + 1);
    setActiveView("workbench");
  };

  return (
    <div className="app-shell">
      <TopBar activeView={activeView} onChangeView={setActiveView} />

      <div
        style={{
          display: activeView === "workbench" ? "flex" : "none",
          flex: 1,
          minHeight: 0,
          flexDirection: "column",
          overflow: "hidden",
        }}
      >
        <WorkbenchView
          key={workbenchKey}
          initialProblemSlug={selectedProblemSlug}
          onSelectProblemSlug={setSelectedProblemSlug}
        />
      </div>

      {activeView === "history" && (
        <main className="main-content">
          <HistoryView onOpenProblem={handleOpenProblem} />
        </main>
      )}

      {activeView === "system" && (
        <main className="main-content">
          <SystemView />
        </main>
      )}

      <AuthModal />
    </div>
  );
};

export const App: React.FC = () => {
  return (
    <AuthProvider>
      <AppShell />
    </AuthProvider>
  );
};
