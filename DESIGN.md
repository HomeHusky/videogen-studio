# VideoGen Studio — Warm-Editorial UI/UX Pro Max System

Adopted from `voice-booking` (`Warm Editorial` / `Warm Charcoal`) + `ui-ux-pro-max-skill` mobile-first rules.

## Palette
- **Light (Default — Warm Editorial):**
  - Page: `#ffffff` | Alabaster Band: `#faf9f7` | Subtle: `#f5f4f2`
  - Ink: `#111113` | Muted: `#52525b` | Quiet: `#71717a`
  - Hairline: `#eceae6` (`#d8d5cf` strong)
  - Brand Terracotta: `#c25934` (`#a64827` hover, `#fdf2ed` soft, `#f3d0c1` line)
  - Semantic: OK `#16a34a` (`#f0fdf4`) | Warn `#d97706` (`#fef3c7`) | Danger `#dc2626` (`#fef2f2`)
- **Dark (Optional — Warm Charcoal):**
  - Page: `#0c0c0e` | Band: `#121215` | Subtle: `#1c1c21` | Ink: `#f4f4f5` | Hairline: `#232329` | Brand: `#e8845c`
- **Strictly forbidden:** Dark blue/navy backgrounds, neon cyan/purple gradients, nested card-soup, redundant competing buttons.

## Typography (Vietnamese-native)
- Display: `Bricolage Grotesque`
- Body UI: `Be Vietnam Pro`
- Data / Duration / Score: `JetBrains Mono` (`tabular-nums`)

## Layout & Mobile-First Rules (`< 768px`)
- Flat editorial rhythm separated by `1px` hairlines (`#eceae6`) and `8px` spacing grid.
- Only 3 primary workflow views (`Ý tưởng`, `Duyệt`, `Lịch đăng`) + quiet `Cài đặt` drawer/view.
- Mobile `< 768px`: fixed safe-area bottom tab bar (`env(safe-area-inset-bottom)`), `>= 44×44px` touch targets, zero horizontal overflow (`scrollWidth <= innerWidth`).
