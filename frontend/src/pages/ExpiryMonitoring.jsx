import { useCallback, useEffect, useState } from "react";
import { EmptyState, ErrorState, LoadingState } from "../components/AsyncStates.jsx";
import StatusBadge from "../components/StatusBadge.jsx";
import AgentMonitor from "./AgentMonitor.jsx";
import AlertHistory from "./AlertHistory.jsx";
import { getLicenses } from "../services/api.js";

const STATUSES = ["UPCOMING", "DUE", "MISSED", "EXPIRED"];

function displayDate(value) {
  return value ? new Date(`${value}T00:00:00`).toLocaleDateString() : "—";
}

function ExpiryRecords() {
  const [status, setStatus] = useState("UPCOMING");
  const [page, setPage] = useState(1);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retryToken, setRetryToken] = useState(0);

  const loadRecords = useCallback(async (signal) => {
    setLoading(true);
    setError("");
    try {
      setData(await getLicenses({ page, pageSize: 10, status, signal }));
    } catch (loadError) {
      if (loadError.name !== "AbortError") {
        setError(loadError.message || "Expiry records could not be loaded.");
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [page, status]);

  useEffect(() => {
    const controller = new AbortController();
    loadRecords(controller.signal);
    return () => controller.abort();
  }, [loadRecords, retryToken]);

  const refresh = () => setRetryToken((value) => value + 1);
  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;

  return (
    <section className="page-section expiry-records">
      <div className="page-heading">
        <div>
          <h2 className="section-title">Expiry records</h2>
          <p className="muted">Upcoming, due, missed, and expired licenses from the database.</p>
        </div>
        <button className="button button--secondary" onClick={refresh} disabled={loading}>Refresh</button>
      </div>
      <div className="toolbar">
        <label className="field">
          Status
          <select
            value={status}
            onChange={(event) => {
              setStatus(event.target.value);
              setPage(1);
            }}
          >
            {STATUSES.map((value) => <option key={value} value={value}>{value}</option>)}
          </select>
        </label>
        {data && <span className="muted">{data.total} matching records</span>}
      </div>
      {loading && <LoadingState label="Loading expiry records..." />}
      {!loading && error && <ErrorState message={error} onRetry={refresh} />}
      {!loading && !error && data?.items.length === 0 && (
        <EmptyState title={`No ${status.toLowerCase()} licenses.`} message="Records appear here when their database status matches this filter." />
      )}
      {!loading && !error && data?.items.length > 0 && (
        <div className="surface-card">
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr><th>License / employee</th><th>Start date</th><th>End date</th><th>Alert date</th><th>Status</th></tr>
              </thead>
              <tbody>
                {data.items.map((license) => (
                  <tr key={license.id}>
                    <td>
                      <span className="primary-cell">{license.license_name}</span>
                      <span className="secondary-cell">{license.employee_name} · {license.employee_id}</span>
                    </td>
                    <td>{displayDate(license.start_date)}</td>
                    <td>{displayDate(license.end_date)}</td>
                    <td>{displayDate(license.alert_date)}</td>
                    <td><StatusBadge value={license.status || "INACTIVE"} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="pagination">
            <span>Page {data.page} of {totalPages}</span>
            <div className="pagination-actions">
              <button
                className="button button--secondary button--small"
                disabled={page <= 1 || loading}
                onClick={() => setPage((value) => Math.max(1, value - 1))}
              >Previous</button>
              <button
                className="button button--secondary button--small"
                disabled={page >= totalPages || loading}
                onClick={() => setPage((value) => value + 1)}
              >Next</button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}

export default function ExpiryMonitoring() {
  return (
    <div className="expiry-monitoring-page">
      <section className="page-section">
        <div className="page-heading">
          <div>
            <p className="eyebrow">EXPIRY AND DELIVERY</p>
            <h1>Expiry Monitoring / Alert History</h1>
            <p className="muted">Monitor expiry status, alert delivery, scheduler health, and recent failures.</p>
          </div>
        </div>
      </section>
      <ExpiryRecords />
      <AlertHistory />
      <AgentMonitor />
    </div>
  );
}
