// sse.js - a thin layer over EventSource (Server-Sent Events).
//
// SSE is a long-lived HTTP response in which the server writes text messages:
//     id: 42 / event: test / data: {...}
// The browser parses them and fires one DOM event per message. If the
// connection drops, EventSource reconnects by itself and sends the last id it
// saw (Last-Event-ID), so the server can replay what was missed.
//
// openStream({submission, since, types}, {test: fn, submission: fn, ...}, onState)
// If the server refuses the stream (too many open), it tries again by itself
// a few seconds later, from the last event it saw.
//
// returns {close()}. onState receives "connecting" | "open" | "reconnecting" | "closed".

const EVENT_TYPES = ["hello", "snapshot", "submission", "test", "judge", "worker", "queue", "end"];

export function openStream(params = {}, handlers = {}, onState = () => {}) {
  const query = new URLSearchParams();
  if (params.submission != null) query.set("submission", params.submission);
  if (params.since != null) query.set("since", params.since);
  if (params.types) query.set("types", params.types.join(","));
  if (params.scope) query.set("scope", params.scope);

  let closed = false;
  let source = null;
  let lastId = params.since != null ? String(params.since) : null;
  let retryTimer = null;
  let failures = 0;

  function connect() {
    // After a manual reopen, continue from the last event we saw.
    const q = new URLSearchParams(query);
    if (lastId != null) q.set("since", lastId);
    source = new EventSource(`/api/stream${q.toString() ? `?${q}` : ""}`, { withCredentials: true });

    source.addEventListener("open", () => { failures = 0; onState("open"); });
    source.addEventListener("error", () => {
      if (closed) return;
      if (source.readyState !== EventSource.CLOSED) {
        onState("reconnecting");   // the browser is retrying on its own
        return;
      }
      // The browser gave up: the server refused the stream (too many open,
      // 429/503) or answered with an error. Try again later by ourselves,
      // waiting longer each time (5 s, 10 s ... 60 s, plus a random part so a
      // whole class does not come back at the same moment).
      source.close();
      failures += 1;
      const delay = Math.min(60000, 5000 * 2 ** Math.min(failures - 1, 4)) * (0.75 + Math.random() / 2);
      onState("reconnecting");
      retryTimer = setTimeout(() => { if (!closed) connect(); }, delay);
    });

    for (const type of EVENT_TYPES) {
      source.addEventListener(type, (message) => {
        if (message.lastEventId) lastId = message.lastEventId;
        let data = null;
        try {
          data = JSON.parse(message.data);
        } catch {
          return;
        }
        if (type === "end") {
          // The server finished this stream. Close it, or EventSource would
          // reconnect and start a new one.
          closed = true;
          source.close();
          onState("closed");
        }
        if (handlers[type]) handlers[type](data, message.lastEventId);
      });
    }
  }

  connect();
  onState("connecting");

  return {
    close() {
      closed = true;
      clearTimeout(retryTimer);
      source.close();
    },
  };
}
