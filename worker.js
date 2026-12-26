
const NWS_URL = "https://api.weather.gov/alerts/active";
const GITHUB_URL = "https://api.github.com/rate_limit";

const FEMA_EAS_URL =
  "https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest/eas/recent/";

const FEMA_WEA_URL =
  "https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest/PublicWEA/recent/";

const NWS_HEADERS = {
  "Accept": "application/geo+json, application/json",
  "User-Agent":
    "IPAWS-Alert-Dashboard/1.0 (https://github.com/alexhanson96/ipaws-public-alert-dashboard)"
};

async function checkService(url, options = {}) {
  try {
    const response = await fetch(url, {
      ...options,
      signal: AbortSignal.timeout(15000)
    });

    const body = await response.text();

    if (!response.ok) {
      return {
        online: false,
        status: response.status,
        error: body.slice(0, 1000)
      };
    }

    return {
      online: true,
      status: response.status
    };
  } catch (error) {
    return {
      online: false,
      status: 0,
      error: error.message || String(error)
    };
  }
}

async function getHealth() {
  const timestamp = new Date(Date.now() - 5 * 60 * 1000)
    .toISOString()
    .replace(/\.\d{3}Z$/, "Z");

  const [nws, github, eas, publicWea] = await Promise.all([
    checkService(NWS_URL, {
      headers: NWS_HEADERS
    }),

    checkService(GITHUB_URL, {
      headers: {
        "Accept": "application/vnd.github+json",
        "User-Agent":
          "IPAWS-Alert-Dashboard/1.0 (https://github.com/alexhanson96/ipaws-public-alert-dashboard)"
      }
    }),

    checkService(FEMA_EAS_URL + timestamp),

    checkService(FEMA_WEA_URL + timestamp)
  ]);

  return {
    checkedAt: new Date().toISOString(),
    nws,
    github,
    fema: {
      online: eas.online && publicWea.online,
      eas,
      publicWea
    }
  };
}

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data, null, 2), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type"
    }
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, OPTIONS",
          "Access-Control-Allow-Headers": "Content-Type"
        }
      });
    }


    // Public, read-only proxy for the Minnesota DOT WZDx feed.
    if (url.pathname === "/api/mndot-wzdx") {
      try {
        const upstream = await fetch("https://mn.carsprogram.org/carsapi_v1/api/wzdx", {
          headers: { "Accept": "application/geo+json, application/json" },
          signal: AbortSignal.timeout(12000)
        });
        const body = await upstream.text();
        return new Response(body, {
          status: upstream.status,
          headers: {
            "Content-Type": upstream.headers.get("Content-Type") || "application/geo+json; charset=utf-8",
            "Cache-Control": "public, max-age=60",
            "Access-Control-Allow-Origin": "*"
          }
        });
      } catch (error) {
        return jsonResponse({ error: error.message || String(error) }, 502);
      }
    }

    // Public, read-only proxy for FAA airport events.
    if (url.pathname === "/api/faa-airports") {
      try {
        const upstream = await fetch("https://nasstatus.faa.gov/api/airport-events", {
          headers: { "Accept": "application/json" },
          signal: AbortSignal.timeout(12000)
        });
        const body = await upstream.text();
        return new Response(body, {
          status: upstream.status,
          headers: {
            "Content-Type": upstream.headers.get("Content-Type") || "application/json; charset=utf-8",
            "Cache-Control": "public, max-age=60",
            "Access-Control-Allow-Origin": "*"
          }
        });
      } catch (error) {
        return jsonResponse({ error: error.message || String(error) }, 502);
      }
    }

    if (url.pathname === "/health") {
      if (request.method !== "GET") {
        return jsonResponse(
          { error: "Method not allowed" },
          405
        );
      }

      const health = await getHealth();
      return jsonResponse(health);
    }

    if (env.ASSETS) {
      // Serve the Minnesota dashboard on its own hostname.
      // The national hostname continues to use the root index.html.
      if (url.hostname.toLowerCase() === "mn.ipawsalerts.app" &&
          url.pathname === "/") {
        const mnUrl = new URL(request.url);
        mnUrl.pathname = "/mn/index.html";
        return env.ASSETS.fetch(new Request(mnUrl.toString(), request));
      }

      return env.ASSETS.fetch(request);
    }

    return new Response("Static assets binding is unavailable.", {
      status: 500
    });
  }
};
