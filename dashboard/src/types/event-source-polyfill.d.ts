declare module "event-source-polyfill" {
  export interface EventSourcePolyfillInit {
    headers?: Record<string, string>;
    heartbeatTimeout?: number;
    withCredentials?: boolean;
  }

  export class EventSourcePolyfill {
    constructor(url: string, init?: EventSourcePolyfillInit);
    onopen: ((ev: Event) => void) | null;
    onmessage: ((ev: MessageEvent) => void) | null;
    onerror: ((ev: Event & { status?: number }) => void) | null;
    close(): void;
  }
}
