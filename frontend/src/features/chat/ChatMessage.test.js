import assert from "node:assert/strict";
import { after, before, test } from "node:test";

import { startTestServer } from "../../shared/testServer.js";

let server;
let ChatMessage;
let ChatPanel;

before(async () => {
  server = await startTestServer();
  ({ default: ChatMessage } = await server.load("/src/features/chat/ChatMessage.jsx"));
  ({ default: ChatPanel } = await server.load("/src/features/chat/ChatPanel.jsx"));
});

after(() => server?.close());

function findMessages(element, found = []) {
  if (Array.isArray(element)) {
    element.forEach((child) => findMessages(child, found));
  } else if (element?.props) {
    if (element.type === ChatMessage) found.push(element);
    findMessages(element.props.children, found);
  }
  return found;
}

test("a message keeps its props when only the panel around it changes", () => {
  assert.equal(ChatMessage.$$typeof, Symbol.for("react.memo"));
  assert.equal(ChatMessage.compare, null);

  const messages = [
    { id: 1, role: "user", content: "Where is the limit?" },
    { id: 2, role: "assistant", content: "In `config.py`.", source: null },
  ];
  const onOpenDefinition = () => {};
  const render = (question) =>
    findMessages(
      ChatPanel({
        chat: { messages, question },
        repository: { activeRepo: "owner/repo", isRepositoryReady: true },
        isGraphMaximized: false,
        onOpenDefinition,
      }),
    );

  const first = render("");
  const second = render("typed");
  assert.equal(first.length, messages.length);
  first.forEach(({ props }, index) => {
    const next = second[index].props;
    assert.deepEqual(Object.keys(next), Object.keys(props));
    for (const name of Object.keys(props)) {
      assert.ok(Object.is(next[name], props[name]), `${name} changed`);
    }
  });
});
