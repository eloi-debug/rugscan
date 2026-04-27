{
  "brand": {
    "name": "Solana Token Risk Scanner",
    "personality": [
      "terminal-grade security tool",
      "high-contrast + data-dense",
      "trustworthy / audit-like",
      "fast, trader-oriented",
      "slightly cyber (subtle scanlines/noise), not gimmicky"
    ],
    "north_star": "Make a 2–15s scan feel controlled and credible: progressive disclosure, strong skeletons, clear pass/fail semantics, and copyable on-chain identifiers everywhere."
  },

  "layout": {
    "page_model": "single-page dashboard that toggles between landing(empty) and results view",
    "grid": {
      "container": "max-w-[1200px] mx-auto px-4 sm:px-6",
      "results_grid": "grid grid-cols-1 lg:grid-cols-12 gap-4 lg:gap-6",
      "left_column": "lg:col-span-8",
      "right_column": "lg:col-span-4",
      "section_spacing": "py-6 sm:py-8",
      "card_padding": "p-4 sm:p-5"
    },
    "structure": {
      "top_bar": "Sticky top bar with app name, network badge (Solana), and a compact recent-scans button that opens a right-side drawer.",
      "hero_scanner": "Large mint input + Scan CTA + helper text + recent scan pills (quick paste).",
      "results": [
        "Token header card (logo/name/symbol/links + copyable mint)",
        "Safety score panel (big circular gauge + label + summary)",
        "Checks grid (7 pass/fail cards)",
        "Top holders (table -> cards on mobile)",
        "Liquidity panel (DexScreener pairs + totals)",
        "Deployer panel",
        "Footer disclaimer"
      ]
    },
    "responsive_rules": [
      "Mobile-first: tables collapse to stacked cards under md.",
      "Keep primary Scan input always visible near top; on results view, keep a compact scanner in the sticky header for rescans.",
      "Right column becomes below left column on <lg; prioritize Score + Checks above tables."
    ]
  },

  "typography": {
    "font_pairing": {
      "ui_sans": {
        "google_font": "Space Grotesk",
        "usage": "Headings, labels, UI chrome",
        "tailwind": "font-sans"
      },
      "mono": {
        "google_font": "IBM Plex Mono",
        "usage": "Mint addresses, holder addresses, numbers, liquidity figures",
        "tailwind": "font-mono"
      }
    },
    "scale": {
      "h1": "text-4xl sm:text-5xl lg:text-6xl font-semibold tracking-tight",
      "h2": "text-base md:text-lg text-muted-foreground",
      "section_title": "text-lg sm:text-xl font-semibold",
      "card_title": "text-sm font-semibold tracking-wide",
      "body": "text-sm sm:text-base",
      "small": "text-xs text-muted-foreground",
      "mono_small": "text-xs font-mono"
    },
    "number_formatting": [
      "Use tabular numbers: add `tabular-nums` on numeric-heavy blocks.",
      "Always show USD with compact formatting (e.g., $1.2M) but allow hover/copy for full precision if available."
    ]
  },

  "color_system": {
    "notes": [
      "Dark terminal/security aesthetic: slate/charcoal base, electric teal for safe, amber for warning, red for danger.",
      "No purple. No saturated gradients. Gradients only as subtle background accents under 20% viewport."
    ],
    "tokens_css": ":root {\n  /* Foundations */\n  --bg: 222 47% 6%;            /* ~#070B12 */\n  --bg-elev-1: 222 35% 9%;     /* ~#0B1220 */\n  --bg-elev-2: 222 28% 12%;    /* ~#0F172A-ish */\n  --card: 222 35% 9%;\n  --card-2: 222 28% 12%;\n  --border: 215 20% 22%;       /* slate border */\n\n  /* Text */\n  --fg: 210 40% 96%;           /* near-white */\n  --muted: 215 20% 65%;\n  --muted-2: 215 18% 52%;\n\n  /* Brand accents */\n  --primary: 174 84% 45%;      /* teal/cyan */\n  --primary-2: 168 76% 38%;\n  --ring: 174 84% 45%;\n\n  /* Semantics */\n  --success: 166 78% 40%;\n  --warning: 38 92% 50%;\n  --danger: 0 84% 60%;\n\n  /* Surfaces */\n  --shadow: 0 0% 0%;\n  --radius: 14px;\n}\n\n.dark {\n  color-scheme: dark;\n}\n",
    "tailwind_mapping_guidance": [
      "Prefer using CSS variables with Tailwind arbitrary values: `bg-[hsl(var(--bg))] text-[hsl(var(--fg))]`.",
      "Borders: `border-[hsl(var(--border))]`.",
      "Semantic badges: success `bg-[hsl(var(--success)/0.12)] text-[hsl(var(--success))] border-[hsl(var(--success)/0.35)]` (same pattern for warning/danger)."
    ],
    "allowed_gradients": {
      "usage": "Decorative only: hero background overlay or top-of-page glow; must not exceed 20% viewport.",
      "examples": [
        "bg-[radial-gradient(600px_circle_at_20%_0%,hsl(var(--primary)/0.18),transparent_55%)]",
        "bg-[radial-gradient(500px_circle_at_80%_10%,hsl(var(--success)/0.14),transparent_60%)]"
      ]
    },
    "texture": {
      "noise_overlay": "Add a subtle noise layer via CSS mask/opacity (2–4%) on the app background only.",
      "scanlines_optional": "Very subtle repeating-linear-gradient scanlines at 3–5% opacity for hero only."
    }
  },

  "components": {
    "component_path": {
      "primary": "/app/frontend/src/components/ui (shadcn/ui)",
      "note": "Project scaffold currently missing; when implementing, install shadcn/ui and place components under src/components/ui/*.js (not .tsx)."
    },
    "shadcn_components_to_use": [
      "button",
      "input",
      "badge",
      "card",
      "separator",
      "tabs (optional for switching panels)",
      "table",
      "skeleton",
      "sheet (for Recent Scans drawer)",
      "tooltip",
      "dropdown-menu (for copy/link actions)",
      "sonner (toasts)"
    ],
    "custom_components_to_build_js": [
      {
        "name": "MintScanner",
        "purpose": "Hero scanner input + Scan CTA + validation + recent scan pills",
        "key_ui": [
          "Input with mono font and left icon",
          "Scan button with loading state",
          "Recent scan pills as Button variant=secondary"
        ]
      },
      {
        "name": "SafetyScoreGauge",
        "purpose": "Big 0–100 score with Good/Warning/Danger label",
        "implementation": "Use Recharts RadialBarChart OR pure CSS conic-gradient ring; keep center text large and crisp."
      },
      {
        "name": "RiskCheckCard",
        "purpose": "Pass/Fail check cards (7) with status badge and short explanation",
        "implementation": "Card + Badge + small mono value line if present"
      },
      {
        "name": "HoldersTable",
        "purpose": "Top-20 holders table with labels",
        "responsive": "On <md render as stacked cards with address + % + label badge"
      },
      {
        "name": "LiquidityPanel",
        "purpose": "DexScreener pairs list + totals",
        "micro": "Row hover reveals external link icon"
      },
      {
        "name": "DeployerCard",
        "purpose": "Deployer address + reputation metrics",
        "micro": "Copy button + tooltip"
      },
      {
        "name": "RecentScansDrawer",
        "purpose": "Last 20 scans stored in localStorage",
        "implementation": "shadcn Sheet from right; includes search/filter and clear-all"
      }
    ]
  },

  "component_states_and_behaviors": {
    "buttons": {
      "variants": {
        "primary": "bg-[hsl(var(--primary))] text-black hover:bg-[hsl(var(--primary-2))] focus-visible:ring-2 focus-visible:ring-[hsl(var(--ring))]",
        "secondary": "bg-[hsl(var(--bg-elev-2))] text-[hsl(var(--fg))] border border-[hsl(var(--border))] hover:bg-[hsl(var(--bg-elev-1))]",
        "ghost": "hover:bg-[hsl(var(--bg-elev-2))]"
      },
      "shape": "Rounded corners 10–14px (use --radius).",
      "motion": "Hover: translateY(-1px) + subtle shadow; Active: scale(0.98). Avoid transition: all."
    },
    "inputs": {
      "mint_input": "font-mono tracking-tight bg-[hsl(var(--bg-elev-2))] border-[hsl(var(--border))] focus-visible:ring-[hsl(var(--ring))]",
      "validation": "If invalid mint: show inline error text + danger border; also toast on submit."
    },
    "badges": {
      "pass": "success styling",
      "fail": "danger styling",
      "unknown": "muted styling"
    },
    "copy_to_clipboard": {
      "pattern": "Address row shows copy icon button; on click -> toast 'Copied'.",
      "tooltip": "Use Tooltip for 'Copy address' and 'Open in Solscan'."
    },
    "loading": {
      "skeleton": "Use shadcn Skeleton blocks matching final layout; show progressive sections as data arrives.",
      "progressive_disclosure": "Render TokenHeader as soon as mint_info is ready; render holders/liquidity panels when their arrays arrive."
    },
    "errors": {
      "empty_state": "Landing view: show scanner + short bullets of what will be checked.",
      "api_error": "Card with danger border + retry button; keep recent scans accessible."
    }
  },

  "motion": {
    "library": {
      "optional": "framer-motion",
      "usage": [
        "Section entrance: fade + slight y (8px) on results load",
        "Score gauge count-up animation (0 -> score) over 600–900ms",
        "Drawer open/close handled by shadcn Sheet"
      ]
    },
    "principles": [
      "Motion should communicate system activity during 2–15s scans.",
      "Prefer opacity/translate; avoid large bouncy easing.",
      "Respect prefers-reduced-motion: disable count-up and entrance animations."
    ]
  },

  "data_visualization": {
    "recharts": {
      "use_cases": [
        "Radial score gauge",
        "Tiny liquidity sparkline (24h volume) if available"
      ],
      "styling": [
        "Gridlines very subtle: stroke hsl(var(--border)/0.35)",
        "Tooltip: dark card surface with border"
      ]
    }
  },

  "accessibility": {
    "contrast": [
      "All text must meet WCAG AA; do not rely on color alone for pass/fail—include icons + labels.",
      "Use focus-visible rings in teal for all interactive elements."
    ],
    "keyboard": [
      "Scan CTA reachable via Tab; Enter submits mint input.",
      "Drawer traps focus (Sheet default)."
    ],
    "aria": [
      "Copy buttons: aria-label='Copy mint address' etc.",
      "Tables: use proper <table> semantics on desktop."
    ]
  },

  "testing_attributes": {
    "rule": "All interactive and key informational elements MUST include data-testid (kebab-case).",
    "required_testids": [
      "mint-scanner-input",
      "mint-scanner-scan-button",
      "mint-scanner-recent-pill",
      "token-header-mint-copy-button",
      "token-header-solscan-link",
      "token-header-dexscreener-link",
      "safety-score-value",
      "safety-score-label",
      "risk-check-card",
      "holders-table",
      "holders-row-copy-button",
      "liquidity-panel",
      "liquidity-pairs-table",
      "deployer-card",
      "recent-scans-open-button",
      "recent-scans-clear-button",
      "toast-region"
    ]
  },

  "image_urls": {
    "notes": "Security tool: avoid stock people photos. Prefer abstract textures, subtle grids, or Solana-ish geometric shapes.",
    "categories": [
      {
        "category": "background_texture",
        "description": "Subtle dark noise/abstract background for hero only (optional).",
        "urls": []
      },
      {
        "category": "token_logo_fallback",
        "description": "Fallback token logo (generic coin glyph) as inline SVG; no external image needed.",
        "urls": []
      }
    ]
  },

  "libraries_and_setup": {
    "fonts": {
      "install": "Use Google Fonts in index.html or CSS import: Space Grotesk (400/500/600) + IBM Plex Mono (400/500).",
      "tailwind": "Set `fontFamily.sans` and `fontFamily.mono` in tailwind.config.js."
    },
    "icons": {
      "library": "lucide-react",
      "usage": "Use ShieldCheck, ShieldAlert, ShieldX, Copy, ExternalLink, LoaderCircle, Flame, Droplets, Users, Lock icons."
    },
    "toasts": {
      "library": "sonner",
      "note": "Use shadcn Sonner component at /app/src/components/ui/sonner.tsx in template; adapt to .js if needed."
    }
  },

  "instructions_to_main_agent": [
    "The repo scaffold appears empty (no src/). Create CRA React app structure under /app/frontend if missing, then add Tailwind + shadcn/ui components under src/components/ui in .js form.",
    "Implement a dark theme using the CSS variables above; do not rely on shadcn defaults.",
    "Use mono font for addresses and numeric values; add copy-to-clipboard everywhere with toasts.",
    "Implement progressive loading: skeletons for each section; keep Scan input usable during loading.",
    "Tables must degrade to cards on mobile.",
    "Add data-testid to every interactive element and key info readout per list above.",
    "Avoid emojis for icons; use lucide-react only.",
    "Respect GRADIENT RESTRICTION RULE: only subtle radial glows in hero background; no gradients on cards/tables."
  ],

  "appendix_general_ui_ux_design_guidelines": "<General UI UX Design Guidelines>\n    - You must **not** apply universal transition. Eg: `transition: all`. This results in breaking transforms. Always add transitions for specific interactive elements like button, input excluding transforms\n    - You must **not** center align the app container, ie do not add `.App { text-align: center; }` in the css file. This disrupts the human natural reading flow of text\n   - NEVER: use AI assistant Emoji characters like`🤖🧠💭💡🔮🎯📚🎭🎬🎪🎉🎊🎁🎀🎂🍰🎈🎨🎰💰💵💳🏦💎🪙💸🤑📊📈📉💹🔢🏆🥇 etc for icons. Always use **FontAwesome cdn** or **lucid-react** library already installed in the package.json\n\n **GRADIENT RESTRICTION RULE**\nNEVER use dark/saturated gradient combos (e.g., purple/pink) on any UI element.  Prohibited gradients: blue-500 to purple 600, purple 500 to pink-500, green-500 to blue-500, red to pink etc\nNEVER use dark gradients for logo, testimonial, footer etc\nNEVER let gradients cover more than 20% of the viewport.\nNEVER apply gradients to text-heavy content or reading areas.\nNEVER use gradients on small UI elements (<100px width).\nNEVER stack multiple gradient layers in the same viewport.\n\n**ENFORCEMENT RULE:**\n    • Id gradient area exceeds 20% of viewport OR affects readability, **THEN** use solid colors\n\n**How and where to use:**\n   • Section backgrounds (not content backgrounds)\n   • Hero section header content. Eg: dark to light to dark color\n   • Decorative overlays and accent elements only\n   • Hero section with 2-3 mild color\n   • Gradients creation can be done for any angle say horizontal, vertical or diagonal\n\n- For AI chat, voice application, **do not use purple color. Use color like light green, ocean blue, peach orange etc**\n\n</Font Guidelines>\n\n- Every interaction needs micro-animations - hover states, transitions, parallax effects, and entrance animations. Static = dead. \n   \n- Use 2-3x more spacing than feels comfortable. Cramped designs look cheap.\n\n- Subtle grain textures, noise overlays, custom cursors, selection states, and loading animations: separates good from extraordinary.\n   \n- Before generating UI, infer the visual style from the problem statement (palette, contrast, mood, motion) and immediately instantiate it by setting global design tokens (primary, secondary/accent, background, foreground, ring, state colors), rather than relying on any library defaults. Don't make the background dark as a default step, always understand problem first and define colors accordingly\n    Eg: - if it implies playful/energetic, choose a colorful scheme\n           - if it implies monochrome/minimal, choose a black–white/neutral scheme\n\n**Component Reuse:**\n\t- Prioritize using pre-existing components from src/components/ui when applicable\n\t- Create new components that match the style and conventions of existing components when needed\n\t- Examine existing components to understand the project's component patterns before creating new ones\n\n**IMPORTANT**: Do not use HTML based component like dropdown, calendar, toast etc. You **MUST** always use `/app/frontend/src/components/ui/ ` only as a primary components as these are modern and stylish component\n\n**Best Practices:**\n\t- Use Shadcn/UI as the primary component library for consistency and accessibility\n\t- Import path: ./components/[component-name]\n\n**Export Conventions:**\n\t- Components MUST use named exports (export const ComponentName = ...)\n\t- Pages MUST use default exports (export default function PageName() {...})\n\n**Toasts:**\n  - Use `sonner` for toasts\"\n  - Sonner component are located in `/app/src/components/ui/sonner.tsx`\n\nUse 2–4 color gradients, subtle textures/noise overlays, or CSS-based noise to avoid flat visuals.\n</General UI UX Design Guidelines>"
}
