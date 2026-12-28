import { useEffect, useRef, useState } from "react";

// A command to paste elsewhere. It stays selectable, because the clipboard is
// unavailable on plain-HTTP origins and can be denied.
export default function CopyableText({ label, text }) {
  const fieldRef = useRef(null);
  const [result, setResult] = useState(null);

  useEffect(() => {
    if (result !== "copied") return undefined;
    const timer = setTimeout(() => setResult(null), 2_000);
    return () => clearTimeout(timer);
  }, [result]);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setResult("copied");
    } catch {
      fieldRef.current?.focus();
      setResult("failed");
    }
  };

  return (
    <div>
      <div className="flex items-center gap-2">
        <input
          ref={fieldRef}
          type="text"
          readOnly
          aria-label={label}
          value={text}
          onFocus={(event) => event.currentTarget.select()}
          className="min-w-0 flex-1 rounded-lg border border-[#d8e1da] bg-[#f1f4f1] px-2.5 py-1.5 font-mono text-[11px] leading-5 text-[#294039] outline-none focus:border-[#92aa9f]"
        />
        <button
          type="button"
          onClick={copy}
          aria-label={`Copy: ${label}`}
          className="shrink-0 rounded-lg border border-[#d7ded8] bg-white px-3 py-2 text-[10px] font-extrabold uppercase tracking-[0.1em] text-[#52645d] transition hover:border-[#bfcac2]"
        >
          {result === "copied" ? "Copied" : "Copy"}
        </button>
      </div>
      <p
        role="status"
        className={result === "failed" ? "mt-1 text-[10px] text-[#b45348]" : "sr-only"}
      >
        {result === "failed"
          ? "Could not copy. The text is selected, so copy it with your keyboard."
          : result === "copied"
            ? "Copied"
            : ""}
      </p>
    </div>
  );
}
