import { useCallback, useEffect, useMemo, useState } from "react";
import { EmptyState, ErrorState, LoadingState } from "../components/AsyncStates.jsx";
import EmployeeActions from "../components/EmployeeActions.jsx";
import StatusBadge from "../components/StatusBadge.jsx";
import {
  getEmployee,
  getEmployeeChangeHistory,
  getEmployees,
  updateEmployee,
} from "../services/api.js";

function displayDate(value) {
  return value ? new Date(`${value}T00:00:00`).toLocaleDateString() : "—";
}

function formatChanges(changes) {
  return Object.entries(changes || {})
    .map(([field, values]) => `${field}: ${values.old ?? "—"} → ${values.new ?? "—"}`)
    .join("; ");
}

export default function EmployeeManagement({ refreshToken = 0, onDataChanged }) {
  const [employees, setEmployees] = useState([]);
  const [search, setSearch] = useState("");
  const [department, setDepartment] = useState("");
  const [licenseFilter, setLicenseFilter] = useState("all");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retryToken, setRetryToken] = useState(0);
  const [selectedEmployee, setSelectedEmployee] = useState(null);
  const [employeeHistory, setEmployeeHistory] = useState([]);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [editValues, setEditValues] = useState(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");

  const loadEmployees = useCallback(async (signal) => {
    setLoading(true);
    setError("");
    try {
      setEmployees(await getEmployees({ signal }));
    } catch (loadError) {
      if (loadError.name !== "AbortError") {
        setError(loadError.message || "Employees could not be loaded.");
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    loadEmployees(controller.signal);
    return () => controller.abort();
  }, [loadEmployees, refreshToken, retryToken]);

  const departments = useMemo(
    () => [...new Set(employees.map((employee) => employee.department).filter(Boolean))].sort(),
    [employees],
  );
  const filteredEmployees = useMemo(() => {
    const query = search.trim().toLocaleLowerCase();
    return employees.filter((employee) => {
      const matchesSearch = !query || [
        employee.employee_id,
        employee.employee_name,
        employee.department,
        ...(employee.licenses || []).map((license) => license.license_name),
      ].some((value) => value?.toLocaleLowerCase().includes(query));
      const matchesDepartment = !department || employee.department === department;
      const licenseCount = employee.licenses?.length || 0;
      const matchesLicense = licenseFilter === "all"
        || (licenseFilter === "with-licenses" && licenseCount > 0)
        || (licenseFilter === "without-licenses" && licenseCount === 0);
      return matchesSearch && matchesDepartment && matchesLicense;
    });
  }, [employees, search, department, licenseFilter]);

  const refresh = () => setRetryToken((value) => value + 1);
  const closeDetails = () => {
    setSelectedEmployee(null);
    setEmployeeHistory([]);
    setEditValues(null);
    setDetailError("");
    setSaveError("");
  };

  const openDetails = async (employeeId) => {
    setSelectedEmployee(null);
    setEmployeeHistory([]);
    setEditValues(null);
    setDetailError("");
    setDetailLoading(true);
    try {
      const [employee, history] = await Promise.all([
        getEmployee(employeeId),
        getEmployeeChangeHistory(employeeId),
      ]);
      setSelectedEmployee(employee);
      setEmployeeHistory(history);
    } catch (loadError) {
      setDetailError(loadError.message || "Employee details could not be loaded.");
    } finally {
      setDetailLoading(false);
    }
  };

  const beginEdit = () => {
    if (!selectedEmployee) return;
    setSaveError("");
    setEditValues({
      employee_name: selectedEmployee.employee_name,
      department: selectedEmployee.department || "",
    });
  };

  const saveEmployee = async (event) => {
    event.preventDefault();
    if (!selectedEmployee || !editValues || saving) return;
    setSaving(true);
    setSaveError("");
    try {
      const updated = await updateEmployee(selectedEmployee.employee_id, {
        employee_name: editValues.employee_name,
        department: editValues.department || null,
      });
      setSelectedEmployee(updated);
      setEditValues(null);
      refresh();
      onDataChanged?.();
      try {
        setEmployeeHistory(await getEmployeeChangeHistory(updated.employee_id));
      } catch (historyFailure) {
        setDetailError(`Employee saved, but change history could not be refreshed: ${historyFailure.message}`);
      }
    } catch (saveFailure) {
      setSaveError(saveFailure.message || "The employee could not be updated.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="page-section">
      <div className="page-heading">
        <div>
          <p className="eyebrow">PEOPLE</p>
          <h1>Employee Management</h1>
          <p className="muted">Search employees, review assigned licenses, and maintain employee details.</p>
        </div>
        <button className="button button--secondary" onClick={refresh} disabled={loading}>
          Refresh
        </button>
      </div>

      <EmployeeActions
        onDataChanged={() => {
          refresh();
          onDataChanged?.();
        }}
      />

      <div className="toolbar">
        <label className="field">
          Search
          <input
            type="search"
            value={search}
            placeholder="Name, employee ID, department, or license"
            onChange={(event) => setSearch(event.target.value)}
          />
        </label>
        <label className="field">
          Department
          <select value={department} onChange={(event) => setDepartment(event.target.value)}>
            <option value="">All departments</option>
            {departments.map((item) => <option key={item} value={item}>{item}</option>)}
          </select>
        </label>
        <label className="field">
          License records
          <select value={licenseFilter} onChange={(event) => setLicenseFilter(event.target.value)}>
            <option value="all">All employees</option>
            <option value="with-licenses">With licenses</option>
            <option value="without-licenses">Without licenses</option>
          </select>
        </label>
        <span className="muted">{filteredEmployees.length} of {employees.length} employees</span>
      </div>

      {loading && <LoadingState label="Loading employees..." />}
      {!loading && error && <ErrorState message={error} onRetry={refresh} />}
      {!loading && !error && filteredEmployees.length === 0 && (
        <EmptyState
          title={employees.length ? "No matching employees." : "No employees found."}
          message="Adjust the search or filters, or add an employee with an initial license."
        />
      )}
      {!loading && !error && filteredEmployees.length > 0 && (
        <div className="surface-card">
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Employee</th>
                  <th>Department</th>
                  <th>Licenses</th>
                  <th>Active licenses</th>
                  <th><span className="sr-only">Actions</span></th>
                </tr>
              </thead>
              <tbody>
                {filteredEmployees.map((employee) => (
                  <tr key={employee.employee_id}>
                    <td>
                      <span className="primary-cell">{employee.employee_name}</span>
                      <span className="secondary-cell">{employee.employee_id}</span>
                    </td>
                    <td>{employee.department || "—"}</td>
                    <td>{employee.licenses?.length || 0}</td>
                    <td>{employee.licenses?.filter((license) => license.active).length || 0}</td>
                    <td>
                      <button
                        className="button button--secondary button--small"
                        onClick={() => openDetails(employee.employee_id)}
                      >
                        View details
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {(detailLoading || detailError || selectedEmployee) && (
        <div className="detail-backdrop" onMouseDown={(event) => {
          if (event.target === event.currentTarget) closeDetails();
        }}>
          <section className="detail-dialog detail-dialog--wide" role="dialog" aria-modal="true" aria-labelledby="employee-detail-title">
            <div className="detail-dialog__heading">
              <div>
                <p className="eyebrow">EMPLOYEE RECORD</p>
                <h2 id="employee-detail-title">{selectedEmployee?.employee_name || "Employee details"}</h2>
                {selectedEmployee && <p className="muted">{selectedEmployee.employee_id}</p>}
              </div>
              <div className="pagination-actions">
                {selectedEmployee && !editValues && (
                  <button className="button button--secondary button--small" onClick={beginEdit}>Edit details</button>
                )}
                <button className="button button--secondary button--small" onClick={closeDetails}>Close</button>
              </div>
            </div>
            {detailLoading && <LoadingState label="Loading employee details and history..." />}
            {detailError && <ErrorState message={detailError} />}
            {selectedEmployee && (
              <>
                {editValues ? (
                  <form className="employee-action-form" onSubmit={saveEmployee}>
                    <div className="employee-action-form__fields">
                      <label className="field">
                        Employee name
                        <input
                          required
                          maxLength={255}
                          value={editValues.employee_name}
                          onChange={(event) => setEditValues((current) => ({ ...current, employee_name: event.target.value }))}
                        />
                      </label>
                      <label className="field">
                        Department
                        <input
                          maxLength={255}
                          value={editValues.department}
                          onChange={(event) => setEditValues((current) => ({ ...current, department: event.target.value }))}
                        />
                      </label>
                    </div>
                    {saveError && <p className="state-card--error" role="alert">{saveError}</p>}
                    <div className="employee-action-form__actions">
                      <button className="button button--secondary" type="button" onClick={() => setEditValues(null)} disabled={saving}>Cancel</button>
                      <button className="button" type="submit" disabled={saving}>{saving ? "Saving..." : "Save employee"}</button>
                    </div>
                  </form>
                ) : (
                  <div className="detail-grid">
                    <div className="detail-field"><span>Employee ID</span><strong>{selectedEmployee.employee_id}</strong></div>
                    <div className="detail-field"><span>Department</span><strong>{selectedEmployee.department || "—"}</strong></div>
                  </div>
                )}

                <h3 className="section-title">Associated licenses</h3>
                {selectedEmployee.licenses?.length ? (
                  <div className="table-wrap">
                    <table className="data-table">
                      <thead><tr><th>License</th><th>Start date</th><th>End date</th><th>State</th></tr></thead>
                      <tbody>
                        {selectedEmployee.licenses.map((license) => (
                          <tr key={license.license_id}>
                            <td>{license.license_name}</td>
                            <td>{displayDate(license.start_date)}</td>
                            <td>{displayDate(license.end_date)}</td>
                            <td><StatusBadge value={license.active ? "ACTIVE" : "INACTIVE"} /></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : <p className="muted">No associated licenses.</p>}

                <h3 className="section-title">Employee and license history</h3>
                {employeeHistory.length ? (
                  <div className="event-list">
                    {employeeHistory.map((entry) => (
                      <article className="event-card" key={entry.id}>
                        <div>
                          <h3>{entry.entity_type} · {entry.source}</h3>
                          <p>{formatChanges(entry.changes)}</p>
                        </div>
                        <time dateTime={entry.changed_at}>{new Date(entry.changed_at).toLocaleString()}</time>
                      </article>
                    ))}
                  </div>
                ) : <p className="muted">No change history recorded.</p>}
              </>
            )}
          </section>
        </div>
      )}
    </section>
  );
}
