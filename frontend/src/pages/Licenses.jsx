import { useCallback, useEffect, useState } from "react";
import { EmptyState, ErrorState, LoadingState } from "../components/AsyncStates.jsx";
import StatusBadge from "../components/StatusBadge.jsx";
import {
  analyzeLicense,
  createLicense,
  getLicense,
  getLicenses,
  getLicenseRenewalHistory,
  updateLicense,
} from "../services/api.js";

function displayDate(value) {
  return value ? new Date(`${value}T00:00:00`).toLocaleDateString() : "—";
}

export default function Licenses({ onDataChanged }) {
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("");
  const [refreshToken, setRefreshToken] = useState(0);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [selectedId, setSelectedId] = useState(null);
  const [detail, setDetail] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [renewalDate, setRenewalDate] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveMessage, setSaveMessage] = useState("");
  const [analysis, setAnalysis] = useState(null);
  const [analysisLoading, setAnalysisLoading] = useState(false);
  const [analysisError, setAnalysisError] = useState("");
  const [renewalHistory, setRenewalHistory] = useState([]);
  const [renewalConfirmation, setRenewalConfirmation] = useState(false);
  const [addingLicense, setAddingLicense] = useState(false);
  const [addSaving, setAddSaving] = useState(false);
  const [addError, setAddError] = useState("");
  const [newLicense, setNewLicense] = useState({
    employee_id: "",
    employee_name: "",
    department: "",
    license_name: "",
    license_key: "",
    start_date: "",
    end_date: "",
  });

  const loadLicenses = useCallback(async (signal) => {
    setLoading(true);
    setError("");
    try {
      setData(await getLicenses({
        page,
        pageSize: 10,
        search,
        status,
        signal,
      }));
    } catch (loadError) {
      if (loadError.name !== "AbortError") {
        setError(loadError.message || "Licenses could not be loaded.");
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [page, search, status]);

  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => loadLicenses(controller.signal), 180);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [loadLicenses, refreshToken]);

  const openDetails = async (id) => {
    setSelectedId(id);
    setDetail(null);
    setDetailError("");
    setSaveMessage("");
    setAnalysis(null);
    setAnalysisError("");
    setRenewalHistory([]);
    setRenewalConfirmation(false);
    setDetailLoading(true);
    try {
      const [license, history] = await Promise.all([
        getLicense(id),
        getLicenseRenewalHistory(id),
      ]);
      setDetail(license);
      setRenewalDate(license.end_date);
      setRenewalHistory(history);
    } catch (loadError) {
      setDetailError(loadError.message || "License details could not be loaded.");
    } finally {
      setDetailLoading(false);
    }
  };

  const closeDetails = () => {
    setSelectedId(null);
    setDetail(null);
  };

  const saveRenewal = async (event) => {
    event.preventDefault();
    if (!detail || saving) return;
    setRenewalConfirmation(true);
  };

  const confirmRenewal = async () => {
    if (!detail || saving || !renewalConfirmation) return;
    setSaving(true);
    setSaveMessage("");
    setDetailError("");
    try {
      const updated = await updateLicense(detail.id, { end_date: renewalDate });
      setDetail(updated);
      setRenewalConfirmation(false);
      setSaveMessage("Expiry date updated. The previous alert history was preserved.");
      setRefreshToken((value) => value + 1);
      onDataChanged?.();
      try {
        setRenewalHistory(await getLicenseRenewalHistory(detail.id));
      } catch (historyFailure) {
        setDetailError(`Renewal saved, but renewal history could not be refreshed: ${historyFailure.message}`);
      }
    } catch (saveError) {
      setDetailError(saveError.message || "The expiry date could not be updated.");
    } finally {
      setSaving(false);
    }
  };

  const saveNewLicense = async (event) => {
    event.preventDefault();
    if (addSaving) return;
    if (newLicense.start_date > newLicense.end_date) {
      setAddError("Start Date must be on or before End Date.");
      return;
    }
    setAddSaving(true);
    setAddError("");
    try {
      await createLicense(newLicense);
      setAddingLicense(false);
      setNewLicense({
        employee_id: "",
        employee_name: "",
        department: "",
        license_name: "",
        license_key: "",
        start_date: "",
        end_date: "",
      });
      retry();
      onDataChanged?.();
    } catch (saveError) {
      setAddError(saveError.message || "The license could not be created.");
    } finally {
      setAddSaving(false);
    }
  };

  const requestAnalysis = async () => {
    if (!detail || analysisLoading) return;
    setAnalysisLoading(true);
    setAnalysisError("");
    setAnalysis(null);
    try {
      setAnalysis(await analyzeLicense(detail.id));
    } catch (analysisFailure) {
      setAnalysisError(analysisFailure.message || "AI analysis is unavailable.");
    } finally {
      setAnalysisLoading(false);
    }
  };

  const retry = () => setRefreshToken((value) => value + 1);
  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;
  const advisory = analysis?.analysis;

  return (
    <section className="page-section">
      <div className="page-heading">
        <div>
          <p className="eyebrow">INVENTORY</p>
          <h1>License Management</h1>
          <p className="muted">Search, filter, add, inspect, and renew license records.</p>
        </div>
        <div className="pagination-actions">
          <button className="button button--secondary" onClick={retry} disabled={loading}>Refresh</button>
          <button className="button" onClick={() => { setAddError(""); setAddingLicense(true); }}>Add license</button>
        </div>
      </div>

      <div className="toolbar">
        <label className="field">
          Search
          <input
            type="search"
            value={search}
            placeholder="Employee, ID, or license"
            onChange={(event) => {
              setSearch(event.target.value);
              setPage(1);
            }}
          />
        </label>
        <label className="field">
          Status
          <select
            value={status}
            onChange={(event) => {
              setStatus(event.target.value);
              setPage(1);
            }}
          >
            <option value="">All statuses</option>
            <option value="UPCOMING">Upcoming</option>
            <option value="DUE">Due</option>
            <option value="MISSED">Missed</option>
            <option value="EXPIRED">Expired</option>
          </select>
        </label>
        {data && <span className="muted">{data.total} matching records</span>}
      </div>

      {loading && <LoadingState label="Loading licenses..." />}
      {!loading && error && <ErrorState message={error} onRetry={retry} />}
      {!loading && !error && data?.items.length === 0 && (
        <EmptyState
          title="No matching licenses."
          message="Try another search or clear the status filter."
        />
      )}
      {!loading && !error && data?.items.length > 0 && (
        <div className="surface-card">
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Employee / license</th>
                  <th>Start date</th>
                  <th>Expiry</th>
                  <th>Alert date</th>
                  <th>Status</th>
                  <th><span className="sr-only">Actions</span></th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((license) => (
                  <tr key={license.id}>
                    <td>
                      <span className="primary-cell">{license.license_name}</span>
                      <span className="secondary-cell">
                        {license.employee_name} · {license.employee_id}
                      </span>
                    </td>
                    <td>{displayDate(license.start_date)}</td>
                    <td>{displayDate(license.end_date)}</td>
                    <td>{displayDate(license.alert_date)}</td>
                    <td><StatusBadge value={license.status} /></td>
                    <td>
                      <button
                        className="button button--secondary button--small"
                        onClick={() => openDetails(license.id)}
                      >
                        Details
                      </button>
                    </td>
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
              >
                Previous
              </button>
              <button
                className="button button--secondary button--small"
                disabled={page >= totalPages || loading}
                onClick={() => setPage((value) => value + 1)}
              >
                Next
              </button>
            </div>
          </div>
        </div>
      )}

      {addingLicense && (
        <div className="detail-backdrop" onMouseDown={(event) => {
          if (event.target === event.currentTarget && !addSaving) setAddingLicense(false);
        }}>
          <section className="detail-dialog detail-dialog--wide" role="dialog" aria-modal="true" aria-labelledby="new-license-title">
            <div className="detail-dialog__heading">
              <div><p className="eyebrow">NEW RECORD</p><h2 id="new-license-title">Add license</h2></div>
              <button className="button button--secondary button--small" onClick={() => setAddingLicense(false)} disabled={addSaving}>Close</button>
            </div>
            <p className="notice">For an existing employee, use the same employee name already on file. The backend validates duplicates and synchronizes the master workbook.</p>
            <form className="employee-action-form" onSubmit={saveNewLicense}>
              <div className="employee-action-form__fields">
                {[
                  ["employee_id", "Employee ID", "text"],
                  ["employee_name", "Employee Name", "text"],
                  ["department", "Department", "text"],
                  ["license_name", "License Name", "text"],
                  ["license_key", "License Key", "text"],
                  ["start_date", "Start Date", "date"],
                  ["end_date", "End Date", "date"],
                ].map(([name, label, type]) => (
                  <label className="field" key={name}>
                    {label}
                    <input
                      name={name}
                      type={type}
                      value={newLicense[name]}
                      onChange={(event) => setNewLicense((current) => ({ ...current, [name]: event.target.value }))}
                      maxLength={type === "text" ? (name === "employee_id" ? 128 : 255) : undefined}
                      min={name === "end_date" ? newLicense.start_date || undefined : undefined}
                      required={name !== "department"}
                      disabled={addSaving}
                    />
                  </label>
                ))}
              </div>
              {addError && <p className="state-card--error" role="alert">{addError}</p>}
              <div className="employee-action-form__actions">
                <button className="button" type="submit" disabled={addSaving}>
                  {addSaving ? "Saving..." : "Save license"}
                </button>
              </div>
            </form>
          </section>
        </div>
      )}

      {selectedId !== null && (
        <div className="detail-backdrop" onMouseDown={(event) => {
          if (event.target === event.currentTarget) closeDetails();
        }}>
          <section className="detail-dialog" role="dialog" aria-modal="true" aria-labelledby="license-detail-title">
            <div className="detail-dialog__heading">
              <div>
                <p className="eyebrow">LICENSE DETAIL</p>
                <h2 id="license-detail-title">{detail?.license_name || "License"}</h2>
              </div>
              <button className="button button--secondary button--small" onClick={closeDetails}>
                Close
              </button>
            </div>
            {detailLoading && <LoadingState label="Loading license details..." />}
            {detailError && <ErrorState message={detailError} />}
            {detail && (
              <>
                <div className="detail-grid">
                  <div className="detail-field"><span>Employee</span><strong>{detail.employee_name}</strong></div>
                  <div className="detail-field"><span>Employee ID</span><strong>{detail.employee_id}</strong></div>
                  <div className="detail-field"><span>Start date</span><strong>{displayDate(detail.start_date)}</strong></div>
                  <div className="detail-field"><span>Current status</span><strong><StatusBadge value={detail.status} /></strong></div>
                </div>
                <form className="toolbar" onSubmit={saveRenewal}>
                  <label className="field">
                    New expiry date
                    <input
                      type="date"
                      value={renewalDate}
                      min={detail.end_date}
                      onChange={(event) => setRenewalDate(event.target.value)}
                      required
                    />
                  </label>
                  <button className="button" disabled={saving || renewalDate === detail.end_date}>
                    Review renewal
                  </button>
                </form>
                {renewalConfirmation && (
                  <div className="confirmation-panel" role="group" aria-label="Confirm license renewal">
                    <p>Confirm renewal of {detail.license_name} for {detail.employee_id} to {displayDate(renewalDate)}?</p>
                    <div className="pagination-actions">
                      <button className="button button--secondary button--small" onClick={() => setRenewalConfirmation(false)} disabled={saving}>Cancel</button>
                      <button className="button button--small" onClick={confirmRenewal} disabled={saving}>
                        {saving ? "Saving..." : "Confirm and save"}
                      </button>
                    </div>
                  </div>
                )}
                {saveMessage && <p className="notice" role="status">{saveMessage}</p>}
                <h3 className="section-title">Renewal history</h3>
                {renewalHistory.length ? (
                  <div className="table-wrap">
                    <table className="data-table">
                      <thead><tr><th>Previous expiry</th><th>New expiry</th><th>Renewed</th><th>Source</th></tr></thead>
                      <tbody>
                        {renewalHistory.map((entry) => (
                          <tr key={entry.id}>
                            <td>{displayDate(entry.old_end_date)}</td>
                            <td>{displayDate(entry.new_end_date)}</td>
                            <td>{new Date(entry.renewal_date).toLocaleDateString()}</td>
                            <td>{entry.source}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : <p className="muted">No renewal history recorded.</p>}

                <div className="analysis-panel">
                  <div className="detail-dialog__heading">
                    <div>
                      <h3>AI advisory insights</h3>
                      <p className="notice">Advisory only. Python business rules remain authoritative.</p>
                    </div>
                    <button className="button button--secondary button--small" onClick={requestAnalysis} disabled={analysisLoading}>
                      {analysisLoading ? "Analyzing..." : "Request insights"}
                    </button>
                  </div>
                  {analysisError && <p className="state-card--error" role="alert">{analysisError}</p>}
                  {analysisLoading && <LoadingState label="Requesting advisory analysis..." />}
                  {advisory && (
                    <div>
                      <p><strong>Summary:</strong> {advisory.summary}</p>
                      <p><strong>Risk:</strong> {advisory.risk_level}</p>
                      {advisory.recommendations.length > 0 && (
                        <>
                          <strong>Recommendations</strong>
                          <ul>{advisory.recommendations.map((item, index) => <li key={index}>{item}</li>)}</ul>
                        </>
                      )}
                      <p className="notice">{advisory.disclaimer}</p>
                    </div>
                  )}
                </div>
              </>
            )}
          </section>
        </div>
      )}
    </section>
  );
}
