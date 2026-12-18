import "@testing-library/jest-dom/vitest";
import { vi } from "vitest";

// jsdom has no EventSource. App subscribes to SSE in a later task, so provide
// an inert stub to keep component tests from crashing.
class MockEventSource {
  static instances: MockEventSource[] = [];

  url: string;
  readyState = 0;
  withCredentials = false;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(url: string | URL) {
    this.url = String(url);
    MockEventSource.instances.push(this);
  }

  addEventListener(): void {}
  removeEventListener(): void {}
  close(): void {
    this.readyState = 2;
  }
  dispatchEvent(): boolean {
    return true;
  }
}

vi.stubGlobal("EventSource", MockEventSource);
