import { useEffect, useRef, useState } from "react";

import { requestChat } from "../../shared/api.js";
import { readChatResponse } from "./chatResponse.js";
import { isDesktop } from "../../shared/desktop.js";
import {
  API_CHAT,
  cancelWarning,
  clientLabel,
  closedAdvice,
  isCompanionLost,
  runHandoff,
} from "./handoff.js";
import { readOpenedSource } from "./openedSource.js";
import useAnswerClient from "./useAnswerClient.js";

const starterMessages = [
  {
    id: "welcome",
    role: "assistant",
    content:
      "Ask me about the call graph — for example, “What calls verify_signature?”",
  },
];

// Owns the conversation with the code agent and the request it waits for.
export default function useChat() {
  const [messages, setMessages] = useState(starterMessages);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [isStopping, setIsStopping] = useState(false);
  const [chatError, setChatError] = useState("");
  const abortRef = useRef(null);
  const messagesEndRef = useRef(null);
  const answerClient = useAnswerClient();

  useEffect(() => {
    // The opening view starts at the top, where the repository and client are set up.
    if (messages === starterMessages) return;
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  // Closing the page does not unmount React, so an open question is cancelled on
  // both.
  useEffect(() => {
    const abortRequest = () => abortRef.current?.abort();
    window.addEventListener("pagehide", abortRequest);
    return () => {
      window.removeEventListener("pagehide", abortRequest);
      abortRequest();
    };
  }, []);

  // Cancelling a question takes a moment, so `streaming` ends a little later.
  const stopStreaming = () => {
    if (!abortRef.current) return;
    setIsStopping(true);
    abortRef.current.abort();
  };

  const clearChatError = () => setChatError("");

  const resetChat = () => {
    setMessages(starterMessages);
    setInput("");
    setChatError("");
  };

  const announceRepository = (repoName) => {
    // The local model may have come or gone since the page loaded.
    answerClient.refresh();
    setMessages([
      starterMessages[0],
      {
        id: crypto.randomUUID(),
        role: "assistant",
        content: `${repoName} is indexed and ready for questions.`,
      },
    ]);
  };

  // `readyRepo` is the repository name when one is ready for questions, else null.
  const sendMessage = async (event, readyRepo) => {
    event.preventDefault();
    const prompt = input.trim();
    if (!prompt || streaming) return;
    if (!readyRepo) {
      setChatError("Ingest a repository before asking code-graph questions");
      return;
    }
    const { selected, canAsk } = answerClient;
    const usesApi = selected === API_CHAT;
    const label = clientLabel(selected);
    if (!canAsk) {
      setChatError(
        isDesktop()
          ? `${label} is not ready to answer questions`
          : `Connect ${label} before asking questions`,
      );
      return;
    }

    const userMessage = { id: crypto.randomUUID(), role: "user", content: prompt };
    const assistantId = crypto.randomUUID();
    setMessages((current) => [
      ...current,
      userMessage,
      { id: assistantId, role: "assistant", content: "" },
    ]);
    setInput("");
    setChatError("");
    setStreaming(true);

    const controller = new AbortController();
    abortRef.current = controller;
    let accumulated = "";
    let source = null;
    let isCancelUnconfirmed = false;
    const updateAnswer = (fields) =>
      setMessages((current) =>
        current.map((message) =>
          message.id === assistantId ? { ...message, ...fields } : message,
        ),
      );
    const showAccumulatedResponse = () =>
      updateAnswer({ content: accumulated, source });

    try {
      if (usesApi) {
        const response = await requestChat(prompt, readyRepo, {
          signal: controller.signal,
        });
        await readChatResponse(response, (text, openedSource) => {
          accumulated = text;
          source = openedSource ?? null;
          showAccumulatedResponse();
        });
      } else {
        let handoff = null;
        const answer = await runHandoff({
          client: selected,
          repoName: readyRepo,
          message: prompt,
          launchToken: answerClient.getLaunchToken(selected),
          signal: controller.signal,
          onCreated: (created) => {
            handoff = created;
            updateAnswer({ handoff });
          },
          // The client asks for approvals there. Codex needs none.
          onTerminal:
            isDesktop() && selected === "claude"
              ? (terminal) => updateAnswer({ handoff: { ...handoff, terminal } })
              : undefined,
          onCancelUnconfirmed: () => {
            isCancelUnconfirmed = true;
          },
        });
        updateAnswer({
          content: answer.response,
          source: readOpenedSource(answer.source),
          handoff: null,
          viaClient: selected,
        });
      }
    } catch (error) {
      if (controller.signal.aborted) {
        if (!accumulated) {
          accumulated = usesApi ? "Response stopped." : "Question stopped.";
        }
      } else {
        const hasClosed = isDesktop() && error.isClientGone;
        const message = hasClosed
          ? `${label} closed before it answered`
          : error instanceof Error
            ? error.message
            : "Chat request failed";
        setChatError(message);
        if (!accumulated) {
          accumulated = usesApi
            ? `${label} request failed: ${message}`
            : hasClosed
              ? closedAdvice(selected)
              : `${label} did not answer: ${message}`;
        }
        if (isDesktop()) {
          // It may have been signed out or removed. The panel then says so.
          if (!usesApi) answerClient.refresh();
        } else if (isCompanionLost(error)) {
          answerClient.disconnect(selected);
          answerClient.refresh();
          accumulated += `\n\nConnect ${label} again with the steps above.`;
        }
      }
      if (isCancelUnconfirmed) {
        const warning = cancelWarning(selected);
        setChatError(warning);
        accumulated += `\n\n**${warning}**`;
      }
      updateAnswer({ content: accumulated, source, handoff: null });
    } finally {
      abortRef.current = null;
      setStreaming(false);
      setIsStopping(false);
    }
  };

  return {
    messages,
    answerClient,
    input,
    setInput,
    streaming,
    isStopping,
    chatError,
    messagesEndRef,
    sendMessage,
    stopStreaming,
    clearChatError,
    resetChat,
    announceRepository,
  };
}
