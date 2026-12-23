// Cloudflare Worker proxy for the Daily Market Brief semantic search.
//
// Why: the Search page's semantic mode cannot call Google's Gemini API
// directly from Hong Kong browsers (HTTP 400 "User location is not
// supported"). This Worker forwards requests to Gemini so the API key
// stays server-side (never shipped to the browser).
//
// IMPORTANT — egress location still matters:
// Standard Workers run in the Cloudflare PoP NEAREST THE VISITOR. A visitor
// in Hong Kong is served by an HK PoP, so upstream fetch() to Gemini leaves
// from an HK IP and Gemini still replies HTTP 400 "User location is not
// supported". To make this proxy work you MUST ensure outbound egress
// happens in a Gemini-supported region — e.g. enable Smart Placement (or a
// placement hint in a US region) and verify a real POST /embed from HK
// returns 200 (GET /ping only proves the Worker is up and key is set), or
// route the upstream call through an egress point in a supported country.
//
// Key configuration (any ONE of these works):
//   1. Plain-text or Secret variable named GEMINI_KEY_BINDING (Settings ->
//      Variables and Secrets -> Add) — injected as a global string in this
//      service-worker format. This is what the live Worker uses today.
//   2. Secret/var named GEMINI_KEY via `env` (module format / newer runtime).
//   3. KV namespace binding named GEMINI_KEY_KV storing key "GEMINI_KEY".
//   4. Pasting the key into the GEMINI_KEY const below (not recommended).
//
// Deploy: Cloudflare dashboard -> Workers & Pages -> Worker -> Edit code ->
// paste this file -> Deploy, then test POST /embed (not just GET /ping).
//
// Endpoints (same shape as the Gemini REST API):
//   POST /embed  -> forwards to models/<EMBED_MODEL>:embedContent
//   POST /gen    -> forwards to models/<GEN_MODEL>:generateContent
//   GET  /ping   -> {"ok": true}

const EMBED_MODEL = "gemini-embedding-001";
const GEN_MODEL = "gemini-3.1-flash-lite";

// If you don't use a KV binding, paste your key here (then delete the
// binding). Keep the key secret — this Worker is public.
const GEMINI_KEY = (typeof GEMINI_KEY_BINDING !== "undefined" && GEMINI_KEY_BINDING)
  ? GEMINI_KEY_BINDING
  : "";

function json(resp, status) {
  return new Response(JSON.stringify(resp), {
    status: status || 200,
    headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": "*" }
  });
}

async function resolveKey(env) {
  if (typeof GEMINI_KEY_BINDING !== "undefined" && typeof GEMINI_KEY_BINDING === "string" && GEMINI_KEY_BINDING) {
    return GEMINI_KEY_BINDING;
  }
  if (typeof GEMINI_KEY === "string" && GEMINI_KEY) return GEMINI_KEY;
  env = env || {};
  if (typeof env.GEMINI_KEY_BINDING === "string" && env.GEMINI_KEY_BINDING) return env.GEMINI_KEY_BINDING;
  if (typeof env.GEMINI_KEY === "string" && env.GEMINI_KEY) return env.GEMINI_KEY;
  if (env.GEMINI_KEY_KV && typeof env.GEMINI_KEY_KV.get === "function") {
    return (await env.GEMINI_KEY_KV.get("GEMINI_KEY")) || "";
  }
  return "";
}

async function handle(request, env) {
  const apiKey = await resolveKey(env);
  const url = new URL(request.url);
  const path = url.pathname;

  // CORS preflight (browser fetch)
  if (request.method === "OPTIONS") {
    return new Response(null, {
      status: 204,
      headers: {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type"
      }
    });
  }

  if (request.method === "GET" && path === "/ping") {
    return json({ ok: true, keySet: !!apiKey });
  }

  if (request.method !== "POST") return json({ error: "method not allowed" }, 405);

  let body;
  try { body = await request.json(); } catch (e) { return json({ error: "bad json" }, 400); }

  let model, apiPath;
  if (path === "/embed") { model = EMBED_MODEL; apiPath = "embedContent"; }
  else if (path === "/gen") { model = GEN_MODEL; apiPath = "generateContent"; }
  else return json({ error: "unknown path" }, 404);

  if (!apiKey) return json({ error: { message: "Server API key not configured" } }, 500);

  const upstream = "https://generativelanguage.googleapis.com/v1beta/models/"
    + model + ":" + apiPath + "?key=" + encodeURIComponent(apiKey);

  try {
    const resp = await fetch(upstream, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    const data = await resp.json();
    if (!resp.ok) {
      const msg = data && data.error && data.error.message ? data.error.message : "";
      return json({ error: { message: "Upstream " + resp.status + (msg ? ": " + msg : "") } }, resp.status);
    }
    return json(data);
  } catch (e) {
    return json({ error: { message: "Proxy error: " + e.message } }, 500);
  }
}

addEventListener("fetch", (event) => {
  event.respondWith(handle(event.request, event.env || (typeof globalThis !== "undefined" ? globalThis : undefined)));
});
