import Icon from "../../shared/Icon.jsx";
import { CLIENTS } from "./handoff.js";

const CHECK_AGAIN =
  "inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-[#d7ded8] bg-white px-2.5 py-1 text-[9px] font-extrabold uppercase tracking-[0.1em] text-[#52645d] transition hover:border-[#bfcac2] disabled:cursor-not-allowed disabled:opacity-50";

// `signIn` is a command, because CodeGraph never handles the sign-in itself.
const GUIDES = {
  codex: {
    url: "https://developers.openai.com/codex/cli",
    signIn: "codex login",
    subscription: "your ChatGPT account",
  },
  claude: {
    url: "https://code.claude.com/docs/en/setup",
    signIn: "claude auth login",
    subscription: "a Claude Pro, Max, Team or Enterprise plan",
  },
};

const DETAILS = {
  ready: "Ready",
  missing: "Not installed",
  signed_out: "Signed out",
  unsupported: "Needs attention",
  unknown: "Not checked",
};

export function readinessDetail({ status, isChecking }, client) {
  if (!status && isChecking) return "Checking…";
  return DETAILS[status?.desktopClients?.[client] ?? "unknown"];
}

function readinessText({ status, statusError, isChecking }, client) {
  const { label } = CLIENTS[client];
  if (!status) return isChecking ? "Looking for Codex and Claude Code…" : statusError;
  return {
    ready: `${label} is ready`,
    missing: `${label} is not installed on this Mac`,
    signed_out: `${label} is signed out`,
    unsupported: `${label} needs a subscription sign-in or an update`,
    unknown: `Could not check ${label}`,
  }[status.desktopClients[client]];
}

function GuideLink({ client, children }) {
  return (
    <a
      href={GUIDES[client].url}
      target="_blank"
      rel="noreferrer"
      className="font-bold text-[#174f3d] underline underline-offset-2"
    >
      {children}
    </a>
  );
}

function Guidance({ client, state }) {
  const { label } = CLIENTS[client];
  const { signIn, subscription } = GUIDES[client];
  if (state === "missing") {
    return (
      <>
        <GuideLink client={client}>Install {label}</GuideLink>, sign in with{" "}
        {subscription}, then come back here.
      </>
    );
  }
  if (state === "signed_out") {
    return (
      <>
        Open Terminal, run <code>{signIn}</code> and sign in with {subscription}. Then
        come back here.
      </>
    );
  }
  if (state === "unsupported") {
    return (
      <>
        CodeGraph does not use API keys or other providers. Open Terminal, run{" "}
        <code>{signIn}</code> and sign in with {subscription}. If you already did,
        this version is too old: update it with the{" "}
        <GuideLink client={client}>{label} install guide</GuideLink>. Then come back
        here.
      </>
    );
  }
  return `Check again. If that does not help, open ${label} in Terminal to see whether it starts.`;
}

function Privacy({ client }) {
  const { label, provider } = CLIENTS[client];
  return (
    <p className="mt-2 rounded-lg border border-[#e6d3a3] bg-[#fdf8e9] px-2.5 py-1.5 text-[11px] leading-4 text-[#6f5613]">
      <strong>Code leaves this Mac.</strong> Each question you send{" "}
      {client === "claude"
        ? `runs ${label} in a terminal inside CodeGraph. It uses CodeGraph's tools for that question without asking you, and`
        : `runs ${label} inside CodeGraph. It`}{" "}
      sends the question and the source it reads to {provider} under your account and
      counts toward your plan or billing.
    </p>
  );
}

// The desktop app finds and starts the installed clients itself, so this only
// reports whether the selected one can be used, and what to do if not.
export default function DesktopClientSetup({ answerClient }) {
  const { selected: client, status, isChecking } = answerClient;
  const state = status?.desktopClients?.[client];
  const isReady = state === "ready";
  const isFailed = !status && !isChecking;

  return (
    <>
      <div className="mt-3 flex items-center justify-between gap-3">
        <p
          role="status"
          className={`inline-flex min-w-0 items-center gap-2 text-[11px] font-bold ${
            isFailed ? "text-[#b45348]" : "text-[#52645d]"
          }`}
        >
          <i
            aria-hidden="true"
            className={`size-1.5 shrink-0 rounded-full ${isReady ? "bg-[#65a56c]" : "bg-[#c6a34d]"}`}
          />
          {readinessText(answerClient, client)}
        </p>
        <button
          type="button"
          onClick={answerClient.checkAgain}
          disabled={isChecking}
          className={CHECK_AGAIN}
        >
          <Icon name="refresh" className={`size-3 ${isChecking ? "animate-spin" : ""}`} />
          Check again
        </button>
      </div>
      {state && !isReady && (
        <p className="mt-1 text-[11px] leading-4 text-[#5d7069]">
          <Guidance client={client} state={state} />
          {answerClient.willCheckAgain && " CodeGraph checks once more in a few seconds."}
        </p>
      )}
      <Privacy client={client} />
    </>
  );
}
