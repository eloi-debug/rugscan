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
