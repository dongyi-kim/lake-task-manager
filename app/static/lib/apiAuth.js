// All requests rejected by the same expired session join one silent renewal. A caller may
// stop waiting without cancelling renewal needed by another tab/view/request.
export function waitForAuth(promise, signal) {
  if (!signal) return promise;
  return new Promise((resolve, reject) => {
    const abort = () => reject(signal.reason || new DOMException("Aborted", "AbortError"));
    if (signal.aborted) { abort(); return; }
    signal.addEventListener("abort", abort, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener("abort", abort));
  });
}

export function createAuthRecovery({ probe, loginRequired, recovered, now = Date.now }) {
  let generation = 0, inFlight = null, latest = null, finishedAt = 0, notified = false, probeController = null;
  const waiting = new Set();
  return {
    get generation() { return generation; },
    authenticated() {
      generation++; latest = { ok: true }; notified = false;
      probeController?.abort(); // A verified newer login supersedes the old probe and frees its connection.
      for (const wake of waiting) wake();
    },
    requireLogin() {
      if (notified) return;
      notified = true;
      loginRequired();
    },
    recover(observedGeneration, signal) {
      if (signal?.aborted) return waitForAuth(Promise.resolve(), signal);
      if (!inFlight && latest && (observedGeneration < generation
          || (!latest.ok && now() - finishedAt < 5000))) {
        return waitForAuth(Promise.resolve(latest), signal);
      }
      if (!inFlight) {
        const started = generation;
        probeController = new AbortController();
        inFlight = Promise.resolve().then(() => probe(probeController.signal)).catch(error => ({ ok: false,
          needLogin: !!error?.needLogin, mode: error?.needLogin ? "authenticating" : "degraded" }))
          .then(result => {
            // A visible login may finish while an older silent probe is still returning.
            if (generation !== started && latest?.ok) result = latest;
            latest = result || { ok: false, mode: "degraded" };
            generation++; finishedAt = now();
            if (latest.ok) { notified = false; recovered(); }
            else if (latest.needLogin) this.requireLogin();
            return latest;
          }).finally(() => { inFlight = null; probeController = null; });
      }
      return waitForAuth(inFlight, signal);
    },
    async wait(observedGeneration, signal) {
      for (;;) {
        const result = await this.recover(observedGeneration, signal);
        if (result.ok) return result;
        const seen = generation;
        // Keep the original read/refresh accepted while a visible login or silent
        // renewal is pending. Callers cancel only their own wait, never the probe.
        let timer, wake;
        try {
          await waitForAuth(new Promise(resolve => {
            wake = resolve; waiting.add(wake);
            timer = setTimeout(resolve, Math.max(1, 5000 - (now() - finishedAt)));
          }), signal);
        } finally { clearTimeout(timer); waiting.delete(wake); }
        if (generation !== seen && latest?.ok) return latest;
        observedGeneration = generation;
      }
    },
  };
}
