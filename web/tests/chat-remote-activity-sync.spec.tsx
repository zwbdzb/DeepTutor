import { act, render, screen, waitFor } from "@testing-library/react";
import { useEffect } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import {
  ChatStateAdapterProvider,
  useChatStateAdapter,
} from "@/features/chat/ChatStateAdapter";
import { REMOTE_ACTIVITY_EVENT } from "@/lib/remote-activity";

const mocks = vi.hoisted(() => ({
  getSession: vi.fn(),
  deleteMessage: vi.fn(),
  notifySessionsChanged: vi.fn(),
  sent: [] as Array<Record<string, unknown>>,
}));

vi.mock("@/lib/session-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/session-api")>()),
  getSession: mocks.getSession,
  deleteMessage: mocks.deleteMessage,
}));

vi.mock("@/lib/session-events", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/session-events")>()),
  notifySessionsChanged: mocks.notifySessionsChanged,
}));

vi.mock("@/features/chat/transport/UnifiedTurnClient", () => ({
  UnifiedTurnClient: class {
    connected = true;
    connect() {}
    disconnect() {}
    setResumeState() {}
    rewindTo() {}
    send(message: Record<string, unknown>) {
      mocks.sent.push(message);
    }
  },
}));

const baseSession = {
  id: "session-1",
  session_id: "session-1",
  title: "Why fork?",
  created_at: 1,
  updated_at: 1,
  status: "completed" as const,
  preferences: { language: "en" },
  messages: [
    { id: 1, session_id: "session-1", role: "user" as const, content: "Why?", events: [] },
    {
      id: 2,
      session_id: "session-1",
      role: "assistant" as const,
      content: "Because both processes continue.",
      events: [],
    },
  ],
};

// What the backend holds once the phone sent its message and the relay
// bridge started the turn: the phone user row is persisted and the turn row
// is live, but this tab's WebSocket never delivered a single frame of it.
const phoneRunningSession = {
  ...baseSession,
  updated_at: Math.floor(Date.now() / 1000),
  status: "running" as const,
  active_turns: [{ turn_id: "t1", status: "running" }],
  messages: [
    ...baseSession.messages,
    {
      id: 3,
      session_id: "session-1",
      role: "user" as const,
      content: "From phone",
      events: [],
      metadata: { client_source: "phone" },
    },
  ],
};

function Harness() {
  const chat = useChatStateAdapter();

  useEffect(() => {
    void chat.loadSession("session-1");
    // The adapter owns the rest of the lifecycle.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <div>
      <output data-testid="count">{chat.state.messages.length}</output>
      <output data-testid="text">
        {chat.state.messages.map((message) => `${message.role}:${message.content}`).join("|")}
      </output>
      <output data-testid="streaming">{chat.state.isStreaming ? "yes" : "no"}</output>
    </div>
  );
}

function renderHarness() {
  return render(
    <ChatStateAdapterProvider>
      <Harness />
    </ChatStateAdapterProvider>,
  );
}

function dispatchRemoteActivity(detail: Record<string, unknown>) {
  window.dispatchEvent(new CustomEvent(REMOTE_ACTIVITY_EVENT, { detail }));
}

beforeEach(() => {
  mocks.getSession.mockReset();
  mocks.deleteMessage.mockReset();
  mocks.notifySessionsChanged.mockReset();
  mocks.sent.length = 0;
});

it("revalidates the open conversation and streams the phone's live turn", async () => {
  mocks.getSession
    .mockResolvedValueOnce(baseSession)
    .mockResolvedValue(phoneRunningSession);

  renderHarness();

  await waitFor(() => expect(screen.getByTestId("count")).toHaveTextContent("2"));
  expect(mocks.getSession).toHaveBeenCalledTimes(1);

  dispatchRemoteActivity({
    session_id: "session-1",
    turn_id: "t1",
    type: "stage_start",
    done: false,
  });

  // Any remote activity refreshes the sidebar lists even before the debounce.
  expect(mocks.notifySessionsChanged).toHaveBeenCalled();

  await waitFor(() => expect(mocks.getSession).toHaveBeenCalledTimes(2), {
    timeout: 2500,
  });
  expect(mocks.getSession.mock.calls[1][0]).toBe("session-1");

  // The refreshed snapshot carries the phone's user row and its live turn.
  await waitFor(
    () => expect(screen.getByTestId("count")).toHaveTextContent("3"),
    { timeout: 2500 },
  );
  expect(screen.getByTestId("text")).toHaveTextContent("user:From phone");
  expect(screen.getByTestId("streaming")).toHaveTextContent("yes");

  // The revalidate subscribed to the turn's event log so the answer streams
  // into this page live instead of waiting for a manual reload.
  expect(mocks.sent).toContainEqual(
    expect.objectContaining({ type: "subscribe_turn", turn_id: "t1" }),
  );
});

it("refreshes the sidebar but never reloads another conversation", async () => {
  mocks.getSession.mockResolvedValue(baseSession);

  renderHarness();
  await waitFor(() => expect(mocks.getSession).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(screen.getByTestId("count")).toHaveTextContent("2"));

  dispatchRemoteActivity({ session_id: "session-2", turn_id: "t2", type: "done", done: true });
  expect(mocks.notifySessionsChanged).toHaveBeenCalled();

  // Give the 200ms debounce and its load time to fire if it were going to.
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 450));
  });
  expect(mocks.getSession).toHaveBeenCalledTimes(1);
  expect(screen.getByTestId("count")).toHaveTextContent("2");
});

it("does not clobber a turn already streaming in this tab", async () => {
  // The first load already reports a live turn, so the local session is
  // streaming while the remote announcement for it arrives.
  mocks.getSession.mockResolvedValue(phoneRunningSession);

  renderHarness();
  await waitFor(() => expect(mocks.getSession).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(screen.getByTestId("streaming")).toHaveTextContent("yes"));

  dispatchRemoteActivity({ session_id: "session-1", turn_id: "t1", type: "stage_start" });
  expect(mocks.notifySessionsChanged).toHaveBeenCalled();

  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 450));
  });
  expect(mocks.getSession).toHaveBeenCalledTimes(1);
});

it("ignores activity that names no session after refreshing the sidebar", async () => {
  mocks.getSession.mockResolvedValue(baseSession);

  renderHarness();
  await waitFor(() => expect(mocks.getSession).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(screen.getByTestId("count")).toHaveTextContent("2"));

  dispatchRemoteActivity({});
  dispatchRemoteActivity({ session_id: "   " });
  expect(mocks.notifySessionsChanged).toHaveBeenCalledTimes(2);

  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 350));
  });
  expect(mocks.getSession).toHaveBeenCalledTimes(1);
});
