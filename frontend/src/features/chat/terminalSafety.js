export const MIN_SIZE = { cols: 20, rows: 5 };
const MAX_SIZE = { cols: 300, rows: 100 };

// The size to use, or null to keep the current one. A hidden panel measures next
// to nothing, and shrinking to that would garble the client's screen.
export function boundedSize(proposed) {
  if (!(proposed?.cols >= MIN_SIZE.cols && proposed.rows >= MIN_SIZE.rows)) return null;
  return {
    cols: Math.min(proposed.cols, MAX_SIZE.cols),
    rows: Math.min(proposed.rows, MAX_SIZE.rows),
  };
}

// OSC 8 is a link whose text can hide its target; 52 reads and sets the clipboard.
const BLOCKED_OSC = [8, 52];

// The terminal shows text from repositories, which nobody vetted. xterm already
// ignores requests to move or read the window unless `windowOptions` allows them.
export function blockUnsafeSequences(parser) {
  for (const id of BLOCKED_OSC) parser.registerOscHandler(id, () => true);
}

// Pasted text on one line, without control characters. A line break would count as
// Enter and could approve a prompt, unless the client has bracketed paste on. The
// page can be a moment behind on that, so it never relies on it. An escape could
// also end a bracketed paste early.
export const pastedText = (text) =>
  text
    .replace(/[\r\n]+$/, "")
    .replace(/\r\n|[\r\n\t]/g, " ")
    .replace(/[\u0000-\u001f\u007f-\u009f]/g, "");
