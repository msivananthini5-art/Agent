import { useState } from "react";
import AIAssistant from "./pages/AIAssistant.jsx";
import Dashboard from "./pages/Dashboard.jsx";
import EmployeeManagement from "./pages/EmployeeManagement.jsx";
import ExpiryMonitoring from "./pages/ExpiryMonitoring.jsx";
import Licenses from "./pages/Licenses.jsx";
import Login from "./pages/Login.jsx";
import { setAccessToken } from "./services/api.js";
import "./App.css";

export default function App() {
  const [page, setPage] = useState("dashboard");
  const [refreshToken, setRefreshToken] = useState(0);
  const [authenticated, setAuthenticated] = useState(false);
  const pages = {
    dashboard: "Dashboard",
    employees: "Employee Management",
    licenses: "License Management",
    expiry: "Expiry Monitoring",
    assistant: "AI Assistant",
  };
  const refreshData = () => setRefreshToken((value) => value + 1);
  const authenticate = (token) => {
    setAccessToken(token);
    setAuthenticated(true);
  };
  const logout = () => {
    setAccessToken("");
    setAuthenticated(false);
    setPage("dashboard");
  };

  if (!authenticated) {
    return <Login onAuthenticated={authenticate} />;
  }

  return (
    <div className="app-shell">
      <header className="app-header">
        <a className="brand" href="#" onClick={(event) => {
          event.preventDefault();
          setPage("dashboard");
        }}>
          <span className="brand-mark">L</span>
          <span>License<span className="brand-accent">IQ</span></span>
        </a>
        <nav className="primary-nav" aria-label="Main navigation">
          {Object.entries(pages).map(([key, title]) => (
            <button
              key={key}
              className={`nav-link${page === key ? " nav-link--active" : ""}`}
              aria-current={page === key ? "page" : undefined}
              onClick={() => setPage(key)}
            >
              {title}
            </button>
          ))}
        </nav>
        <div className="header-actions">
          <button className="button button--secondary button--small" onClick={logout}>
            Sign out
          </button>
        </div>
      </header>

      <main className="app-main">
        {page === "dashboard" && (
          <Dashboard
            refreshToken={refreshToken}
          />
        )}
        {page === "employees" && (
          <EmployeeManagement
            refreshToken={refreshToken}
            onDataChanged={refreshData}
          />
        )}
        {page === "licenses" && <Licenses onDataChanged={refreshData} />}
        {page === "expiry" && <ExpiryMonitoring />}
        {page === "assistant" && <AIAssistant />}
      </main>
      <footer className="app-footer">LicenseIQ · Renewal visibility, grounded in your database</footer>
    </div>
  );
}
