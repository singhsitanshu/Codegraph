import { describeOpenedSource } from "./openedSource.js";

// Lists the definitions and file excerpts the agent read for one answer. `disabled`
// keeps the list readable when there is no repository to load their code from.
export default function OpenedDefinitions({
  source,
  viaClient,
  disabled,
  onOpenDefinition,
}) {
  const { summary, usage, notices } = describeOpenedSource(source, viaClient);

  return (
    <div className="mt-3 border-t border-[#e3e9e4] pt-2.5 text-[11px] leading-4 text-[#5d7069]">
      <div className="flex flex-wrap justify-between gap-x-3">
        <p className="font-bold">{summary}</p>
        {usage && <p>{usage}</p>}
      </div>
      {source.definitions.length > 0 && (
        <ul className="mt-2 max-h-56 space-y-1.5 overflow-y-auto">
          {source.definitions.map((opened) => (
            <li key={opened.key}>
              <button
                type="button"
                disabled={disabled}
                onClick={() => onOpenDefinition(opened)}
                className="relative block w-full rounded-lg border border-[#d8e1da] bg-[#f8f9f5] px-2.5 py-1.5 text-left font-mono [overflow-wrap:anywhere] transition enabled:hover:border-[#92aa9f] enabled:hover:bg-[#edf2ee] focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[#276d54] disabled:cursor-not-allowed"
              >
                <span className="sr-only">View source of </span>
                <span
                  className={`block font-bold ${disabled ? "" : "text-[#245541]"}`}
                >
                  {opened.name}
                </span>{" "}
                <span className="block text-[10px]">
                  {opened.kind !== "function" && `${opened.kind} · `}
                  {opened.location}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {notices.map(({ title, text }) => (
        <p
          key={title}
          role="status"
          className="mt-2 rounded-lg border border-[#e6d3a3] bg-[#fdf8e9] px-2.5 py-1.5 text-[#6f5613]"
        >
          <strong>{title}</strong> {text}
        </p>
      ))}
    </div>
  );
}
