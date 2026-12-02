const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";
let accessToken = "";

export function setAccessToken(token) {
  accessToken = token;
}

async function request(path, options = {}) {
  let response;
  const headers = new Headers(options.headers || {});
  if (accessToken && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${accessToken}`);
  }
  try {
    response = await fetch(`${API_BASE_URL}${path}`, { ...options, headers });
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new Error("Could not reach the LicenseIQ API. Check that the backend is running.");
  }

  let payload = null;
  try {
    const text = await response.text();
    payload = text ? JSON.parse(text) : null;
  } catch {
    if (response.ok) {
      throw new Error("The server returned an unreadable response.");
    }
  }

  if (!response.ok) {
    if (response.status >= 500) {
      throw new Error("The server could not complete the request.");
    }
    const detail = payload?.detail;
    const message = typeof detail === "string"
      ? detail
      : `Request failed (${response.status}).`;
    throw new Error(message);
  }

  return payload;
}

function queryString(values) {
  const params = new URLSearchParams();
  Object.entries(values).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== "") {
      params.set(key, String(value));
    }
  });
  const query = params.toString();
  return query ? `?${query}` : "";
}

export function getDashboardSummary({ signal } = {}) {
  return request("/api/dashboard/summary", { signal });
}

export function verifyAccessToken(token) {
  return request("/api/auth/me", {
    headers: { Authorization: `Bearer ${token}` },
  });
}

export function getLicenses({ page = 1, pageSize = 10, search, status, signal } = {}) {
  return request(`/api/licenses${queryString({
    page,
    page_size: pageSize,
    search,
    status,
  })}`, { signal });
}

export function getEmployees({ signal } = {}) {
  return request("/api/employees", { signal });
}

export function getEmployee(employeeId, { signal } = {}) {
  return request(`/api/employees/${encodeURIComponent(employeeId)}`, { signal });
}

export function getEmployeeChangeHistory(employeeId, { signal } = {}) {
  return request(
    `/api/employees/${encodeURIComponent(employeeId)}/change-history`,
    { signal },
  );
}

export function createEmployee(values) {
  return request("/api/employees", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(values),
  });
}

export function updateEmployee(employeeId, values) {
  return request(`/api/employees/${encodeURIComponent(employeeId)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(values),
  });
}

export function getLicense(licenseId, { signal } = {}) {
  return request(`/api/licenses/${licenseId}`, { signal });
}

export function getLicenseRenewalHistory(licenseId, { signal } = {}) {
  return request(`/api/licenses/${licenseId}/renewal-history`, { signal });
}

export function updateLicense(licenseId, values) {
  return request(`/api/licenses/${licenseId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(values),
  });
}

export function createLicense(values) {
  return request("/api/licenses", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(values),
  });
}

export function uploadLicenseWorkbook(file) {
  const formData = new FormData();
  formData.append("file", file);
  return request("/api/licenses/upload", {
    method: "POST",
    body: formData,
  });
}

export function previewLicenseWorkbook(file) {
  const formData = new FormData();
  formData.append(
    "user_input",
    "Preview the attached Excel workbook column mapping and validate every row without importing or changing any records.",
  );
  formData.append("confirmed", "false");
  formData.append("allow_email_send", "false");
  formData.append("preview_only", "true");
  formData.append("file", file);
  return request("/api/agent/execute-with-excel", {
    method: "POST",
    body: formData,
  });
}

export function getAgentStatus({ signal } = {}) {
  return request("/api/agents/status", { signal });
}

export function getAgentEmailStatus({ signal } = {}) {
  return request("/api/agent/email-status", { signal });
}

export function getSchedulerStatus({ signal } = {}) {
  return request("/api/agents/scheduler-status", { signal });
}

export function previewAgents() {
  return request("/api/agents/preview", { method: "POST" });
}

export function runAgentDiagnostic() {
  return request("/api/agent/diagnostics/run", { method: "POST" });
}

export function getAgentEvents({ page = 1, pageSize = 20, signal } = {}) {
  return request(`/api/agents/events${queryString({
    page,
    page_size: pageSize,
  })}`, { signal });
}

export function runAgents() {
  return request("/api/agents/run", { method: "POST" });
}

export function executeReadOnlyAgent(userInput, toolFamily) {
  return request("/api/agent/execute", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      user_input: userInput,
      mode: "read_only",
      read_only_tool: toolFamily,
      confirmed: false,
      allow_email_send: false,
    }),
  });
}

export function getAlertHistory({ page = 1, pageSize = 10, signal } = {}) {
  return request(`/api/alerts/history${queryString({
    page,
    page_size: pageSize,
  })}`, { signal });
}

export function analyzeLicense(licenseId) {
  return request(`/api/ai/analyze/${licenseId}`, { method: "POST" });
}

export { API_BASE_URL };
