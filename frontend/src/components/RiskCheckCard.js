import React from "react";
import { CheckCircle2, AlertTriangle, XCircle, HelpCircle } from "lucide-react";
import { Card } from "./ui/card";
import { Badge } from "./ui/badge";
import { cn } from "../lib/utils";

function statusMeta(status) {
  switch (status) {
    case "pass":
      return { icon: CheckCircle2, variant: "success", text: "Pass" };
    case "fail":
      return { icon: XCircle, variant: "danger", text: "Fail" };
    case "warn":
      return { icon: AlertTriangle, variant: "warning", text: "Warn" };
    default:
      return { icon: HelpCircle, variant: "muted", text: "Unknown" };
  }
}

export function RiskCheckCard({ check }) {
  const meta = statusMeta(check.status);
  const Icon = meta.icon;
  return (
    <Card
      className={cn(
        "p-4 sm:p-5 flex flex-col gap-2 hover:border-[hsl(var(--primary)/0.4)] transition-colors"
      )}
      data-testid="risk-check-card"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex items-center gap-2">
          <Icon
            size={18}
            className={cn(
              meta.variant === "success" && "text-[hsl(var(--success))]",
              meta.variant === "warning" && "text-[hsl(var(--warning))]",
              meta.variant === "danger" && "text-[hsl(var(--danger))]",
              meta.variant === "muted" && "text-[hsl(var(--muted))]"
            )}
          />
          <h4 className="text-sm font-semibold tracking-wide">{check.label}</h4>
        </div>
        <Badge variant={meta.variant}>{meta.text}</Badge>
      </div>
      <p className="text-xs text-[hsl(var(--muted))] leading-relaxed">
        {check.detail}
      </p>
    </Card>
  );
}
