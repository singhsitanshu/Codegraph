import { useState } from "react";

import CopyableText from "../../shared/CopyableText.jsx";
import Icon from "../../shared/Icon.jsx";
import { isDesktop } from "../../shared/desktop.js";
import { API_CHAT, CLIENTS, setupCommands } from "./handoff.js";

function ClientOption({ id, title, detail, answerClient, disabled }) {
  const isSelected = answerClient.selected === id;
  return (
    <label
      className={`min-w-0 flex-1 basis-28 rounded-xl border px-3 py-2 transition has-focus-visible:outline-2 has-focus-visible:outline-[#276d54] ${
        isSelected
          ? "border-[#174f3d] bg-[#edf2ee]"
          : "border-[#d7e0da] bg-white hover:border-[#92aa9f]"
      } ${disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer"}`}
    >
      <input
        type="radio"
        name="answer-client"
        className="sr-only"
        checked={isSelected}
        disabled={disabled}
        onChange={() => answerClient.select(id)}
      />
      <span className="block text-xs font-bold text-[#263a33]">{title}</span>
      <span className="block text-[10px] text-[#71817b]">{detail}</span>
    </label>
  );
}

const SMALL_BUTTON =
  "inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-[#d7ded8] bg-white px-2.5 py-1 text-[9px] font-extrabold uppercase tracking-[0.1em] text-[#52645d] transition hover:border-[#bfcac2] disabled:cursor-not-allowed disabled:opacity-50";

function ConnectForm({ client, connect }) {
  const { label } = CLIENTS[client];
  const [code, setCode] = useState("");
  const [error, setError] = useState("");
  const [isConnecting, setIsConnecting] = useState(false);

  const submit = async (event) => {
    event.preventDefault();
    setError("");
    setIsConnecting(true);
    try {
      await connect(client, code.trim());
    } catch (failure) {
      setError(
        failure instanceof TypeError
          ? "Could not reach the CodeGraph server"
          : failure.message,
      );
      setIsConnecting(false);
    }
  };

  return (
    <form onSubmit={submit}>
      <div className="flex items-center gap-2">
        <input
          type="text"
          aria-label={`Setup code for ${label}`}
          placeholder="Setup code from the terminal"
          autoComplete="off"
          autoCapitalize="off"
          spellCheck="false"
          value={code}
          onChange={(event) => setCode(event.target.value)}
          className="min-w-0 flex-1 rounded-lg border border-[#d7e0da] bg-white px-2.5 py-1.5 font-mono text-[11px] leading-5 text-[#263a33] outline-none focus:border-[#92aa9f]"
        />
        <button
          type="submit"
          disabled={!code.trim() || isConnecting}
          className="shrink-0 rounded-lg bg-[#174f3d] px-3 py-2 text-[10px] font-extrabold uppercase tracking-[0.1em] text-white transition hover:bg-[#0f3e2f] disabled:cursor-not-allowed disabled:opacity-40"
        >
          {isConnecting ? "Connecting…" : "Connect"}
        </button>
      </div>
      {error && (
        <p role="alert" className="mt-1 text-[#b45348]">
          {error}
        </p>
      )}
    </form>
  );
}

// The desktop app's menu runs the pairing and the companion, so no commands.
function DesktopSetupSteps({ client, connect }) {
  const { label } = CLIENTS[client];
  return (
    <div className="mt-2 space-y-2 text-[11px] leading-4 text-[#5d7069]">
      <p>Set up once, then ask as many questions as you like.</p>
      <p className="font-bold">Choose “Connect {label}…” in the Agents menu</p>
      <p>
        The menu is in the menu bar at the top of the screen. It opens a Terminal
        window that pairs {label} and prints a setup code. Keep that window open.
      </p>
      <p>
        If you are connecting again or the code expired, first press Ctrl-C in the
        previous Terminal window. Only one can run, and each start prints a new code
        that works once.
      </p>
      <p className="font-bold">Enter the setup code it prints</p>
      <ConnectForm client={client} connect={connect} />
      <p>
        Pairing does not mean you are signed in. {label} asks you to sign in when it
        opens, and you choose its model there. It has to be installed on this Mac.
      </p>
    </div>
  );
}

function SetupSteps({ client, isPaired, connect }) {
  const { label } = CLIENTS[client];
  const commands = setupCommands(client);
  return (
    <div className="mt-2 space-y-2 text-[11px] leading-4 text-[#5d7069]">
      <p>
        Set up once, then ask as many questions as you like. Run commands from{" "}
        <code>backend</code> with its virtual environment active.
      </p>
      {!isPaired && (
        <>
          <p className="font-bold">Pair {label}, then refresh pairing</p>
          <CopyableText label={`Command to pair ${label}`} text={commands.pair} />
        </>
      )}
      <p className="font-bold">Start the companion and leave it running</p>
      <CopyableText
        label={`Command to start the ${label} companion`}
        text={commands.connect}
      />
      <p>
        If you reloaded this page, are connecting again, or the code expired, first
        press Ctrl-C in the previous companion&apos;s terminal. Only one can run, and
        each start prints a new code that works once.
      </p>
      <p className="font-bold">Enter the setup code it prints</p>
      <ConnectForm client={client} connect={connect} />
      <p>
        Pairing does not mean you are signed in. {label} asks you to sign in when it
        opens, and you choose its model there.
      </p>
    </div>
  );
}

function ClientSetup({ answerClient, disabled }) {
  const { selected: client, status, statusError, isChecking } = answerClient;
  const { label, provider } = CLIENTS[client];
  const isPaired = status?.paired[client] === true;
  const isConnected = answerClient.connected[client];

  let statusText = statusError || "Checking pairing…";
  if (isConnected) statusText = `${label} is connected`;
  else if (isPaired) statusText = `${label} is paired, not connected`;
  else if (status) statusText = `${label} is not paired`;

  return (
    <>
      <div className="mt-3 flex items-center justify-between gap-3">
        <p
          role="status"
          className={`inline-flex min-w-0 items-center gap-2 text-[11px] font-bold ${
            statusError && !isConnected ? "text-[#b45348]" : "text-[#52645d]"
          }`}
        >
          <i
            aria-hidden="true"
            className={`size-1.5 shrink-0 rounded-full ${isConnected ? "bg-[#65a56c]" : "bg-[#c6a34d]"}`}
          />
          {statusText}
        </p>
        {isConnected ? (
          <button
            type="button"
            onClick={() => answerClient.disconnect(client)}
            disabled={disabled}
            className={SMALL_BUTTON}
          >
            Connect again
          </button>
        ) : (
          <button
            type="button"
            onClick={answerClient.refresh}
            disabled={isChecking}
            className={SMALL_BUTTON}
          >
            <Icon name="refresh" className={`size-3 ${isChecking ? "animate-spin" : ""}`} />
            Refresh pairing
          </button>
        )}
      </div>

      {isConnected ? (
        <p className="mt-2 text-[11px] leading-4 text-[#5d7069]">
          {isDesktop()
            ? "Keep the Terminal window open. After reloading or reopening CodeGraph you have to connect again from the Agents menu."
            : "Keep the companion running. Reloading this page disconnects it, and you then have to restart the companion for a new code."}
        </p>
      ) : isDesktop() ? (
        <DesktopSetupSteps
          key={client}
          client={client}
          connect={answerClient.connect}
        />
      ) : (
        <SetupSteps
          key={client}
          client={client}
          isPaired={isPaired}
          connect={answerClient.connect}
        />
      )}

      <p className="mt-3 rounded-lg border border-[#e6d3a3] bg-[#fdf8e9] px-2.5 py-1.5 text-[11px] leading-4 text-[#6f5613]">
        <strong>Code leaves this machine.</strong> Each question opens {label}, which
        sends the source it reads to {provider} under your account and counts toward
        your plan or billing. CodeGraph cannot block {label}&apos;s own tools, such as a
        shell, so check what you approve in the terminal.
      </p>
    </>
  );
}

// What code search can do now. Whether the active repository was indexed for it
// is not known here, so this only says what indexing takes.
const SEARCH_NOTES = {
  openai:
    "Semantic search uses OpenAI embeddings, billed to the server's API key. Ingest a repository again if it was indexed without them.",
  local:
    "Semantic search is available through the local Qwen3 model, at no API cost. Ingest a repository to index it, again if it was indexed without the model.",
  lexical:
    "Semantic search is off because the local Qwen3 model is unavailable or turned off. Search still matches names and text. CodeGraph never downloads the model or uses a paid one instead.",
};

// Chooses who answers questions and shows how to connect them.
export default function AnswerClientPanel({ answerClient, disabled }) {
  const { selected, status } = answerClient;
  return (
    <section className="rounded-2xl border border-[#d8e1da] bg-[#fdfefb] p-3 shadow-[0_5px_18px_rgba(32,51,45,0.04)]">
      <fieldset disabled={disabled}>
        <legend className="text-[10px] font-extrabold uppercase tracking-[0.15em] text-[#71817b]">
          Answer with
        </legend>
        <div className="mt-2 flex flex-wrap gap-2">
          {Object.entries(CLIENTS).map(([id, { label, account }]) => (
            <ClientOption
              key={id}
              id={id}
              title={label}
              detail={`Your ${account} account`}
              answerClient={answerClient}
              disabled={disabled}
            />
          ))}
          {status?.paidApi && (
            <ClientOption
              id={API_CHAT}
              title="API chat"
              detail="Server's paid API key"
              answerClient={answerClient}
              disabled={disabled}
            />
          )}
        </div>
      </fieldset>
      {selected === API_CHAT ? (
        <p className="mt-3 text-[11px] leading-4 text-[#5d7069]">
          Questions and the code needed to answer them go to Anthropic, and each one is
          billed to the server&apos;s API key.
        </p>
      ) : (
        <ClientSetup answerClient={answerClient} disabled={disabled} />
      )}
      {status && (
        <p className="mt-2 text-[11px] leading-4 text-[#71817b]">
          {SEARCH_NOTES[status.embeddingMode]}
        </p>
      )}
    </section>
  );
}
