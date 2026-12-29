import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";

import { MIN_SIZE, blockUnsafeSequences, boundedSize, pastedText } from "./terminalSafety.js";
import { createTerminalSession } from "./terminalSession.js";

const encoder = new TextEncoder();

// Shows a question's terminal in `container` until the signal aborts. Loaded only
// when a terminal is needed, because xterm is large.
export function openTerminal(container, { terminal, label, onLeave, onNotice, signal }) {
  const screen = new Terminal({
    ...MIN_SIZE,
    fontFamily: "Menlo, Monaco, monospace",
    fontSize: 11,
    lineHeight: 1.2,
    minimumContrastRatio: 4.5,
    screenReaderMode: true,
    scrollback: 2_000,
    theme: {
      background: "#1b2823",
      foreground: "#e3ebe6",
      cursor: "#e4ff9b",
      selectionBackground: "#4b6b5f",
    },
  });
  blockUnsafeSequences(screen.parser);
  const fitAddon = new FitAddon();
  screen.loadAddon(fitAddon);

  // The terminal takes Tab and Escape, so leaving it needs a key of its own.
  screen.attachCustomKeyEventHandler((event) => {
    if (event.key !== "Escape" || !event.shiftKey) return true;
    event.preventDefault();
    if (event.type === "keydown") onLeave();
    return false;
  });
  // Before xterm's own listeners, which would paste control characters as well.
  const paste = (event) => {
    event.preventDefault();
    event.stopPropagation();
    const text = pastedText(event.clipboardData?.getData("text/plain") ?? "");
    if (text) screen.paste(text);
  };
  container.addEventListener("paste", paste, true);
  screen.open(container);
  screen.textarea?.setAttribute("aria-label", label);

  const fit = () => {
    const size = boundedSize(fitAddon.proposeDimensions());
    if (size) screen.resize(size.cols, size.rows);
  };
  fit();
  const observer = new ResizeObserver(fit);
  observer.observe(container);

  const session = createTerminalSession({
    exchange: terminal.exchange,
    getSize: () => ({ cols: screen.cols, rows: screen.rows }),
    write: (output) => new Promise((resolve) => screen.write(output, resolve)),
    onNotice,
    signal,
  });
  screen.onData((text) => session.send(encoder.encode(text)));
  screen.onBinary((text) =>
    session.send(Uint8Array.from(text, (character) => character.charCodeAt(0))),
  );
  session.run().finally(() => {
    screen.options.disableStdin = true;
  });

  return () => {
    observer.disconnect();
    container.removeEventListener("paste", paste, true);
    screen.dispose();
  };
}
