import { useState } from "react";
import { verifyAccessToken } from "../services/api.js";

export default function Login({ onAuthenticated }) {
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const [checking, setChecking] = useState(false);

  async function handleSubmit(event) {
    event.preventDefault();
    if (!token.trim() || checking) return;

    setChecking(true);
    setError("");
    try {
      await verifyAccessToken(token.trim());
      onAuthenticated(token.trim());
    } catch (loginError) {
      setError(loginError.message || "Authentication failed.");
    } finally {
      setChecking(false);
    }
  }

  return (
    <main className="login-shell">
      <section className="login-card">
        <div className="brand login-brand">
          <span className="brand-mark">L</span>
          <span>License<span className="brand-accent">IQ</span></span>
        </div>
        <p className="eyebrow">SECURE WORKSPACE</p>
        <h1>Sign in to LicenseIQ</h1>
        <p className="muted">Enter the API token configured by the administrator.</p>
        <form className="login-form" onSubmit={handleSubmit}>
          <label className="field" htmlFor="access-token">
            API token
            <input
              id="access-token"
              type="password"
              autoComplete="current-password"
              value={token}
              onChange={(event) => setToken(event.target.value)}
              required
              autoFocus
            />
          </label>
          {error && <p className="login-error" role="alert">{error}</p>}
          <button className="button" disabled={!token.trim() || checking}>
            {checking ? "Checking token..." : "Continue"}
          </button>
        </form>
        <p className="notice">
          The token is held in memory only and is cleared when you sign out or reload this page.
        </p>
      </section>
    </main>
  );
}
