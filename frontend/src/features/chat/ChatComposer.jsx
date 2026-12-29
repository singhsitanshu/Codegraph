import Icon from "../../shared/Icon.jsx";
import { isDesktop } from "../../shared/desktop.js";
import { API_CHAT, CLIENTS, clientLabel } from "./handoff.js";

function composerHint({ activeRepo, answerClient, streaming, isStopping }) {
  if (!activeRepo) return "Repository context is required";
  const { selected, canAsk } = answerClient;
  const label = clientLabel(selected);
  if (isStopping) return "Stopping…";
  if (streaming) {
    return selected === API_CHAT
      ? "Waiting for the API"
      : `Waiting for ${label} · Stop cancels the question`;
  }
  if (selected === API_CHAT) {
    return "Billed to the server's API key · Enter to send · Shift + Enter for a new line";
  }
  if (isDesktop()) {
    if (!canAsk) return `${label} is not ready yet. See “Answer with” above`;
    const plan = `your ${CLIENTS[selected].account} plan or billing`;
    return selected === "claude"
      ? `Opens ${label} in Terminal and uses ${plan}`
      : `Runs ${label} in CodeGraph and uses ${plan}`;
  }
  if (!canAsk) return `Connect ${label} above to ask questions`;
  return `Opens ${label} in your terminal and uses your ${CLIENTS[selected].account} plan or billing`;
}

// Codex answers inside the desktop app. Every other client opens a terminal.
const sendLabel = (selected) =>
  isDesktop() && selected === "codex"
    ? `Ask ${clientLabel(selected)}`
    : `Open in ${clientLabel(selected)}`;

export default function ChatComposer({ chat, repository }) {
  const { activeRepo, isDeleting, isRepositoryReady } = repository;
  const { answerClient, chatError, input, isStopping, setInput, streaming } = chat;
  const usesApi = answerClient.selected === API_CHAT;

  return (
    <div className="shrink-0 px-5 pb-5 md:px-8 md:pb-7">
      <form
        onSubmit={(event) =>
          chat.sendMessage(event, isRepositoryReady ? activeRepo : null)
        }
        className="mx-auto max-w-2xl rounded-[20px] border border-[#d7e0da] bg-white p-2 shadow-[0_14px_40px_rgba(32,51,45,0.09)] focus-within:border-[#92aa9f]"
      >
        <textarea
          aria-label="Message"
          disabled={!isRepositoryReady}
          className="max-h-32 min-h-12 w-full resize-none bg-transparent px-3 py-2 text-[13px] leading-5 text-[#263a33] outline-none placeholder:text-[#9ba7a2]"
          placeholder={
            activeRepo
              ? "Ask about a function or dependency…"
              : "Ingest a repository to start asking questions"
          }
          rows="2"
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={(event) => {
            // Starting a client takes the button, so a stray Enter cannot do it.
            if (usesApi && event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              event.currentTarget.form?.requestSubmit();
            }
          }}
        />
        <div className="flex items-center justify-between gap-3 px-2 pb-1">
          <span className={`text-[10px] ${chatError ? "text-[#b45348]" : "text-[#9aa6a1]"}`}>
            {chatError ||
              composerHint({ activeRepo, answerClient, streaming, isStopping })}
          </span>
          {streaming ? (
            <button
              type="button"
              onClick={chat.stopStreaming}
              disabled={isStopping}
              className="grid size-8 shrink-0 place-items-center rounded-xl bg-[#edf1ee] text-[#43554f] transition hover:bg-[#e1e8e3] disabled:cursor-not-allowed disabled:opacity-40"
              aria-label="Stop response"
            >
              <Icon name="stop" className="size-4" />
            </button>
          ) : (
            <button
              type="submit"
              disabled={
                !input.trim() || !activeRepo || isDeleting || !answerClient.canAsk
              }
              className={`inline-flex h-8 shrink-0 items-center justify-center gap-2 rounded-xl bg-[#174f3d] text-[11px] font-bold text-white transition hover:bg-[#0f3e2f] disabled:cursor-not-allowed disabled:opacity-35 ${
                usesApi ? "w-8" : "px-3"
              }`}
              aria-label={usesApi ? "Send message" : undefined}
            >
              {!usesApi && sendLabel(answerClient.selected)}
              <Icon name="arrow" className="size-4" />
            </button>
          )}
        </div>
      </form>
    </div>
  );
}
