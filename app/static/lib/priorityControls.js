import { RequestPool } from './requestPool.js';

// A slow safe status/probe/refresh response releases its reserved connection for
// explicit actions. Preempted work is queued again intact; mutations are never replayed.
export class PriorityControls {
  constructor() { this.pool = new RequestPool(1); this.status = null; this.actions = 0; }

  async run(work, signal, status = false) {
    if (!status) { this.actions++; this.status?.abort(); }
    try {
      for (;;) {
        const release = await this.pool.acquire(signal, status ? 1 : 0);
        const ctl = new AbortController();
        const abort = () => ctl.abort(signal.reason);
        signal?.addEventListener('abort', abort, { once: true });
        if (signal?.aborted) abort();
        try {
          if (status && this.actions) continue;
          if (status) this.status = ctl;
          return await work(ctl.signal);
        } catch (error) {
          if (!status || !ctl.signal.aborted || signal?.aborted) throw error;
        } finally {
          if (this.status === ctl) this.status = null;
          signal?.removeEventListener('abort', abort);
          release();
        }
      }
    } finally { if (!status) this.actions--; }
  }
}
