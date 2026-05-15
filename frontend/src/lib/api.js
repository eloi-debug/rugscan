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
