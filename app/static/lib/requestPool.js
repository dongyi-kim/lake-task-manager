// Bound running browser work, retaining every request and FIFO within a priority.
// Queued callers can cancel before fetch; permits cover response body parsing.
export class RequestPool {
  constructor(capacity = 6) {
    this.capacity = capacity; this.active = 0; this.queue = [];
  }
  acquire(signal, priority = 0) {
    if (signal?.aborted) return Promise.reject(signal.reason || new DOMException('Aborted', 'AbortError'));
    if (this.active < this.capacity) { this.active++; return Promise.resolve(this.releaseOnce()); }
    return new Promise((resolve, reject) => {
      const item = { resolve, signal, priority, abort: () => {
        const index = this.queue.indexOf(item);
        if (index < 0) return;
        this.queue.splice(index, 1);
        signal.removeEventListener('abort', item.abort);
        reject(signal.reason || new DOMException('Aborted', 'AbortError'));
      } };
      const before = this.queue.findIndex(queued => queued.priority > priority);
      if (before < 0) this.queue.push(item);
      else this.queue.splice(before, 0, item);
      signal?.addEventListener('abort', item.abort, { once: true });
    });
  }
  releaseOnce() {
    let released = false;
    return () => {
      if (released) return;
      released = true;
      const item = this.queue.shift();
      if (item) {
        item.signal?.removeEventListener('abort', item.abort);
        item.resolve(this.releaseOnce());
      } else this.active--;
    };
  }
}
