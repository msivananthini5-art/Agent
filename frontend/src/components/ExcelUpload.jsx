import { useState } from "react";
import {
  previewLicenseWorkbook,
  uploadLicenseWorkbook,
} from "../services/api.js";
import "./ExcelUpload.css";

export default function ExcelUpload({ onUploaded }) {
  const [file, setFile] = useState(null);
  const [previewing, setPreviewing] = useState(false);
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState("");
  const [summary, setSummary] = useState(null);
  const [preview, setPreview] = useState(null);
  const [confirmImport, setConfirmImport] = useState(false);

  async function handlePreview() {
    if (!file || previewing || importing) return;
    setPreviewing(true);
    setError("");
    setPreview(null);
    setSummary(null);
    setConfirmImport(false);

    try {
      const result = await previewLicenseWorkbook(file);
      const previewStatus = result.report?.["FINAL VERIFICATION"];
      if (
        result.tool_selected !== "preview_employee_excel_mapping"
        || result.tool_executed !== true
        || !["VERIFIED", "INPUT_INVALID"].includes(previewStatus)
        || typeof result.result?.valid !== "boolean"
      ) {
        throw new Error("A verified, non-importing workbook validation preview was not returned.");
      }
      setPreview(result.result);
    } catch (previewError) {
      setError(previewError.message || "The workbook validation preview could not be completed.");
    } finally {
      setPreviewing(false);
    }
  }

  async function handleSubmit(event) {
    event.preventDefault();
    if (!file || !preview || !confirmImport || importing) return;

    setImporting(true);
    setError("");
    setSummary(null);

    try {
      const result = await uploadLicenseWorkbook(file);
      setSummary(result);
      setConfirmImport(false);
      onUploaded?.(result);
    } catch (uploadError) {
      setError(
        uploadError instanceof Error
          ? uploadError.message
          : "The workbook could not be uploaded.",
      );
    } finally {
      setImporting(false);
    }
  }

  return (
    <section className="excel-upload" aria-labelledby="excel-upload-title">
      <h2 id="excel-upload-title">Upload license workbook</h2>
      <p>Choose an .xlsx file with the required employee and license columns.</p>
      <p className="excel-upload__hint">
        Preview uses the existing AI-assisted column mapping and deterministic row
        validation. It does not import rows. Importing is a separate, confirmed action.
      </p>

      <div className="excel-upload__controls">
        <label htmlFor="license-workbook">Excel workbook (.xlsx)</label>
        <input
          id="license-workbook"
          type="file"
          accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          onChange={(event) => {
            setFile(event.target.files?.[0] ?? null);
            setError("");
            setSummary(null);
            setPreview(null);
            setConfirmImport(false);
          }}
          disabled={previewing || importing}
        />
        <button className="button button--secondary" type="button" onClick={handlePreview} disabled={!file || previewing || importing}>
          {previewing ? "Validating..." : "Preview validation"}
        </button>
      </div>

      {(previewing || importing) && (
        <div className="excel-upload__progress" role="status" aria-live="polite">
          <progress aria-label="Uploading workbook" />
          <span>{previewing ? "Inspecting headers and validating rows without importing..." : "Importing validated workbook rows..."}</span>
        </div>
      )}

      {error && (
        <p className="excel-upload__error" role="alert">
          {error}
        </p>
      )}

      {preview && (
        <div className="excel-upload__result" aria-live="polite">
          <h3>Validation preview · {preview.valid ? "Ready to import" : "Review required"}</h3>
          <dl className="excel-upload__counts">
            <div><dt>Worksheet</dt><dd>{preview.worksheet}</dd></div>
            <div><dt>Total rows</dt><dd>{preview.total_rows}</dd></div>
            <div><dt>Valid rows</dt><dd>{preview.valid_rows}</dd></div>
            <div><dt>Duplicate rows</dt><dd>{preview.duplicate_rows}</dd></div>
            <div><dt>Invalid rows</dt><dd>{preview.invalid_rows}</dd></div>
          </dl>
          {preview.mapping_errors?.length > 0 && (
            <div>
              <h4>Column mapping issues</h4>
              <ul className="excel-upload__errors">
                {preview.mapping_errors.map((message) => <li key={message}>{message}</li>)}
              </ul>
            </div>
          )}
          {preview.mapping?.length > 0 && (
            <div>
              <h4>Verified column mapping</h4>
              <ul className="excel-upload__errors">
                {preview.mapping.map((item) => (
                  <li key={`${item.source}-${item.target}`}>{item.source} → {item.target}</li>
                ))}
              </ul>
            </div>
          )}
          {preview.row_errors?.length > 0 && (
            <div>
              <h4>Rows needing attention</h4>
              <ul className="excel-upload__errors">
                {preview.row_errors.map((issue) => (
                  <li key={`${issue.sheet}-${issue.row}-${issue.category}`}>
                    <strong>{issue.sheet}, row {issue.row} ({issue.category}):</strong>{" "}
                    {issue.messages.join(" ")}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {preview.valid_rows > 0 && (
            <form className="excel-upload__import" onSubmit={handleSubmit}>
              <label>
                <input
                  type="checkbox"
                  checked={confirmImport}
                  onChange={(event) => setConfirmImport(event.target.checked)}
                  disabled={importing}
                />
                I reviewed the preview and authorize importing this workbook.
              </label>
              <button className="button" type="submit" disabled={!confirmImport || importing}>
                {importing ? "Importing..." : "Import validated rows"}
              </button>
            </form>
          )}
        </div>
      )}

      {summary && (
        <div className="excel-upload__result" aria-live="polite">
          <h3>Import summary</h3>
          <dl className="excel-upload__counts">
            <div><dt>Total rows</dt><dd>{summary.total_rows}</dd></div>
            <div><dt>Valid rows</dt><dd>{summary.valid_rows}</dd></div>
            <div><dt>Inserted rows</dt><dd>{summary.inserted_rows}</dd></div>
            <div><dt>Duplicate rows</dt><dd>{summary.duplicate_rows}</dd></div>
            <div><dt>Invalid rows</dt><dd>{summary.invalid_rows}</dd></div>
            <div><dt>Skipped blank rows</dt><dd>{summary.skipped_rows}</dd></div>
          </dl>

          {summary.row_errors.length > 0 && (
            <div>
              <h4>Rows needing attention</h4>
              <ul className="excel-upload__errors">
                {summary.row_errors.map((issue) => (
                  <li key={`${issue.row}-${issue.category}`}>
                    <strong>Row {issue.row} ({issue.category}):</strong>{" "}
                    {issue.messages.join(" ")}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
