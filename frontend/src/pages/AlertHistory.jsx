import { useCallback, useEffect, useState } from "react";
import { EmptyState, ErrorState, LoadingState } from "../components/AsyncStates.jsx";
import StatusBadge from "../components/StatusBadge.jsx";
import { getAlertHistory } from "../services/api.js";

function displayDate(value) {
  return value ? new Date(`${value}T00:00:00`).toLocaleDateString() : "—";
}

export default function AlertHistory() {
  const [page, setPage] = useState(1);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retryToken, setRetryToken] = useState(0);

  const loadHistory = useCallback(async (signal) => {
    setLoading(true);
    setError("");
    try {
      setData(await getAlertHistory({ page, pageSize: 10, signal }));
    } catch (loadError) {
      if (loadError.name !== "AbortError") {
        setError(loadError.message || "Alert history could not be loaded.");
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [page]);

  useEffect(() => {
    const controller = new AbortController();
    loadHistory(controller.signal);
    return () => controller.abort();
  }, [loadHistory, retryToken]);

  const retry = () => setRetryToken((value) => value + 1);
  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;

  return (
    <section className="page-section">
      <div className="page-heading">
        <div>
          <p className="eyebrow">AUDIT TRAIL</p>
          <h1>Alert history</h1>
          <p className="muted">One record per license and expiry cycle, including delivery state.</p>
        </div>
        <button className="button button--secondary" onClick={retry} disabled={loading}>
          Refresh
        </button>
      </div>
      {loading && <LoadingState label="Loading alert history..." />}
      {!loading && error && <ErrorState message={error} onRetry={retry} />}
      {!loading && !error && data?.items.length === 0 && (
        <EmptyState
          title="No alert history yet."
          message="History appears after deterministic agent processing or a renewal update."
        />
      )}
      {!loading && !error && data?.items.length > 0 && (
        <div className="surface-card">
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>License / employee</th>
                  <th>Alert date</th>
                  <th>Expiry cycle</th>
                  <th>Status</th>
                  <th>Sent at</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((item) => (
                  <tr key={item.id}>
                    <td>
                      <span className="primary-cell">{item.license_name}</span>
                      <span className="secondary-cell">Employee ID: {item.employee_id}</span>
                    </td>
                    <td>{displayDate(item.alert_date)}</td>
                    <td>{displayDate(item.end_date)}</td>
                    <td><StatusBadge value={item.status} /></td>
                    <td>{item.sent_at ? new Date(item.sent_at).toLocaleString() : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="pagination">
            <span>{data.total} history records · Page {data.page} of {totalPages}</span>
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
