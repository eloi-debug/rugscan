import React from "react";
import { Trash2, History } from "lucide-react";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetBody,
} from "./ui/sheet";
import { Button } from "./ui/button";
import { Badge } from "./ui/badge";
import { shortAddr, timeAgo } from "../lib/utils";
import { cn } from "../lib/utils";

function labelVariant(label) {
  if (label === "Good") return "success";
  if (label === "Warning") return "warning";
  if (label === "Danger") return "danger";
  return "muted";
}

export function RecentScansDrawer({ open, onOpenChange, items, onPick, onClear }) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent>
        <SheetHeader>
          <div className="flex items-center justify-between gap-2">
            <SheetTitle className="flex items-center gap-2">
              <History size={16} /> Recent Scans
            </SheetTitle>
            <Button
              variant="ghost"
              size="sm"
              onClick={onClear}
              data-testid="recent-scans-clear-button"
              disabled={!items?.length}
              className="text-[hsl(var(--muted))]"
            >
              <Trash2 size={14} /> Clear
            </Button>
          </div>
          <p className="mt-1 text-xs text-[hsl(var(--muted))]">
            Up to 20 most recent scans, stored locally in your browser.
          </p>
        </SheetHeader>
        <SheetBody>
          {items?.length ? (
            <ul className="space-y-1.5">
              {items.map((it) => (
                <li key={it.mint}>
                  <button
                    type="button"
                    onClick={() => onPick?.(it.mint)}
                    className={cn(
                      "w-full text-left rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--bg-elev-2))] hover:bg-[hsl(var(--bg-elev-1))] hover:border-[hsl(var(--primary)/0.4)] transition-colors px-3 py-2.5"
                    )}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        {it.logo ? (
                          <img
                            src={it.logo}
                            alt=""
                            className="h-7 w-7 rounded-full border border-[hsl(var(--border))]"
                            loading="lazy"
                          />
                        ) : (
                          <div className="h-7 w-7 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--bg-elev-1))] grid place-items-center text-[10px] font-mono text-[hsl(var(--muted))]">
                            {(it.symbol || "?").slice(0, 2).toUpperCase()}
                          </div>
                        )}
                        <div className="min-w-0">
                          <div className="text-sm font-medium truncate">
                            {it.name || shortAddr(it.mint, 6, 6)}{" "}
                            <span className="text-[hsl(var(--muted))] font-mono text-[11px] uppercase">
                              {it.symbol ? `· ${it.symbol}` : ""}
                            </span>
                          </div>
                          <div className="text-[11px] font-mono text-[hsl(var(--muted))] truncate">
                            {shortAddr(it.mint, 8, 8)}
                          </div>
                        </div>
                      </div>
                      <div className="flex flex-col items-end gap-1">
                        <div className="flex items-center gap-1">
                          {typeof it.score === "number" ? (
                            <span className="font-mono text-sm tabular-nums">
                              {it.score}
                            </span>
                          ) : null}
                          <Badge variant={labelVariant(it.label)}>
                            {it.label || "?"}
                          </Badge>
                        </div>
                        <span className="text-[10px] text-[hsl(var(--muted))]">
                          {timeAgo(Math.floor((it.ts || 0) / 1000))}
                        </span>
                      </div>
                    </div>
                  </button>
                </li>
              ))}
            </ul>
          ) : (
            <div className="py-12 text-center text-sm text-[hsl(var(--muted))]">
              No scans yet. Paste a Solana mint address and hit Scan.
            </div>
          )}
        </SheetBody>
      </SheetContent>
    </Sheet>
  );
}
