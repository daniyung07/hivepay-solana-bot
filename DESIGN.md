# Solabort Design System

Production UI specification for the Solabort Web Portal (`portal.html`, `static/portal.css`, `static/portal.js`, `static/tailwind.min.css`). This file prevents regressions into generic "AI slop" patterns.

## 1. Design Anchors
- **Linear:** Deep neutral obsidian/zinc surfaces (`#09090b` canvas, `#0c0c0f` navigation rail, `#111114` cards), crisp `1px` specular top inner highlight in dark mode, `248px` full-height left navigation rail.
- **Stripe:** Warm alabaster (`#fafafa` canvas, `#ffffff` cards) in light mode, hairline `1px` row dividers instead of boxed subcards, restrained pill toggles, strict CTA restraint.
- **Resend / Supabase:** Crisp two-tier pricing hierarchy (plan price is hero, label is subtle), monochrome surface palette with emerald reserved for primary status and action.

## 2. Typography
- **UI & Headings:** `'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif` (`letter-spacing: -0.01em` base, `-0.025em` headings).
- **Numbers, Addresses, OTPs & Commands:** `'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace` with `font-variant-numeric: tabular-nums`.
- **Forbidden:**
  - Never default to `Inter`.
  - Never use tracked-out `ALL-CAPS` section eyebrows (`tracking-widest uppercase`) above every heading. Use clean sentence-case labels.
  - Never use AI em-dashes (`—`) in headings, banners, descriptions, or `<title>`.

## 3. Color & Surface Discipline
- **Monochrome Zinc First:**
  - Light: `--hp-bg: #fafafa`, `--hp-sidebar-bg: #f4f4f5`, `--hp-surface: #ffffff`, `--hp-border: #e4e4e7`, `--hp-text: #09090b`.
  - Dark: `--hp-bg: #09090b`, `--hp-sidebar-bg: #0c0c0f`, `--hp-surface: #111114`, `--hp-border: rgba(255, 255, 255, 0.075)`, `--hp-text: #fafafa`.
- **Single Accent (`--hp-accent`):** Reserve emerald (`#10b981` dark / `#059669` light) strictly for 1 primary CTA per screen, live/verified indicators, chart strokes, and active progress tracks.
- **Secondary Links:** Use neutral `.hp-link-subtle` (`--hp-text-secondary` -> `--hp-text` on hover), never bright emerald links repeated on every card.
- **CSS Constraints:** Zero `!important` overrides, zero inline `<style>` tags in `portal.html`, and zero runtime `cdn.tailwindcss.com`. Dark and light `-webkit-autofill` states are styled solely with inset `box-shadow` and `-webkit-text-fill-color`.

## 4. Layout & Anti-Clutter Rules
- **App Shell:** Sticky full-bleed top header (`53px`) + sticky `248px` left rail (`.hp-sidebar`) with `16px` stroke icons + bottom Account Card. Zero floating card islands or stacked full-width telemetry banners.
- **Zero Nested Box Soup:** Never stack bordered subcards inside bordered cards. Use hairline dividers (`.hp-divide-y`) for checklists, trust criteria, and toggles.
- **Data Context Over Flat Numbers:** Primary KPI cards pair numeric balances with inline SVG micro-visualizations (e.g. `#overview-sparkline`, `#trust-ring-progress`).
- **Progressive Disclosure:** Overview shows `#shop-launch-meter` during onboarding and automatically graduates to `#merchant-ranks-card` once launch hits `100%` (with a quiet toggle to preview milestones earlier).
