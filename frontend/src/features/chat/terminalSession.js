const EXCHANGE_INTERVAL_MS = 100;
const RETRY_INTERVAL_MS = 1_000;
const EXCHANGE_TIMEOUT_MS = 10_000;
const MAX_FAILURES = 10;
// Of one request, and so of one paste.
export const MAX_INPUT_BYTES = 4 * 1024;
export const MAX_WAITING_BYTES = 64 * 1024;

const NOTHING = new Uint8Array();

const pause = (ms, signal) =>
  new Promise((resolve) => {
    const finish = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      resolve();
    };
    const timer = setTimeout(finish, ms);
    signal.addEventListener("abort", finish);
  });

// Settles like `promise`, or rejects as soon as the signal aborts.
function untilAborted(promise, signal) {
  return new Promise((resolve, reject) => {
    const abort = () => reject(signal.reason);
    if (signal.aborted) abort();
    signal.addEventListener("abort", abort);
    promise
      .then(resolve, reject)
      .finally(() => signal.removeEventListener("abort", abort));
  });
}

// Carries bytes between the page and a question's terminal, one request at a time
// so that they stay in order. `write` resolves once the output is on the screen.
export function createTerminalSession({
  exchange,
  getSize,
  write,
  onNotice,
  signal,
  wait = pause,
}) {
  let waiting = [];
  let waitingBytes = 0;
  let isOver = false;

  const discardInput = () => {
    waiting = [];
    waitingBytes = 0;
  };

  // Takes as many whole entries as fit in one request.
  const takeInput = () => {
    if (!waitingBytes) return NOTHING;
    const input = new Uint8Array(Math.min(waitingBytes, MAX_INPUT_BYTES));
    let length = 0;
    while (waiting.length && length + waiting[0].length <= input.length) {
      input.set(waiting[0], length);
      length += waiting.shift().length;
    }
    waitingBytes -= length;
    return input.subarray(0, length);
  };

  // Each call is one key or one paste. It is sent in one request or not at all: if
  // only the first half of a paste arrived, what follows would become part of it.
  const send = (bytes) => {
    if (isOver || signal.aborted || !bytes.length) return;
    if (
      bytes.length > MAX_INPUT_BYTES ||
      waitingBytes + bytes.length > MAX_WAITING_BYTES
    ) {
      onNotice("That was too much text at once, so none of it was entered.");
      return;
    }
    waiting.push(bytes);
    waitingBytes += bytes.length;
  };

  const exchangeOnce = async (input) => {
    // Not AbortSignal.any, which is missing from WebKit before macOS 14.4.
    const request = new AbortController();
    const abort = () => request.abort();
    const timer = setTimeout(abort, EXCHANGE_TIMEOUT_MS);
    signal.addEventListener("abort", abort);
    try {
      return await untilAborted(
        exchange({ ...getSize(), input }, { signal: request.signal }),
        signal,
      );
    } finally {
      clearTimeout(timer);
      signal.removeEventListener("abort", abort);
    }
  };

  // Runs until the signal aborts or the terminal stays out of reach.
  const run = async () => {
    let failures = 0;
    let isInputLost = false;
    await wait(EXCHANGE_INTERVAL_MS, signal);
    while (!signal.aborted) {
      const input = takeInput();
      try {
        const output = await exchangeOnce(input);
        if (output.length) await untilAborted(write(output), signal);
        if (failures) {
          onNotice(
            isInputLost
              ? "What you typed last may not have arrived. Check the terminal before you go on."
              : "",
          );
        } else if (input.length) {
          onNotice("");
        }
        failures = 0;
        isInputLost = false;
      } catch {
        if (signal.aborted) break;
        failures += 1;
        // It may have arrived, so it is never sent again. What was typed after it
        // could then answer the wrong prompt, so that goes too.
        isInputLost ||= input.length + waitingBytes > 0;
        discardInput();
        if (failures === MAX_FAILURES) {
          onNotice("The terminal cannot be reached. Stop the question and ask it again.");
          break;
        }
        onNotice("Reconnecting to the terminal…");
      }
      await wait(failures ? RETRY_INTERVAL_MS : EXCHANGE_INTERVAL_MS, signal);
    }
    isOver = true;
    discardInput();
  };

  return { send, run };
}
