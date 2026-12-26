import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { ANSWER_COMPONENTS } from "./answerMarkdown.js";

test("answers never load images", () => {
  const html = renderToStaticMarkup(
    createElement(
      ReactMarkdown,
      { remarkPlugins: [remarkGfm], components: ANSWER_COMPONENTS },
      [
        "Before ![inline](https://evil.test/?a) after",
        "![reference][ref]",
        '<img src="https://evil.test/?c">',
        "[ref]: https://evil.test/?b",
      ].join("\n\n"),
    ),
  );

  assert.doesNotMatch(html, /<(img|link)/);
  assert.match(html, /Before inline after/);
});
