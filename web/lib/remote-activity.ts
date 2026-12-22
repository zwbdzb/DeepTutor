"use client";

// Page-side half of the desktop shell's phone → PC relay bridge.
//
// The shell's relay bridge executes phone-driven turns against the backend on
// this page's behalf: a message sent from the phone never travels through
// this tab's own WebSocket, so the reducer here never sees its frames and the
// sidebar lists never hear about the session it touched. To keep the PC UI in
// step, the shell dispatches a window CustomEvent whenever such a turn starts,
// reaches done, emits session_meta or fails terminally — and whenever the
// phone sends start_turn / message for an existing session. Consumers
// (ChatStateAdapter, ChatWorkspace) subscribe here to refresh session lists
// and revalidate the conversation currently on screen.

export const REMOTE_ACTIVITY_EVENT = "thinkbuddy:remote-activity";

export interface RemoteActivityDetail {
  session_id?: string;
  turn_id?: string;
  type?: string;
  done?: boolean;
}

/** Only an object literal (or null-prototype record) counts as a detail. */
function asRemoteActivityDetail(raw: unknown): RemoteActivityDetail {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const proto = Object.getPrototypeOf(raw);
  if (proto !== Object.prototype && proto !== null) return {};
  return raw as RemoteActivityDetail;
}

/**
 * Listen for phone-driven activity relayed by the desktop shell.
 *
 * Returns an unsubscribe function; on the server (no ``window``) it is a
 * no-op. A malformed detail is delivered as ``{}`` so listeners can still
 * treat it as a generic "something changed" nudge.
 */
export function subscribeRemoteActivity(
  listener: (detail: RemoteActivityDetail) => void,
): () => void {
  if (typeof window === "undefined") return () => {};
  const handler = (event: Event) => {
    listener(
      asRemoteActivityDetail((event as CustomEvent<RemoteActivityDetail>).detail),
    );
  };
  window.addEventListener(REMOTE_ACTIVITY_EVENT, handler);
  return () => window.removeEventListener(REMOTE_ACTIVITY_EVENT, handler);
}

/**
 * Whether the chat page should follow a phone-created conversation by
 * navigating to it. Only an untouched new-chat draft — no session in the
 * route, no session bound to the draft, nothing typed or sent yet — follows;
 * an already-open conversation is never hijacked.
 */
export function shouldFollowRemoteSession(snapshot: {
  sessionIdParam?: string | null;
  sessionId?: string | null;
  messageCount: number;
}): boolean {
  return (
    !snapshot.sessionIdParam &&
    !snapshot.sessionId &&
    snapshot.messageCount === 0
  );
}
