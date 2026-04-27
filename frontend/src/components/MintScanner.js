import React from "react";
import { Search, ScanLine, LoaderCircle, History } from "lucide-react";
import { Input } from "./ui/input";
import { Button } from "./ui/button";
import { Badge } from "./ui/badge";
import { shortAddr } from "../lib/utils";

const BASE58_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;

const SUGGESTIONS = [
  { mint: "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", symbol: "USDC" },
  { mint: "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", symbol: "BONK" },
  { mint: "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr", symbol: "POPCAT" },
  { mint: "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", symbol: "JUP" },
];

export function MintScanner({ onScan, scanning, onOpenRecents, recent = [], compact = false }) {
  const [value, setValue] = React.useState("");
  const [error, setError] = React.useState("");

  const submit = (e) => {
    e?.preventDefault?.();
    const v = value.trim();
    if (!BASE58_RE.test(v)) {
      setError("Please enter a valid Solana mint address.");
      return;
    }
    setError("");
    onScan?.(v);
  };

  const fill = (mint) => {
    setValue(mint);
    setError("");
    onScan?.(mint);
  };

  return (
    <form onSubmit={submit} className="w-full" data-testid="mint-scanner">
      <div className="flex flex-col sm:flex-row gap-2">
        <div className="relative flex-1">
          <Search
            size={16}
            className="absolute left-3.5 top-1/2 -translate-y-1/2 text-[hsl(var(--muted))]"
          />
          <Input
            value={value}
            onChange={(e) => setValue(e.target.value)}
            placeholder="Paste a Solana token mint address…"
            spellCheck={false}
            autoCorrect="off"
            autoCapitalize="none"
            className="pl-10"
            data-testid="mint-scanner-input"
          />
        </div>
        <Button
          type="submit"
          disabled={scanning}
          size={compact ? "md" : "lg"}
          data-testid="mint-scanner-scan-button"
          className="min-w-[130px]"
        >
          {scanning ? (
            <>
              <LoaderCircle size={16} className="animate-spin" />
              Scanning
            </>
          ) : (
            <>
              <ScanLine size={16} />
              Scan
            </>
          )}
        </Button>
        {onOpenRecents ? (
          <Button
            type="button"
            variant="secondary"
            size={compact ? "md" : "lg"}
            onClick={onOpenRecents}
            data-testid="recent-scans-open-button"
            aria-label="Recent scans"
            className="sm:min-w-[120px]"
          >
            <History size={16} />
            <span className="hidden sm:inline">Recent</span>
            {recent?.length ? (
              <Badge variant="primary" className="px-1.5 py-0 text-[10px]">
                {recent.length}
              </Badge>
            ) : null}
          </Button>
        ) : null}
      </div>
      {error ? (
        <p
          className="mt-2 text-xs text-[hsl(var(--danger))]"
          data-testid="mint-scanner-error"
        >
          {error}
        </p>
      ) : null}
      {!compact ? (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <span className="text-xs text-[hsl(var(--muted))]">Try:</span>
          {SUGGESTIONS.map((s) => (
            <button
              key={s.mint}
              type="button"
              onClick={() => fill(s.mint)}
              data-testid="mint-scanner-recent-pill"
              className="text-xs font-mono px-2.5 py-1 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--bg-elev-2))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--primary))] transition-colors"
            >
              {s.symbol}
              <span className="ml-2 text-[hsl(var(--muted))]">
                {shortAddr(s.mint)}
              </span>
            </button>
          ))}
        </div>
      ) : null}
    </form>
  );
}
