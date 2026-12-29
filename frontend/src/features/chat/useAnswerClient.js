import { useCallback, useEffect, useRef, useState } from "react";

import { connectCompanion, fetchHandoffStatus } from "../../shared/api.js";
import { isDesktop } from "../../shared/desktop.js";
import { readyClient, resolveAnswerClient } from "./handoff.js";

const NOT_CONNECTED = { codex: false, claude: false };

// Owns who answers questions, which clients the server says can, and the
// connections to their companions. Launch tokens live in this hook's memory only,
// so reloading the page disconnects it.
export default function useAnswerClient() {
  const [choice, setChoice] = useState(null);
  const [status, setStatus] = useState(null);
  const [statusError, setStatusError] = useState("");
  const [isChecking, setIsChecking] = useState(true);
  const requestRef = useRef(null);
  const launchTokensRef = useRef({});
  const [connected, setConnected] = useState(NOT_CONNECTED);

  const disconnect = useCallback((client) => {
    delete launchTokensRef.current[client];
    setConnected((current) => ({ ...current, [client]: false }));
  }, []);

  const connect = useCallback(async (client, code) => {
    launchTokensRef.current[client] = await connectCompanion({ client, code });
    setConnected((current) => ({ ...current, [client]: true }));
  }, []);

  const refresh = useCallback(async () => {
    requestRef.current?.abort();
    const controller = new AbortController();
    requestRef.current = controller;
    setIsChecking(true);
    let nextStatus = null;
    let error = "";
    try {
      nextStatus = await fetchHandoffStatus({ signal: controller.signal });
    } catch (failure) {
      error =
        failure instanceof TypeError
          ? "Could not reach the CodeGraph server"
          : failure.message;
    }
    if (controller.signal.aborted) return;
    setStatus(nextStatus);
    // Kept from here on, so that a later check never moves the user's questions
    // to another provider.
    setChoice((current) => current ?? readyClient(nextStatus));
    setStatusError(error);
    setIsChecking(false);
  }, []);

  useEffect(() => {
    refresh();
    return () => requestRef.current?.abort();
  }, [refresh]);

  const resolved = resolveAnswerClient(choice, status, connected);

  // Installing or signing in happens in another app, so coming back checks again.
  const isWaitingForClient = isDesktop() && !resolved.canAsk && !isChecking;
  useEffect(() => {
    if (!isWaitingForClient) return undefined;
    window.addEventListener("focus", refresh);
    return () => window.removeEventListener("focus", refresh);
  }, [isWaitingForClient, refresh]);

  return {
    ...resolved,
    select: setChoice,
    status,
    statusError,
    isChecking,
    refresh,
    connected,
    connect,
    disconnect,
    getLaunchToken: (client) => launchTokensRef.current[client],
  };
}
