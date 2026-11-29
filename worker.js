/**
 * IPAWS Alert Monitoring Service - Cloudflare Worker
 * Serves the existing static dashboard and provides server-side health checks.
 */

const NWS_URL = "https://api.weather.gov/alerts/active?limit=1";
const GITHUB_URL = "https://api.github.com/rate_limit";
const FEMA_BASE = "https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest";
const REQUEST_TIMEOUT_MS = 12000;

async function checkEndpoint(url, headers = {}) {
  try {
    const response = await fetch(url, {
      method: "GET",
      headers,
      cache: "no-store",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
    // A successful HTTP response confirms that the upstream service is reachable.
    // Consume the body so the request is fully completed before returning.
    await response.arrayBuffer();
    return { online: response.ok, status: response.status };
  } catch (error) {
    return {
      online: false,
      error: error && error.name === "TimeoutError" ? "timeout" : "connection error",
    };
  }
}

async function getHealth() {
  const recentTime = new Date(Date.now() - 5 * 60 * 1000)
    .toISOString()
    .replace(/\.\d{3}Z$/, "Z");

  const [nws, github, femaEas, femaPublicWea] = await Promise.all([
    checkEndpoint(NWS_URL, {
      Accept: "application/geo+json, application/json",
      "User-Agent": "IPAWS Alert Monitoring Service (https://ipaws-alerts.alexhanson1996.workers.dev/)",
    }),
    checkEndpoint(GITHUB_URL, {
      Accept: "application/vnd.github+json",
      "User-Agent": "IPAWS-Alert-Monitoring-Service",
    }),
    checkEndpoint(`${FEMA_BASE}/eas/recent/${recentTime}`, {
      Accept: "application/json, application/xml, text/xml, */*",
    }),
    checkEndpoint(`${FEMA_BASE}/PublicWEA/recent/${recentTime}`, {
      Accept: "application/json, application/xml, text/xml, */*",
    }),
  ]);

  return {
    checkedAt: new Date().toISOString(),
    nws,
    github,
    fema: {
      online: femaEas.online && femaPublicWea.online,
      eas: femaEas,
      publicWea: femaPublicWea,
    },
  };
}

function jsonResponse(data) {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store, no-cache, must-revalidate",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === "/health" || url.pathname === "/health/") {
      if (request.method !== "GET") {
        return new Response("Method Not Allowed", {
          status: 405,
          headers: { Allow: "GET" },
        });
      }
      return jsonResponse(await getHealth());
    }

    // All non-health requests continue to use the existing static website assets.
    return env.ASSETS.fetch(request);
  },
};
