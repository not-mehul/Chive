// The bridge's HTTP API. Every request is same-origin JSON — the server
// refuses state-changing requests that aren't (its cross-site guard).

/** `fetch`, with something useful to say when no answer comes. */
async function ask(path, opts) {
  try {
    return await fetch(path, opts);
  } catch (err) {
    if (err.name === "AbortError") throw err;
    throw new Error("Chive didn't answer. Check that it is still running, and that no ad blocker is stopping this page.");
  }
}

/** POST (or any method) a JSON body; resolves to the parsed JSON response.
 *  With `opts.signal`, never resolves once that has been aborted. */
export async function api(path, opts = {}) {
  const resp = await ask(path, {
    ...opts,
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
  });
  const data = await resp.json().catch(() => ({}));
  if (opts.signal) opts.signal.throwIfAborted();
  if (!resp.ok) throw new Error((data && data.error) || `request failed (${resp.status})`);
  return data;
}

export const post = (path, body = {}, opts = {}) => api(path, { ...opts, method: "POST", body: JSON.stringify(body) });

/** GET JSON, trying once more if no answer comes. */
export async function getJSON(path) {
  let resp;
  try {
    resp = await ask(path, { cache: "no-store" });
  } catch (e) {
    await new Promise((r) => setTimeout(r, 400));
    resp = await ask(path, { cache: "no-store" });
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error((data && data.error) || `server returned HTTP ${resp.status}`);
  return data;
}
