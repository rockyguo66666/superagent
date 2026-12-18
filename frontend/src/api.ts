export type SseStatus = "connecting" | "online" | "reconnecting";

export interface SseEvent {
  type: string;
  data: unknown;
}

/**
 * Event types the backend publishes as named SSE frames. ``EventSource`` only
 * fires ``onmessage`` for frames without an ``event:`` field, so every named
 * type needs an explicit listener.
 */
const SSE_EVENT_TYPES = [
  "task.updated",
  "agent.updated",
  "task.event",
  "position.updated",
  "permission.updated",
  "project.updated",
];

function parseSSEData(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    return undefined;
  }
}

/**
 * Subscribe to the backend event stream.
 *
 * Returns an unsubscribe function that closes the underlying connection.
 */
export function subscribeEvents(
  onEvent: (event: SseEvent) => void,
  onStatus?: (status: SseStatus) => void,
): () => void {
  const source = new EventSource("/api/events");
  source.onopen = () => onStatus?.("online");
  source.onerror = () => onStatus?.("reconnecting");
  source.onmessage = (message) => {
    const parsed = parseSSEData(message.data);
    if (
      typeof parsed === "object" &&
      parsed !== null &&
      typeof (parsed as { type?: unknown }).type === "string"
    ) {
      const event = parsed as { type: string; data?: unknown };
      onEvent({ type: event.type, data: event.data });
    }
  };
  for (const type of SSE_EVENT_TYPES) {
    source.addEventListener?.(type, (message) => {
      const data = parseSSEData((message as MessageEvent).data);
      if (data !== undefined) {
        onEvent({ type, data });
      }
    });
  }
  return () => source.close();
}

export class ApiError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(message: string, code: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
  }
}

async function toApiError(response: Response): Promise<ApiError> {
  let code = "http_error";
  let message = `请求失败（HTTP ${response.status}）`;
  try {
    const body: unknown = await response.json();
    const error = (body as { error?: { code?: unknown; message?: unknown } })
      ?.error;
    if (typeof error?.code === "string") {
      code = error.code;
    }
    if (typeof error?.message === "string") {
      message = error.message;
    }
  } catch {
    // Non-JSON error bodies keep the fallback message.
  }
  return new ApiError(message, code, response.status);
}

let sessionPromise: Promise<void> | null = null;

/**
 * Fetch the session cookie once. Concurrent callers share the same promise;
 * a failed attempt clears the cache so a later call can retry.
 */
export function ensureSession(): Promise<void> {
  if (sessionPromise === null) {
    sessionPromise = (async () => {
      const response = await fetch("/session", {
        credentials: "same-origin",
      });
      if (!response.ok) {
        throw await toApiError(response);
      }
    })().catch((error: unknown) => {
      sessionPromise = null;
      throw error;
    });
  }
  return sessionPromise;
}

export async function fetchJSON<T>(
  path: string,
  init?: RequestInit,
): Promise<T> {
  await ensureSession();
  const response = await fetch(path, {
    ...init,
    credentials: "same-origin",
  });
  if (!response.ok) {
    throw await toApiError(response);
  }
  return (await response.json()) as T;
}

export async function postJSON<T>(
  path: string,
  body: unknown,
): Promise<T> {
  return fetchJSON<T>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function patchJSON<T>(
  path: string,
  body: unknown,
): Promise<T> {
  return fetchJSON<T>(path, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}
