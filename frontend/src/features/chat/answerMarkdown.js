// Answers can repeat text from the repository, and loading an image sends its
// URL out without a click, so an injected image could leak code. Only the alt
// text is kept.
export const ANSWER_COMPONENTS = {
  img: ({ alt }) => alt || null,
};
