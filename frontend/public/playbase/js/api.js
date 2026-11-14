// Backend API connection for the Playbase frontend.
// Base URL can be overridden with window.PLAYBASE_API_BASE before this script loads.

window.PLAYBASE_API_BASE = window.PLAYBASE_API_BASE || "http://localhost:8000/api";

async function playbaseApiFetch(path, options = {}) {
  const query = options.params
    ? `?${new URLSearchParams(options.params).toString()}`
    : "";
  const response = await fetch(`${window.PLAYBASE_API_BASE}${path}${query}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    credentials: "include",
  });

  if (!response.ok) {
    let detail = `Request failed with status ${response.status}`;
    try {
      const body = await response.json();
      detail = body.detail || detail;
    } catch (error) {
      // Keep the default message if the error response isn't JSON.
    }
    throw new Error(detail);
  }

  if (response.status === 204) return null;
  return response.json();
}

window.PlaybaseAPI = {
  baseUrl: window.PLAYBASE_API_BASE,
  get: (path, options) => playbaseApiFetch(path, options),
  getGames: (params) => playbaseApiFetch("/games", { params }),
  getGame: (appid) => playbaseApiFetch(`/games/${appid}`),
  getGenres: () => playbaseApiFetch("/genres"),
  getCategories: () => playbaseApiFetch("/categories"),
  getCompanies: (params) => playbaseApiFetch("/companies", { params }),
  getSalesChart: (period) =>
    playbaseApiFetch(`/sales-charts?period=${encodeURIComponent(period)}`),
};
