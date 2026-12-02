import { useEffect, useState } from "react";
import ExcelUpload from "./ExcelUpload.jsx";
import { createEmployee } from "../services/api.js";
import "./EmployeeActions.css";

const EMPTY_FORM = {
  employee_id: "",
  employee_name: "",
  department: "",
  license_name: "",
  license_key: "",
  start_date: "",
  end_date: "",
};

const FIELDS = [
  ["employee_id", "Employee ID", "text"],
  ["employee_name", "Employee Name", "text"],
  ["department", "Department", "text"],
  ["license_name", "License Name", "text"],
  ["license_key", "License Key", "text"],
  ["start_date", "Start Date", "date"],
  ["end_date", "End Date", "date"],
];

export default function EmployeeActions({ onDataChanged }) {
  const [modal, setModal] = useState(null);
  const [form, setForm] = useState(EMPTY_FORM);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");

  useEffect(() => {
    if (!modal) return undefined;
    const handleKeyDown = (event) => {
      if (event.key === "Escape" && !saving) setModal(null);
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [modal, saving]);

  const openModal = (nextModal) => {
    setError("");
    setSuccess("");
    setModal(nextModal);
  };

  const closeModal = () => {
    if (saving) return;
    setModal(null);
    setError("");
    setSuccess("");
  };

  const updateField = (event) => {
    const { name, value } = event.target;
    setForm((current) => ({ ...current, [name]: value }));
    setError("");
    setSuccess("");
  };

  const saveEmployee = async (event) => {
    event.preventDefault();
    if (saving) return;

    if (form.start_date > form.end_date) {
      setError("Start Date must be on or before End Date.");
      return;
    }

    setSaving(true);
    setError("");
    setSuccess("");
    try {
      await createEmployee({
        employee_id: form.employee_id,
        employee_name: form.employee_name,
        department: form.department || null,
        licenses: [{
          license_name: form.license_name,
          license_key: form.license_key || null,
          start_date: form.start_date,
          end_date: form.end_date,
        }],
      });
      setForm(EMPTY_FORM);
      setSuccess("Employee and initial license saved successfully.");
      onDataChanged?.();
    } catch (saveError) {
      setError(saveError.message || "The employee and license could not be saved.");
    } finally {
      setSaving(false);
    }
  };

  const refreshAfterUpload = (summary) => {
    if (summary.inserted_rows > 0 || summary.updated_rows > 0) onDataChanged?.();
  };

  return (
    <>
      <div className="dashboard-actions" aria-label="Employee actions">
        <button className="dashboard-action" type="button" onClick={() => openModal("add")}>
          <span className="dashboard-action__icon" aria-hidden="true">+</span>
          <span>
            <strong>Add Employee</strong>
            <span>Add a new employee and license record</span>
          </span>
        </button>
        <button className="dashboard-action" type="button" onClick={() => openModal("upload")}>
          <span className="dashboard-action__icon dashboard-action__icon--upload" aria-hidden="true">↑</span>
          <span>
            <strong>Upload Excel</strong>
            <span>Import records from an .xlsx workbook</span>
          </span>
        </button>
      </div>

      {modal && (
        <div
          className="detail-backdrop"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) closeModal();
          }}
        >
          <section
            className="detail-dialog employee-action-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="employee-action-title"
          >
            <div className="detail-dialog__heading">
              <div>
                <p className="eyebrow">{modal === "add" ? "NEW RECORD" : "IMPORT RECORDS"}</p>
                <h2 id="employee-action-title">{modal === "add" ? "Add Employee" : "Upload Excel"}</h2>
              </div>
              <button
                className="button button--secondary button--small"
                type="button"
                onClick={closeModal}
                disabled={saving}
              >
                Close
              </button>
            </div>

            {modal === "add" ? (
              <form className="employee-action-form" onSubmit={saveEmployee}>
                <div className="employee-action-form__fields">
                  {FIELDS.map(([name, label, type]) => (
                    <label className="field" key={name}>
                      {label}
                      <input
                        name={name}
                        type={type}
                        value={form[name]}
                        onChange={updateField}
                        maxLength={type === "text" ? (name === "employee_id" ? 128 : 255) : undefined}
                        min={name === "end_date" ? form.start_date || undefined : undefined}
                        required
                        disabled={saving}
                      />
                    </label>
                  ))}
                </div>
                {error && <p className="employee-action-message employee-action-message--error" role="alert">{error}</p>}
                {success && <p className="employee-action-message employee-action-message--success" role="status">{success}</p>}
                <div className="employee-action-form__actions">
                  <button className="button" type="submit" disabled={saving}>
                    {saving ? "Saving..." : "Save Employee"}
                  </button>
                </div>
              </form>
            ) : (
              <>
                <p className="notice">
                  Preview first to review the verified column mapping and row errors.
                  Importing is a separate action and requires your confirmation.
                </p>
                <ExcelUpload onUploaded={refreshAfterUpload} />
              </>
            )}
          </section>
        </div>
      )}
    </>
  );
}
