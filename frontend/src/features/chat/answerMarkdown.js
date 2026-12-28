import { createElement } from "react";

// Answers can repeat text from the repository, and loading an image sends its
// URL out without a click, so an injected image could leak code. Only the alt
// text is kept. Web links open in a new tab because leaving the dashboard
// deletes the active repository.
export const ANSWER_COMPONENTS = {
  img: ({ alt }) => alt || null,
  a: ({ node, ...props }) =>
    createElement("a", {
      ...props,
      ...(/^https?:/i.test(props.href ?? "") && {
        target: "_blank",
        rel: "noopener noreferrer",
      }),
    }),
};
