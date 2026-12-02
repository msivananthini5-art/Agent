export function LoadingState({ label = "Loading..." }) {
  return (
    <div className="async-state" role="status" aria-live="polite">
      <span className="loading-spinner" aria-hidden="true" />
      <span>{label}</span>
    </div>
  );
}

export function ErrorState({ message, onRetry }) {
  return (
    <div className="state-card state-card--error" role="alert">
      <p>{message}</p>
      {onRetry && <button className="button button--secondary" onClick={onRetry}>Try again</button>}
    </div>
  );
}

export function EmptyState({ title = "Nothing to show yet.", message }) {
  return (
    <div className="state-card">
      <h3>{title}</h3>
      {message && <p>{message}</p>}
    </div>
  );
}
