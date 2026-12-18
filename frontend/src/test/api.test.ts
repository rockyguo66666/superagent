import { describe, it, expect, vi, beforeEach } from "vitest";
import { subscribeEvents } from "../api";

class MockES {
  static last: MockES;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  close = vi.fn();
  constructor(public url: string) { MockES.last = this; }
}

class NamedMockES {
  static last: NamedMockES;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  close = vi.fn();
  private listeners = new Map<string, ((e: MessageEvent) => void)[]>();
  constructor(public url: string) { NamedMockES.last = this; }
  addEventListener(type: string, listener: (e: MessageEvent) => void): void {
    const existing = this.listeners.get(type) ?? [];
    existing.push(listener);
    this.listeners.set(type, existing);
  }
  emit(type: string, data: string): void {
    for (const listener of this.listeners.get(type) ?? []) {
      listener({ data } as MessageEvent);
    }
  }
}

beforeEach(() => { vi.stubGlobal("EventSource", MockES); });

describe("subscribeEvents", () => {
  it("parses SSE events, reports status, and closes", () => {
    const handler = vi.fn();
    const onStatus = vi.fn();
    const unsubscribe = subscribeEvents(handler, onStatus);
    expect(MockES.last.url).toBe("/api/events");
    MockES.last.onopen?.();
    expect(onStatus).toHaveBeenCalledWith("online");
    MockES.last.onerror?.();
    expect(onStatus).toHaveBeenCalledWith("reconnecting");
    MockES.last.onmessage?.({ data: '{"type":"task.updated","data":{"id":"t1"}}' } as MessageEvent);
    expect(handler).toHaveBeenCalledWith({ type: "task.updated", data: { id: "t1" } });
    unsubscribe();
    expect(MockES.last.close).toHaveBeenCalled();
  });

  it("dispatches named SSE frames to the handler", () => {
    vi.stubGlobal("EventSource", NamedMockES);
    const handler = vi.fn();
    subscribeEvents(handler);

    NamedMockES.last.emit("task.updated", '{"id":"t2","state":"working"}');
    expect(handler).toHaveBeenCalledWith({
      type: "task.updated",
      data: { id: "t2", state: "working" },
    });

    NamedMockES.last.emit("agent.updated", '{"id":"hermes"}');
    expect(handler).toHaveBeenCalledWith({
      type: "agent.updated",
      data: { id: "hermes" },
    });
  });
});
