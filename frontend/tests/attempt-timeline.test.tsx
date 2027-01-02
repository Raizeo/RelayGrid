import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import React from "react";
import { JSDOM } from "jsdom";
import type { ApiAttempt } from "../src/lib/types";

const dom = new JSDOM("<!doctype html><html><body></body></html>", { url: "http://localhost" });
Object.assign(globalThis, {
  window: dom.window,
  document: dom.window.document,
  HTMLElement: dom.window.HTMLElement,
  Node: dom.window.Node,
});
Object.defineProperty(globalThis, "navigator", { configurable: true, value: dom.window.navigator });

// The DOM globals must exist before loading React Testing Library.
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { render, screen, fireEvent, cleanup, waitFor } = require("@testing-library/react");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { AttemptTimeline, orderAttempts } = require("../src/components/events/attempt-timeline");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { CopyButton } = require("../src/components/ui/primitives");
afterEach(cleanup);

const base: ApiAttempt = {
  id: "a1", attempt_number: 1, status: "delivered", started_at: "2027-01-01T00:00:00Z",
  completed_at: "2027-01-01T00:00:01Z", response_status: 200, duration_ms: 400,
};

test("shows a useful empty state", () => {
  render(<AttemptTimeline attempts={[]} />);
  assert.match(screen.getByText(/No delivery attempts recorded yet/).textContent || "", /worker/);
});

test("shows first-try delivery with accessible exact timestamp", () => {
  render(<AttemptTimeline attempts={[base]} />);
  assert.ok(screen.getByText("Attempt #1"));
  assert.match(screen.getByText(/HTTP 200/).textContent || "", /400 ms/);
  assert.match(screen.getByText(/Started/).getAttribute("title") || "", /UTC/);
});

test("sorts retries deterministically, preserves input, and filters statuses", () => {
  const retry: ApiAttempt = { ...base, id: "a2", attempt_number: 2, status: "interrupted", response_status: null, duration_ms: null, error_code: "lease_expired" };
  const scheduled: ApiAttempt = { ...base, id: "a0", attempt_number: 1, status: "retry_scheduled", next_retry_at: "2027-01-01T00:01:00Z" };
  const attempts = [retry, base, scheduled];
  assert.deepEqual(orderAttempts(attempts).map((a: ApiAttempt) => a.id), ["a0", "a1", "a2"]);
  assert.deepEqual(attempts.map((a) => a.id), ["a2", "a1", "a0"]);
  render(<AttemptTimeline attempts={attempts} />);
  assert.ok(screen.getByText(/lease_expired/));
  fireEvent.click(screen.getByRole("button", { name: "interrupted" }));
  assert.equal(screen.getAllByText(/Attempt #/).length, 1);
  assert.ok(screen.getByText("Attempt #2"));
});

test("copy feedback is announced politely", async () => {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: async () => {} } });
  render(<CopyButton value="event-id" label="Copy ID" />);
  fireEvent.click(screen.getByRole("button", { name: "Copy ID" }));
  await waitFor(() => assert.equal(screen.getByText("Copied").getAttribute("aria-live"), "polite"));
});
