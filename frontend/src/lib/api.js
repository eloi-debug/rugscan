import axios from "axios";

const BASE = process.env.REACT_APP_BACKEND_URL || "";

export const api = axios.create({
  baseURL: `${BASE}/api`,
  timeout: 60000,
  headers: { "Content-Type": "application/json" },
});

export async function scanMint(mintAddress) {
  const { data } = await api.post("/scan", { mint_address: mintAddress });
  return data;
}

export async function fetchBundles(mintAddress) {
  const { data } = await api.get(`/bundles/${mintAddress}`);
  return data;
}

export async function health() {
  const { data } = await api.get("/health");
  return data;
}

// ---------------------------------------------------------------------------
// Liquidity Bleed Monitor
// ---------------------------------------------------------------------------

export async function fetchWatchlist() {
  const { data } = await api.get("/watchlist");
  return data; // { tokens: [...], count }
}

export async function addToWatchlist(mintAddress, trackFib = false) {
  const { data } = await api.post("/watchlist", {
    mint_address: mintAddress,
    track_fib: trackFib,
  });
  return data; // { token: {...} }
}

export async function patchWatchlist(mintAddress, trackFib) {
  const { data } = await api.patch(`/watchlist/${mintAddress}`, {
    track_fib: trackFib,
  });
  return data; // { token: {...} }
}

export async function removeFromWatchlist(mintAddress) {
  const { data } = await api.delete(`/watchlist/${mintAddress}`);
  return data; // { ok: true, mint }
}

// ---------------------------------------------------------------------------
// Watchlist alerts (mute / snooze / log)
// ---------------------------------------------------------------------------

export async function snoozeAlerts(mintAddress, hours = 1) {
  const { data } = await api.post("/alerts/snooze", {
    mint: mintAddress,
    hours,
  });
  return data; // { ok: true, snoozed_until }
}

export async function muteAlerts(mintAddress, muted) {
  const { data } = await api.post("/alerts/mute", {
    mint: mintAddress,
    muted,
  });
  return data; // { ok: true, muted }
}

export async function fetchAlertLog(limit = 50, mint = null) {
  const params = { limit };
  if (mint) params.mint = mint;
  const { data } = await api.get("/alerts/log", { params });
  return data; // { alerts: [...], count }
}
