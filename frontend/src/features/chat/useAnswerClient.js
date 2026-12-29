import { useCallback, useEffect, useRef, useState } from "react";

import { connectCompanion, fetchHandoffStatus } from "../../shared/api.js";
import { isDesktop } from "../../shared/desktop.js";
import { readyClient, resolveAnswerClient } from "./handoff.js";

// The desktop backend keeps what it found for ten seconds.
const RECHECK_MS = 10_500;
const NOT_CONNECTED = { codex: false, claude: false };

// Owns who answers questions, which clients the server says can, and the
// connections to their companions. Launch tokens live in this hook's memory only,
// so reloading the page disconnects it.
export default function useAnswerClient() {
  const [choice, setChoice] = useState(null);
  const [status, setStatus] = useState(null);
  const [statusError, setStatusError] = useState("");
  const [isChecking, setIsChecking] = useState(true);
  const [isRecheckDue, setIsRecheckDue] = useState(false);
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

  // A check the user asked for, by button or by coming back to the window. The
  // client may have become ready since the backend last looked, so if it still is
  // not, one more check follows. That one calls `refresh`, so it is the last.
  const checkAgain = useCallback(() => {
    setIsRecheckDue(isDesktop());
    refresh();
  }, [refresh]);

  const resolved = resolveAnswerClient(choice, status, connected);

  const { canAsk } = resolved;
  useEffect(() => {
    if (!isRecheckDue || isChecking) return undefined;
    if (canAsk) {
      setIsRecheckDue(false);
      return undefined;
    }
    const timer = setTimeout(() => {
      setIsRecheckDue(false);
      refresh();
    }, RECHECK_MS);
    return () => clearTimeout(timer);
  }, [isRecheckDue, isChecking, canAsk, refresh]);

  // Installing or signing in happens in another app, so coming back checks again.
  const isWaitingForClient = isDesktop() && !canAsk && !isChecking;
  useEffect(() => {
    if (!isWaitingForClient) return undefined;
    window.addEventListener("focus", checkAgain);
    return () => window.removeEventListener("focus", checkAgain);
  }, [isWaitingForClient, checkAgain]);

  return {
    ...resolved,
    select: setChoice,
    status,
    statusError,
    isChecking,
    refresh,
    checkAgain,
    willCheckAgain: isRecheckDue && !isChecking && !canAsk,
    connected,
    connect,
    disconnect,
    getLaunchToken: (client) => launchTokensRef.current[client],
  };
}
