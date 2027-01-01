import { useEffect, useRef, useState } from "react";

import { clientLabel } from "./handoff.js";

const MIN_HEIGHT = 240;
const MAX_HEIGHT = 720;
const HEIGHT_STEP = 120;

const SIZE_BUTTON =
  "rounded-lg border border-[#d7ded8] bg-white px-2 py-1 text-[10px] font-bold text-[#52645d] transition hover:border-[#bfcac2] disabled:cursor-not-allowed disabled:opacity-50";

// The client's own terminal. CodeGraph's tools need no approval there, but the
// client may still ask about other things, such as trusting its folder. It never
// takes the focus by itself, so a stray key cannot approve anything.
export default function ClientTerminal({ client, terminal }) {
  const label = clientLabel(client);
  const [height, setHeight] = useState(360);
  const [notice, setNotice] = useState("");
  const containerRef = useRef(null);
  const noticeRef = useRef(null);

  useEffect(() => {
    const controller = new AbortController();
    const end = () => controller.abort();
    if (terminal.signal.aborted) end();
    terminal.signal.addEventListener("abort", end);
    let close = null;
    import("./terminalScreen.js")
      .then(({ openTerminal }) => {
        if (controller.signal.aborted) return;
        close = openTerminal(containerRef.current, {
          terminal,
          label: `${label} terminal. Press Shift and Escape to leave it.`,
          onLeave: () => noticeRef.current?.focus(),
          onNotice: setNotice,
          signal: controller.signal,
        });
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setNotice("The terminal could not be shown. Stop the question and ask it again.");
      });
    return () => {
      terminal.signal.removeEventListener("abort", end);
      end();
      close?.();
    };
  }, [terminal, label]);

  return (
    <div role="group" aria-label={`${label} terminal`} className="mt-3">
      <div
        style={{ height }}
        className="overflow-hidden rounded-xl border border-[#20332d] bg-[#1b2823] p-2 focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-[#276d54]"
      >
        {/* The rows are counted from this element's whole height, so padding or a
            border on it would cut off the last one. */}
        <div ref={containerRef} className="h-full" />
      </div>
      <div className="mt-2 flex items-start justify-between gap-3 text-[11px] leading-4 text-[#5d7069]">
        <p ref={noticeRef} tabIndex={-1} className="min-w-0 outline-none">
          <span role="status" className="font-bold text-[#b45348]">
            {notice}
          </span>{" "}
          Click the terminal to type. Shift + Esc leaves it.
        </p>
        <div className="flex shrink-0 gap-1.5">
          <button
            type="button"
            aria-label="Make the terminal smaller"
            disabled={height <= MIN_HEIGHT}
            onClick={() => setHeight((current) => current - HEIGHT_STEP)}
            className={SIZE_BUTTON}
          >
            Smaller
          </button>
          <button
            type="button"
            aria-label="Make the terminal larger"
            disabled={height >= MAX_HEIGHT}
            onClick={() => setHeight((current) => current + HEIGHT_STEP)}
            className={SIZE_BUTTON}
          >
            Larger
          </button>
        </div>
      </div>
    </div>
  );
}
