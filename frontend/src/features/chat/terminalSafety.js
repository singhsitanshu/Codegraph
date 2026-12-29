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

// Pasted text without control characters. An escape could end the paste early, and
// the rest would then count as typed, Enter included.
export const pastedText = (text) =>
  text.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]/g, "");
