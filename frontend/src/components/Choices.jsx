export default function Choices({ label, value, options, onChange }) {
  return (
    <div className="choice-row" role="group" aria-label={label}>
      <span className="choice-label">{label}</span>
      <div className="choice-options">
        {options.map(option => (
          <button key={option.value} type="button" aria-pressed={value === option.value}
            onClick={() => onChange(option.value)}>{option.label}</button>
        ))}
      </div>
    </div>
  );
}
