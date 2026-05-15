import React from "react";
import { motion, AnimatePresence } from "framer-motion";
import {
  Droplet, Activity, Skull, AlertTriangle, Eye,
  Plus, Trash2, BellRing, BellOff, ExternalLink, Loader2,
} from "lucide-react";
import { toast } from "sonner";
import { Card, CardContent } from "./ui/card";
import { Badge } from "./ui/badge";
import { Input } from "./ui/input";
import { Button } from "./ui/button";
import {
  fetchWatchlist,
  addToWatchlist,
  removeFromWatchlist,
} from "../lib/api";

// Poll the backend every 15s while the tab is visible. The backend itself
// polls DexScreener at age-tiered intervals; this is just how often the UI
// pulls aggregated state.
const REFRESH_MS = 15_000;

// Solana mint address shape (Base58, 32-44 chars).
const SOL_MINT_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;

const TIER_META = {
  safe: {
    label: "Stable",
    variant: "success",
    icon: Droplet,
    badge: "🟢",
    rank: 0,
  },
  watch: {
    label: "Watch",
    variant: "warning",
    icon: Eye,
    badge: "🟡",
    rank: 1,
  },
  bleeding: {
    label: "Bleeding",
    variant: "warning",
    icon: Activity,
    badge: "🟠",
    rank: 2,
  },
  critical: {
    label: "Critical",
    variant: "danger",
    icon: AlertTriangle,
    badge: "🔴",
    rank: 3,
  },
  dead: {
    label: "Dead",
    variant: "danger",
    icon: Skull,
    badge: "⚫",
    rank: 4,
  },
};

function tierMeta(tier) {
  return TIER_META[tier] || TIER_META.safe;
}

function fmtUsd(n) {
  if (n == null || isNaN(n)) return "—";
  if (n >= 1_000_000) return `$${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `$${(n / 1_000).toFixed(1)}k`;
  return `$${n.toFixed(0)}`;
}

function fmtPct(n) {
  if (n == null || isNaN(n)) return "—";
  const sign = n > 0 ? "+" : "";
  return `${sign}${n.toFixed(1)}%`;
}

function fmtAge(seconds) {
  if (seconds == null || isNaN(seconds)) return "—";
  if (seconds < 60) return `${Math.floor(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

function shortMint(mint) {
  if (!mint) return "";
  if (mint.length <= 10) return mint;
  return `${mint.slice(0, 4)}…${mint.slice(-4)}`;
}

/**
 * Tiny inline-SVG sparkline. Pure presentation, no deps.
 * `history` is an array of {ts, liq}.
 */
function Sparkline({ history, tier }) {
  if (!history || history.length < 2) {
    return (
      <div className="h-8 text-[10px] text-[hsl(var(--muted))] flex items-center">
        gathering data…
      </div>
    );
  }
  const vals = history.map((h) => h.liq);
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const range = Math.max(max - min, 1);
  const W = 120;
  const H = 32;
  const stepX = W / (vals.length - 1);
  const pts = vals
    .map((v, i) => {
      const x = i * stepX;
      const y = H - ((v - min) / range) * H;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  const stroke =
    tier === "critical" || tier === "dead"
      ? "hsl(var(--danger))"
      : tier === "bleeding" || tier === "watch"
      ? "hsl(var(--warning))"
      : "hsl(var(--success))";

  return (
    <svg width={W} height={H} className="block" aria-hidden="true">
      <polyline
        fill="none"
        stroke={stroke}
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
        points={pts}
      />
    </svg>
  );
}

function WatchlistRow({ token, onRemove }) {
  const meta = tierMeta(token.tier);
  const TierIcon = meta.icon;
  const liq = token.liquidity || {};
  const dexUrl = token.pair_address
    ? `https://dexscreener.com/solana/${token.pair_address}`
    : `https://dexscreener.com/solana/${token.mint}`;

  return (
    <motion.div
      layout
      initial={{ opacity: 0, y: 6 }}
      animate={{ opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: -6 }}
      transition={{ duration: 0.25 }}
      className="grid grid-cols-12 gap-3 items-center px-3 py-3 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--bg-elev-2))]"
      data-testid={`watchlist-row-${token.mint}`}
    >
      {/* Token identity */}
      <div className="col-span-12 sm:col-span-3 flex items-center gap-2 min-w-0">
        <Badge variant={meta.variant} className="shrink-0">
          <TierIcon size={11} className="mr-1" />
          {meta.label}
        </Badge>
        <div className="min-w-0">
          <div className="text-sm font-medium truncate">
            {token.symbol || "?"}{" "}
            <span className="text-[hsl(var(--muted))] font-normal">
              {token.name ? `· ${token.name}` : ""}
            </span>
          </div>
          <div className="text-[11px] text-[hsl(var(--muted))] font-mono">
            {shortMint(token.mint)}
          </div>
        </div>
      </div>

      {/* Liquidity numbers */}
      <div className="col-span-6 sm:col-span-3 text-sm">
        <div className="font-mono">{fmtUsd(liq.current_usd)}</div>
        <div className="text-[11px] text-[hsl(var(--muted))]">
          base {fmtUsd(liq.baseline_usd)} · peak {fmtUsd(liq.peak_usd)}
        </div>
      </div>

      {/* Deltas */}
      <div className="col-span-6 sm:col-span-2 text-xs space-y-0.5">
        <div>
          <span className="text-[hsl(var(--muted))]">tick </span>
          <DeltaText pct={liq.delta_from_prev_pct} />
        </div>
        <div>
          <span className="text-[hsl(var(--muted))]">base </span>
          <DeltaText pct={liq.delta_from_baseline_pct} />
        </div>
        <div>
          <span className="text-[hsl(var(--muted))]">peak </span>
          <DeltaText pct={liq.delta_from_peak_pct} />
        </div>
      </div>

      {/* Sparkline */}
      <div className="col-span-8 sm:col-span-2">
        <Sparkline history={token.history} tier={token.tier} />
        <div className="text-[10px] text-[hsl(var(--muted))] mt-0.5">
          age {fmtAge(token.age_seconds)}
        </div>
      </div>

      {/* Actions */}
      <div className="col-span-4 sm:col-span-2 flex items-center justify-end gap-1.5">
        <a
          href={dexUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex items-center justify-center h-7 w-7 rounded-md border border-[hsl(var(--border))] hover:bg-[hsl(var(--bg-elev-3))]"
          title="Open on DexScreener"
          aria-label="Open on DexScreener"
        >
          <ExternalLink size={13} />
        </a>
        <button
          type="button"
          onClick={() => onRemove(token.mint)}
          className="inline-flex items-center justify-center h-7 w-7 rounded-md border border-[hsl(var(--border))] hover:bg-[hsl(var(--danger)/0.1)] hover:text-[hsl(var(--danger))] hover:border-[hsl(var(--danger)/0.4)]"
          title="Stop watching"
          aria-label="Stop watching"
          data-testid={`watchlist-remove-${token.mint}`}
        >
          <Trash2 size={13} />
        </button>
      </div>

      {/* Reason (full width) */}
      {token.reason ? (
        <div className="col-span-12 text-[11px] text-[hsl(var(--muted))] -mt-1">
          {token.reason}
        </div>
      ) : null}
    </motion.div>
  );
}

function DeltaText({ pct }) {
  if (pct == null) return <span className="text-[hsl(var(--muted))]">—</span>;
  const cls =
    pct <= -10
      ? "text-[hsl(var(--danger))]"
      : pct < 0
      ? "text-[hsl(var(--warning))]"
      : "text-[hsl(var(--success))]";
  return <span className={`font-mono ${cls}`}>{fmtPct(pct)}</span>;
}

/**
 * Request OS notification permission lazily. Returns the resulting permission
 * string, or 'unsupported' if the browser has no Notification API.
 */
async function requestNotifPermission() {
  if (typeof window === "undefined" || !("Notification" in window)) {
    return "unsupported";
  }
  if (Notification.permission === "granted") return "granted";
  if (Notification.permission === "denied") return "denied";
  try {
    return await Notification.requestPermission();
  } catch {
    return "denied";
  }
}

/**
 * Fire a browser notification only on critical/dead transitions.
 * Deduped via `firedKeysRef`: the same mint+tier-change pair only ever
 * notifies once.
 */
function maybeNotify(token, prevTier, firedKeysRef) {
  if (typeof window === "undefined" || !("Notification" in window)) return;
  if (Notification.permission !== "granted") return;
  const tier = token.tier;
  if (tier !== "critical" && tier !== "dead") return;
  if (prevTier === tier) return; // only on transitions into this tier
  const key = `${token.mint}:${tier}:${Math.floor(
    (token.last_tier_change_at || 0) * 1000
  )}`;
  if (firedKeysRef.current.has(key)) return;
  firedKeysRef.current.add(key);

  const meta = tierMeta(tier);
  const title = `${meta.badge} ${token.symbol || shortMint(token.mint)} — ${meta.label}`;
  const body =
    token.reason ||
    `Liquidity now ${fmtUsd(
      (token.liquidity || {}).current_usd
    )} · ${fmtPct((token.liquidity || {}).delta_from_baseline_pct)} from baseline`;
  try {
    const n = new Notification(title, {
      body,
      tag: `liquidity-bleed:${token.mint}`,
      renotify: true,
    });
    // Clicking the notification focuses the tab.
    n.onclick = () => {
      window.focus();
      n.close();
    };
  } catch {
    // Browsers occasionally throw if too many notifs queued. Silent ignore.
  }
}

export function LiquidityBleedDashboard() {
  const [tokens, setTokens] = React.useState([]);
  const [loading, setLoading] = React.useState(false);
  const [adding, setAdding] = React.useState(false);
  const [mintInput, setMintInput] = React.useState("");
  const [notifPermission, setNotifPermission] = React.useState(
    typeof window !== "undefined" && "Notification" in window
      ? Notification.permission
      : "unsupported"
  );
  const prevTiersRef = React.useRef(new Map()); // mint -> last tier seen
  const firedKeysRef = React.useRef(new Set());
  const visibleRef = React.useRef(true);

  // Track tab visibility so we only poll when the user can actually see it.
  React.useEffect(() => {
    const onVis = () => {
      visibleRef.current = !document.hidden;
    };
    document.addEventListener("visibilitychange", onVis);
    onVis();
    return () => document.removeEventListener("visibilitychange", onVis);
  }, []);

  const refresh = React.useCallback(async () => {
    try {
      const data = await fetchWatchlist();
      const list = Array.isArray(data?.tokens) ? data.tokens : [];
      // Detect tier transitions for browser notifications.
      for (const tok of list) {
        const prev = prevTiersRef.current.get(tok.mint);
        maybeNotify(tok, prev, firedKeysRef);
        prevTiersRef.current.set(tok.mint, tok.tier);
      }
      // Drop tracking for tokens that were removed.
      const stillPresent = new Set(list.map((t) => t.mint));
      for (const mint of Array.from(prevTiersRef.current.keys())) {
        if (!stillPresent.has(mint)) prevTiersRef.current.delete(mint);
      }
      // Sort by tier severity desc, then by drawdown desc so the worst
      // offenders bubble to the top.
      list.sort((a, b) => {
        const sa = tierMeta(a.tier).rank;
        const sb = tierMeta(b.tier).rank;
        if (sb !== sa) return sb - sa;
        const da = (a.liquidity || {}).delta_from_baseline_pct ?? 0;
        const db = (b.liquidity || {}).delta_from_baseline_pct ?? 0;
        return da - db;
      });
      setTokens(list);
    } catch (err) {
      // Swallow polling errors silently — toast on first failure only.
      console.warn("[watchlist] refresh failed", err);
    }
  }, []);

  // Initial load + polling loop.
  React.useEffect(() => {
    let cancelled = false;
    setLoading(true);
    (async () => {
      await refresh();
      if (!cancelled) setLoading(false);
    })();
    const id = setInterval(() => {
      if (visibleRef.current) refresh();
    }, REFRESH_MS);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [refresh]);

  const handleAdd = async (e) => {
    e?.preventDefault?.();
    const mint = mintInput.trim();
    if (!mint) return;
    if (!SOL_MINT_RE.test(mint)) {
      toast.error("Invalid mint", {
        description: "Paste a Solana mint address (Base58, 32–44 chars).",
      });
      return;
    }
    setAdding(true);
    try {
      const { token } = await addToWatchlist(mint);
      toast.success(`Watching ${token?.symbol || shortMint(mint)}`, {
        description: `Baseline ${fmtUsd(token?.liquidity?.baseline_usd)} liquidity captured.`,
      });
      setMintInput("");
      await refresh();
    } catch (err) {
      const msg =
        err?.response?.data?.detail ||
        err?.message ||
        "Failed to add to watchlist.";
      toast.error("Could not add", { description: String(msg) });
    } finally {
      setAdding(false);
    }
  };

  const handleRemove = async (mint) => {
    try {
      await removeFromWatchlist(mint);
      prevTiersRef.current.delete(mint);
      toast.success("Stopped watching");
      await refresh();
    } catch (err) {
      toast.error("Remove failed", {
        description: String(err?.response?.data?.detail || err?.message || ""),
      });
    }
  };

  const handleNotifToggle = async () => {
    const result = await requestNotifPermission();
    setNotifPermission(result);
    if (result === "granted") {
      toast.success("Browser notifications enabled", {
        description: "You'll be pinged on Critical and Dead transitions.",
      });
    } else if (result === "denied") {
      toast.error("Notifications blocked", {
        description: "Allow notifications in your browser site settings.",
      });
    } else if (result === "unsupported") {
      toast.error("Not supported", {
        description: "This browser doesn't support web notifications.",
      });
    }
  };

  const tierCounts = React.useMemo(() => {
    const c = { critical: 0, dead: 0, bleeding: 0, watch: 0, safe: 0 };
    for (const t of tokens) c[t.tier] = (c[t.tier] || 0) + 1;
    return c;
  }, [tokens]);

  return (
    <Card className="p-4 sm:p-5" data-testid="liquidity-bleed-dashboard">
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 mb-3">
        <div className="flex items-center gap-2">
          <span className="inline-flex h-7 w-7 items-center justify-center rounded-md bg-[hsl(var(--danger)/0.12)] border border-[hsl(var(--danger)/0.35)]">
            <Droplet size={14} className="text-[hsl(var(--danger))]" />
          </span>
          <div>
            <h2 className="text-sm font-semibold">Liquidity Bleed Monitor</h2>
            <p className="text-[11px] text-[hsl(var(--muted))]">
              Tracks liquidity drawdown on watched pairs. Browser-only — no
              Telegram spam.
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {tokens.length > 0 ? (
            <div className="flex gap-1.5 flex-wrap">
              {tierCounts.critical ? (
                <Badge variant="danger">🔴 {tierCounts.critical}</Badge>
              ) : null}
              {tierCounts.dead ? (
                <Badge variant="danger">⚫ {tierCounts.dead}</Badge>
              ) : null}
              {tierCounts.bleeding ? (
                <Badge variant="warning">🟠 {tierCounts.bleeding}</Badge>
              ) : null}
              {tierCounts.watch ? (
                <Badge variant="warning">🟡 {tierCounts.watch}</Badge>
              ) : null}
              {tierCounts.safe ? (
                <Badge variant="success">🟢 {tierCounts.safe}</Badge>
              ) : null}
            </div>
          ) : null}
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={handleNotifToggle}
            className="gap-1.5"
            data-testid="watchlist-notif-toggle"
          >
            {notifPermission === "granted" ? (
              <>
                <BellRing size={13} /> Notifications on
              </>
            ) : (
              <>
                <BellOff size={13} /> Enable alerts
              </>
            )}
          </Button>
        </div>
      </div>

      <CardContent className="p-0">
        <form
          onSubmit={handleAdd}
          className="flex flex-col sm:flex-row gap-2 mb-4"
        >
          <Input
            value={mintInput}
            onChange={(e) => setMintInput(e.target.value)}
            placeholder="Paste a Solana mint address to watch…"
            className="font-mono text-xs"
            data-testid="watchlist-mint-input"
            disabled={adding}
          />
          <Button
            type="submit"
            disabled={adding || !mintInput.trim()}
            className="gap-1.5"
            data-testid="watchlist-add-button"
          >
            {adding ? (
              <Loader2 size={13} className="animate-spin" />
            ) : (
              <Plus size={13} />
            )}
            Watch
          </Button>
        </form>

        {loading && tokens.length === 0 ? (
          <div className="text-xs text-[hsl(var(--muted))] py-6 text-center">
            Loading watchlist…
          </div>
        ) : tokens.length === 0 ? (
          <div className="text-xs text-[hsl(var(--muted))] py-6 text-center border border-dashed border-[hsl(var(--border))] rounded-md">
            No tokens being watched. Paste a mint above to start monitoring its
            liquidity for sudden drops.
          </div>
        ) : (
          <div className="space-y-2">
            <AnimatePresence initial={false}>
              {tokens.map((t) => (
                <WatchlistRow
                  key={t.mint}
                  token={t}
                  onRemove={handleRemove}
                />
              ))}
            </AnimatePresence>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export default LiquidityBleedDashboard;
