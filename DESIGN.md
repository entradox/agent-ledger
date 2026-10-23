# AgentLedger — Design

> Written 2026-10-23 (D-3962) against `projects/agent-ledger/repo`. Values read from the CSS
> custom properties declared in `city_site.py` (`render`) and `status.html`.
> `rules/design-system-standard.md` is the GLOBAL rule; this file is the project-local
> instantiation. Guards: `scripts/design_gate.py`.

## Surfaces

| Surface | Where | Notes |
|---|---|---|
| Public site | `city_site.py` → `render(active, title, desc, body, request)` | `aiagentscity.com` — the product's front door. Server-rendered HTML, no SPA |
| Docs | `docs_content.py` | Long-form developer documentation |
| Status page | `status.html` | Standalone page — the one place a full page lives outside the renderer |
| Index / city pages | `city_index.py`, `city_site.py` | |
| Dashboard image | `static/dashboard.png` | The only binary asset; must be regenerated from a real screen, never mocked |
| Machine surfaces | `al_mcp_http.py`, `api_server.py`, `mcp_server.py`, `cli.py` | Not visual, but their error strings are user-facing text |
| BFCM / campaign site | `bfcm_site.py` | Seasonal surface — reuses the renderer |

Two palettes ship: **dark** (`--bg:#0d1117`, `--card:#161b22`) and **light**
(`--bg:#FAFAF8`, `--card:#FFFFFF`). Both are first-class.

## Tokens

Declared as CSS custom properties in `city_site.py` / `status.html`. Those declarations are the
definition sites — a literal anywhere else is a defect.

### Color

| Role | Light | Dark |
|---|---|---|
| Ground | `#FAFAF8` | `#0d1117` |
| Card / surface | `#FFFFFF` | `#161b22` |
| Text primary | `--fg` | `--fg` |
| Text dim | `--dim` (`#A3A39B`) | `--dim` (`#A3A39B`) |
| Text faint | `--faint` (`#A3A39B`) | `--faint` (`#A3A39B`) |
| Accent (interactive) | `--accent: #4F46E5` | `--accent: #4F46E5` |
| Agent accent | `--agent: #4F46E5` | `--agent: #4F46E5` |
| Link / info blue | `--blu: #79c0ff` | `--blu: #79c0ff` |
| Success | `--grn: #3fb950` | `--grn: #3fb950` |
| Danger / bad state | `--bad` | `--bad` |

Accent is **indigo `#4F46E5`** in both themes — that is the brand constant. `--blu #79c0ff` is a
link/info colour on dark ground; using it as body text on light is a contrast failure.

### Type

- Sans: `-apple-system, 'Segoe UI', Roboto, sans-serif` (`--sans`)
- Mono: `--mono` — used for keys, IDs, amounts, code. Every credential, agent key and dollar
  figure renders in mono; that is a functional signal, not styling.

### Motion

- Easing token: `--ease: cubic-bezier(.22,.68,0,1.02)` — use the token, never a raw curve.
- Transitions are hover/focus only. No entrance animations on data.

## Components

| Component | Where |
|---|---|
| Page shell / render | `city_site.py` → `render(active, title, desc, body, request)` — every page goes through it |
| Nav (active state) | `render(active=...)` — the `active` argument drives the nav highlight |
| Docs article | `docs_content.py` |
| Status page | `status.html` |
| Dashboard still | `static/dashboard.png` — regenerate, do not edit pixels |

## Accessibility floor

- Body text ≥ 4.5:1 on both grounds; `--dim`/`--faint` are secondary text only, never body copy.
- Visible focus ring on every link and control, in both themes.
- Keyboard-reachable nav; the active state must not be colour-only.
- Both themes must pass, not just the one you happened to look at.

**Not re-measured in this session.** Treat as requirement, not achieved state.

## Non-negotiables

1. **Every page goes through `city_site.render`.** A hand-rolled `<html>` page is a second
   design system; `status.html` is the tolerated exception and it declares the same tokens.
2. **Both themes ship.** A surface that only works in dark is half-built.
3. **Accent is `#4F46E5`.** Changing it is a brand decision, not a styling one.
4. **Secrets, IDs and money render in `--mono`.** It is how a reader knows they are looking at
   a value that must be exact.
5. **No metric is displayed that the product cannot compute.** A dashboard number that is not
   derived from a real query is a fabricated claim with a typeface.
6. **Never appear:** gradient hero blobs, glassmorphism, "AI-powered" in product copy,
   stock illustrations of robots, a dark-mode-only launch.

## Related

- `ARCHITECTURE.md` — the system this design sits on
- `city_site.py` — the renderer and token declaration site
- `rules/design-system-standard.md` — the global standard this file instantiates
