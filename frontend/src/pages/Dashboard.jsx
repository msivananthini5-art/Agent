import { useCallback, useEffect, useState } from "react";
import { EmptyState, ErrorState, LoadingState } from "../components/AsyncStates.jsx";
import { getDashboardSummary, getEmployees } from "../services/api.js";

export default function Dashboard({ refreshToken = 0 }) {
  const [summary, setSummary] = useState(null);
  const [employeeCount, setEmployeeCount] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retryToken, setRetryToken] = useState(0);

  const loadSummary = useCallback(async (signal) => {
    setLoading(true);
    setError("");
    try {
      const [dashboard, employees] = await Promise.all([
        getDashboardSummary({ signal }),
        getEmployees({ signal }),
      ]);
      setSummary(dashboard);
      setEmployeeCount(employees.length);
    } catch (loadError) {
      if (loadError.name !== "AbortError") {
        setError(loadError.message || "Dashboard data could not be loaded.");
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    loadSummary(controller.signal);
    return () => controller.abort();
  }, [loadSummary, refreshToken, retryToken]);

  const refresh = () => setRetryToken((value) => value + 1);
  const upcomingExpiries = summary
    ? summary.upcoming + summary.due + summary.missed
    : 0;
  const cards = summary ? [
    ["total_employees", "Total employees", employeeCount, "total"],
    ["total_licenses", "Total licenses", summary.total_licenses, "total"],
    ["active_licenses", "Active licenses", summary.active_licenses, "active"],
    ["upcoming", "Upcoming expiries", upcomingExpiries, "upcoming"],
    ["expired", "Expired licenses", summary.expired, "expired"],
  ] : [];
  const chartItems = summary ? [
    ["Upcoming", summary.upcoming, "upcoming"],
    ["Due today", summary.due, "due"],
    ["Missed alerts", summary.missed, "missed"],
    ["Expired", summary.expired, "expired"],
  ] : [];
  const chartMaximum = Math.max(1, ...chartItems.map(([, count]) => count));

  return (
    <section className="page-section">
      <div className="page-heading">
        <div>
          <p className="eyebrow">OVERVIEW</p>
          <h1>Dashboard</h1>
          <p className="muted">Live employee and license counts from your LicenseIQ database.</p>
        </div>
        <button className="button button--secondary" onClick={refresh} disabled={loading}>
          Refresh
        </button>
      </div>

      {loading && <LoadingState label="Loading dashboard summary..." />}
      {!loading && error && <ErrorState message={error} onRetry={refresh} />}
      {!loading && !error && summary && (
        <>
          <div className="stat-grid" aria-label="Employee and license summary">
            {cards.map(([key, title, count, tone]) => (
              <article className={`stat-card stat-card--${tone}`} key={key}>
                <span>{title}</span>
                <strong>{count}</strong>
              </article>
            ))}
          </div>
          <section className="surface-card dashboard-breakdown" aria-labelledby="expiry-breakdown-title">
            <div className="section-heading">
              <div>
                <h2 id="expiry-breakdown-title" className="section-title">Expiry monitoring</h2>
                <p className="muted">Current status counts for active license records.</p>
              </div>
            </div>
            <div className="dashboard-breakdown__bars">
              {chartItems.map(([label, count, tone]) => (
                <div className="dashboard-breakdown__row" key={label}>
                  <span>{label}</span>
                  <div
                    className="dashboard-breakdown__track"
                    role="img"
                    aria-label={`${label}: ${count}`}
                  >
                    <span
                      className={`dashboard-breakdown__bar dashboard-breakdown__bar--${tone}`}
                      style={{ width: `${(count / chartMaximum) * 100}%` }}
                    />
                  </div>
                  <strong>{count}</strong>
                </div>
              ))}
            </div>
            {(summary.due > 0 || summary.missed > 0) && (
              <p className="notice" role="status">
                Attention: {summary.due} license(s) are due for an alert today and
                {" "}{summary.missed} have missed their alert date.
              </p>
            )}
          </section>
        </>
      )}
      {!loading && !error && summary?.total_licenses === 0 && (
        <EmptyState
          title="No licenses have been uploaded."
          message="Upload your validated Excel workbook to get started."
        />
      )}

    </section>
  );
}
