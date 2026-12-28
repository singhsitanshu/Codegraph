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

test("web links open outside the dashboard and script links are dropped", () => {
  const html = renderToStaticMarkup(
    createElement(
      ReactMarkdown,
      { components: ANSWER_COMPONENTS },
      "[docs](https://docs.test/) [bad](javascript:alert(1))",
    ),
  );
  assert.match(html, /href="https:\/\/docs.test\/" target="_blank" rel="noopener noreferrer"/);
  assert.doesNotMatch(html, /javascript:/);
});
