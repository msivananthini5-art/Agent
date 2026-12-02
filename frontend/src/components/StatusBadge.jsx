export default function StatusBadge({ value }) {
  const label = value ? value.replaceAll("_", " ") : "INACTIVE";
  const tone = value ? value.toLowerCase().replaceAll("_", "-") : "inactive";
  return <span className={`status-badge status-badge--${tone}`}>{label}</span>;
}
