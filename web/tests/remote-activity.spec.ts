import { describe, expect, it, vi } from "vitest";

import {
  REMOTE_ACTIVITY_EVENT,
  shouldFollowRemoteSession,
  subscribeRemoteActivity,
  type RemoteActivityDetail,
} from "@/lib/remote-activity";

describe("subscribeRemoteActivity", () => {
  it("delivers the dispatched detail and stops after unsubscribe", () => {
    const listener = vi.fn();
    const unsubscribe = subscribeRemoteActivity(listener);

    const detail: RemoteActivityDetail = {
      session_id: "session-1",
      turn_id: "turn-1",
      type: "stage_start",
      done: false,
    };
    window.dispatchEvent(new CustomEvent(REMOTE_ACTIVITY_EVENT, { detail }));

    expect(listener).toHaveBeenCalledTimes(1);
    expect(listener).toHaveBeenCalledWith(detail);

    unsubscribe();
    window.dispatchEvent(new CustomEvent(REMOTE_ACTIVITY_EVENT, { detail }));
    expect(listener).toHaveBeenCalledTimes(1);
  });

  it("passes an empty object for missing or malformed detail", () => {
    const listener = vi.fn();
    const unsubscribe = subscribeRemoteActivity(listener);
    try {
      const malformed: unknown[] = [
        undefined,
        null,
        "session-1",
        42,
        ["session-1"],
        new Date(0),
      ];
      for (const detail of malformed) {
        window.dispatchEvent(new CustomEvent(REMOTE_ACTIVITY_EVENT, { detail }));
      }
      expect(listener).toHaveBeenCalledTimes(malformed.length);
      for (const call of listener.mock.calls) {
        expect(call[0]).toEqual({});
      }
    } finally {
      unsubscribe();
    }
  });

  it("is a no-op without a window", () => {
    const original = globalThis.window;
    // Simulate the server render: no window at all.
    vi.stubGlobal("window", undefined);
    try {
      const listener = vi.fn();
      const unsubscribe = subscribeRemoteActivity(listener);
      expect(typeof unsubscribe).toBe("function");
      expect(() => unsubscribe()).not.toThrow();
      expect(listener).not.toHaveBeenCalled();
    } finally {
      vi.stubGlobal("window", original);
    }
  });
});

describe("shouldFollowRemoteSession", () => {
  it("follows only an untouched new-chat draft", () => {
    expect(
      shouldFollowRemoteSession({
        sessionIdParam: null,
        sessionId: null,
        messageCount: 0,
      }),
    ).toBe(true);
    expect(shouldFollowRemoteSession({ messageCount: 0 })).toBe(true);
  });

  it("never follows a route, bound session or non-empty draft", () => {
    expect(
      shouldFollowRemoteSession({
        sessionIdParam: "session-open",
        sessionId: null,
        messageCount: 0,
      }),
    ).toBe(false);
    expect(
      shouldFollowRemoteSession({
        sessionIdParam: null,
        sessionId: "session-bound",
        messageCount: 0,
      }),
    ).toBe(false);
    expect(
      shouldFollowRemoteSession({
        sessionIdParam: null,
        sessionId: null,
        messageCount: 1,
      }),
    ).toBe(false);
  });
});
