import { useCallback, useEffect, useState } from "react";
import { EmptyState, ErrorState, LoadingState } from "../components/AsyncStates.jsx";
import StatusBadge from "../components/StatusBadge.jsx";
import {
  getAgentEmailStatus,
  getAgentEvents,
  getAgentStatus,
  getSchedulerStatus,
  runAgentDiagnostic,
} from "../services/api.js";

function formatTimestamp(value) {
  return value ? new Date(value).toLocaleString() : "No runs recorded";
}

function formatIST(value) {
  return value
    ? `${new Date(value).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" })} IST`
    : "Not scheduled";
}

export default function AgentMonitor() {
  const [status, setStatus] = useState([]);
  const [schedulerStatus, setSchedulerStatus] = useState(null);
  const [emailStatus, setEmailStatus] = useState(null);
  const [events, setEvents] = useState(null);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [refreshToken, setRefreshToken] = useState(0);
  const [diagnosing, setDiagnosing] = useState(false);
  const [diagnosticError, setDiagnosticError] = useState("");
  const [diagnostic, setDiagnostic] = useState(null);

  const loadMonitor = useCallback(async (signal) => {
    setLoading(true);
    setError("");
    try {
      const [agentStatus, email, scheduler, eventPage] = await Promise.all([
        getAgentStatus({ signal }),
        getAgentEmailStatus({ signal }),
        getSchedulerStatus({ signal }),
        getAgentEvents({ page, pageSize: 10, signal }),
      ]);
      setStatus(agentStatus.agents);
      setEmailStatus(email);
      setSchedulerStatus(scheduler);
      setEvents(eventPage);
    } catch (loadError) {
      if (loadError.name !== "AbortError") {
        setError(loadError.message || "Agent monitor data could not be loaded.");
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [page]);

  useEffect(() => {
    const controller = new AbortController();
    loadMonitor(controller.signal);
    return () => controller.abort();
  }, [loadMonitor, refreshToken]);

  const refresh = () => setRefreshToken((value) => value + 1);
  const runDiagnostic = async () => {
    if (diagnosing) return;
    setDiagnosing(true);
    setDiagnosticError("");
    setDiagnostic(null);
    try {
      setDiagnostic(await runAgentDiagnostic());
    } catch (diagnosticFailure) {
      setDiagnosticError(diagnosticFailure.message || "The diagnostic could not be completed.");
    } finally {
      setDiagnosing(false);
    }
  };
  const totalPages = events ? Math.max(1, Math.ceil(events.total / events.page_size)) : 1;

  return (
    <section className="page-section">
      <div className="page-heading">
        <div>
          <p className="eyebrow">OPERATIONAL STATUS</p>
          <h1>Scheduler and delivery monitoring</h1>
          <p className="muted">Current automation availability and recent execution events.</p>
        </div>
        <div className="pagination-actions">
          <button className="button button--secondary" onClick={refresh} disabled={loading}>
            Refresh
          </button>
          <button className="button" onClick={runDiagnostic} disabled={diagnosing}>
            {diagnosing ? "Checking..." : "Run Diagnostic Now"}
          </button>
        </div>
      </div>

      <p className="notice">
        Run Diagnostic Now reads SQLite and calculates expiry status without sending email
        or changing alert history.
      </p>
      {diagnosticError && <ErrorState message={diagnosticError} />}
      {diagnostic && (
        <section className="surface-card diagnostic-results" aria-label="Diagnostic result">
          <p role="status">
            Read {diagnostic.active_license_records} active of {diagnostic.total_license_records}
            {" "}SQLite records for {diagnostic.today}. Database: {diagnostic.database_file_path}
          </p>
          <p>
            Due today: {diagnostic.due_today_licenses}. Automated email:{" "}
            {diagnostic.email_enabled ? "enabled" : "disabled"}.
            {" "}No email was sent by this diagnostic.
          </p>
          {diagnostic.records.some((record) => record.email_candidate) ? (
            <div className="diagnostic-results__table-wrap">
              <table className="diagnostic-results__table">
                <thead>
                  <tr><th>Employee ID</th><th>Employee</th><th>License</th><th>End date</th><th>Alert date</th><th>Status</th></tr>
                </thead>
                <tbody>
                  {diagnostic.records.filter((record) => record.email_candidate).map((record) => (
                    <tr key={`${record.employee_id}-${record.license_name}-${record.end_date}`}>
                      <td>{record.employee_id}</td>
                      <td>{record.employee_name}</td>
                      <td>{record.license_name}</td>
                      <td>{record.end_date}</td>
                      <td>{record.alert_date}</td>
                      <td>{record.status}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p>No active license is due today.</p>}
          <details>
            <summary>Show all checked licenses</summary>
            <ul>
              {diagnostic.records.map((record) => (
                <li key={`${record.employee_id}-${record.license_name}-${record.end_date}`}>
                  {record.employee_id} · {record.license_name} · end {record.end_date} ·
                  {" "}alert {record.alert_date} · {record.status}
                </li>
              ))}
            </ul>
          </details>
        </section>
      )}

      {schedulerStatus && (
        <section className="surface-card scheduler-status" aria-labelledby="scheduler-status-title">
          <div className="scheduler-status__heading">
            <h2 id="scheduler-status-title" className="section-title">Daily scheduler</h2>
            <StatusBadge value={schedulerStatus.scheduler_status} />
          </div>
          <dl className="scheduler-status__grid">
            <div><dt>Next execution</dt><dd>{formatIST(schedulerStatus.next_execution_at)}</dd></div>
            <div><dt>Configured schedule</dt><dd>{schedulerStatus.schedule_time} · {schedulerStatus.timezone}</dd></div>
            <div><dt>Alert lead time</dt><dd>{schedulerStatus.alert_days} days</dd></div>
            <div><dt>Automated email</dt><dd>{schedulerStatus.email_enabled ? "Enabled" : "Disabled"}</dd></div>
            <div><dt>Last execution</dt><dd>{schedulerStatus.last_execution_at ? formatIST(schedulerStatus.last_execution_at) : "No runs recorded"}</dd></div>
            <div>
              <dt>Last result</dt>
              <dd>{schedulerStatus.last_execution_result || "No runs recorded"}</dd>
              {schedulerStatus.last_skipped_reason && (
                <p className="scheduler-status__reason">
                  Skip reason: {schedulerStatus.last_skipped_reason}
                </p>
              )}
            </div>
            <div><dt>Licenses checked</dt><dd>{schedulerStatus.licenses_checked}</dd></div>
            <div><dt>Due today</dt><dd>{schedulerStatus.licenses_due_today}</dd></div>
            <div><dt>Emails sent</dt><dd>{schedulerStatus.emails_sent}</dd></div>
            <div><dt>Failed emails</dt><dd>{schedulerStatus.failed_emails}</dd></div>
            <div><dt>Upcoming licenses</dt><dd>{schedulerStatus.upcoming_licenses}</dd></div>
            <div><dt>Expired licenses</dt><dd>{schedulerStatus.expired_licenses}</dd></div>
          </dl>
        </section>
      )}

      {emailStatus && (
        <section className="surface-card email-status" aria-labelledby="email-status-title">
          <div className="email-status__heading">
            <h2 id="email-status-title" className="section-title">Email delivery</h2>
          </div>
          <dl className="email-status__grid">
            <div><dt>SMTP configuration</dt><dd>{emailStatus.smtp_configured ? "Configured" : "Not configured"}</dd></div>
            <div><dt>Automated email</dt><dd>{emailStatus.email_enabled ? "Enabled" : "Disabled"}</dd></div>
            <div><dt>Project Manager</dt><dd>{emailStatus.project_manager_recipient || "Not configured"}</dd></div>
            <div><dt>Last email attempt</dt><dd>{emailStatus.last_email_attempt_at ? formatTimestamp(emailStatus.last_email_attempt_at) : "No emails attempted"}</dd></div>
            <div><dt>Last email status</dt><dd>{emailStatus.last_email_status || "No attempts recorded"}</dd></div>
          </dl>
          {emailStatus.smtp_error && (
            <p className="email-status__error" role="status">
              Latest SMTP error: {emailStatus.smtp_error}
            </p>
          )}
        </section>
      )}

      {loading && <LoadingState label="Loading agent status and event history..." />}
      {!loading && error && <ErrorState message={error} onRetry={refresh} />}
      {!loading && !error && (
        <>
          <h2 className="section-title">Agent availability</h2>
          <div className="agent-grid">
            {status.map((agent) => (
              <article className="agent-card" key={agent.agent_name}>
                <div className="agent-card__heading">
                  <h3>{agent.agent_name.replaceAll("_", " ")}</h3>
                  <StatusBadge value={agent.last_status} />
                </div>
                <p>{agent.enabled ? "Enabled" : "Disabled"}</p>
                <span>Last event: {formatTimestamp(agent.last_event_at)}</span>
              </article>
            ))}
          </div>

          <div className="section-heading">
            <div>
              <h2 className="section-title">Recent events</h2>
              <p className="muted">{events?.total ?? 0} recorded events</p>
            </div>
          </div>
          {!events?.items.length ? (
            <EmptyState title="No agent events yet." message="Run the agents to create the first execution record." />
          ) : (
            <>
              <div className="event-list">
                {events.items.map((event) => (
                  <article className="event-card" key={event.id}>
                    <div>
                      <h3>{event.agent_name.replaceAll("_", " ")} · {event.event_type.replaceAll("_", " ")}</h3>
                      <p>{event.message}</p>
                    </div>
                    <div className="event-card__meta">
                      <StatusBadge value={event.status} />
                      <time dateTime={event.created_at}>{formatTimestamp(event.created_at)}</time>
                    </div>
                  </article>
                ))}
              </div>
              <div className="pagination">
                <span>Page {events.page} of {totalPages}</span>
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
            </>
          )}
        </>
      )}
    </section>
  );
}
