import { useEffect, useState } from "react";

import { isDesktop } from "../../shared/desktop.js";
import ClientTerminal from "./ClientTerminal.jsx";
import { clientLabel } from "./handoff.js";

function TimeLeft({ expiresAt }) {
  const [now, setNow] = useState(Date.now);

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(timer);
  }, []);

  const seconds = Math.max(0, Math.ceil((expiresAt - now) / 1000));
  return (
    <span className="shrink-0 tabular-nums">
      Expires in {Math.floor(seconds / 60)}:{String(seconds % 60).padStart(2, "0")}
    </span>
  );
}

function instructions(client) {
  const label = clientLabel(client);
  if (!isDesktop()) {
    return `${label} opens in the terminal where the companion runs. If it asks, sign in or approve its CodeGraph tools there. The answer appears here.`;
  }
  return client === "claude"
    ? `${label} runs in a terminal below, under your own account. It uses CodeGraph's tools for this question without asking. If it asks anything else, such as whether to trust its folder the first time, read it and answer there. Its answer to your question then appears here.`
    : `${label} is working inside CodeGraph. The answer appears here.`;
}

// Shown in place of the answer while the user's client works on the question.
export default function HandoffPending({ handoff }) {
  const { client, expiresAt, terminal } = handoff;
  const label = clientLabel(client);

  return (
    <div className="text-[12px] leading-5">
      <div className="flex flex-wrap items-center justify-between gap-x-3 text-[11px] text-[#5d7069]">
        <p className="inline-flex items-center gap-2 font-bold" role="status">
          <span className="inline-flex gap-1" aria-hidden="true">
            <i className="typing-dot" />
            <i className="typing-dot [animation-delay:150ms]" />
            <i className="typing-dot [animation-delay:300ms]" />
          </span>
          Waiting for {label}
        </p>
        <TimeLeft expiresAt={expiresAt} />
      </div>
      <p className="mt-2">{instructions(client)}</p>
      {terminal && <ClientTerminal client={client} terminal={terminal} />}
    </div>
  );
}
