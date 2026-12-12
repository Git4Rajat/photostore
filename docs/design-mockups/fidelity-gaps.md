# Design fidelity gaps: mock-up vs real app

Compared `docs/design-mockups/keepsake-redesign.html` (source of truth) with the app at `origin/main` **7b19bcdc**.

## Status

**Fixed:** layout bugs B1–B7, shared causes S1–S10, the duplicate `.fbar` in the mock-up, and most per-screen rows. The tables below describe the app **before** the fixes; their line numbers are from 7b19bcdc.

### Still open

| Item | Why |
|---|---|
| Questions Q1–Q11 | Yours to decide, so left as they are. Inputs stay 16px on phones; sheets keep the ✕; Tools rows keep their descriptions and have no icons; upload cards keep their fold chevrons |
| Desktop members table (Member / Role / Status) | The server sends no join date, so "Status" would be empty |
| Shared album "Shared by …" line and date range | The public album data does not include the owner's name |
| "‹ Account" back link and count beside the title on All libraries | There is no Account page to go back to |
| Desktop viewer info panel full height | Needs the viewer's grid rearranged around the filmstrip; only its width and padding changed |
| Email body and button sizes, Futura fallback | Marked optional; backend change |
| "Getting your photos ready" on a 316px phone | Still wraps to two lines beside the percentage and fold button; fits at 390px |

### Where a fix differs from the suggestion

- **B1:** "⋯" menu on phones only; desktop keeps the two links. Long addresses wrap instead of being cut off.
- **B2:** the tile-size buttons are hidden on phones, and the select and info buttons on a tile are 36px (44px would not fit four across).
- **B3 / B4:** below 361px, Add photos and Share drop their icons and Upload shows only its icon.
- **S6:** sheets float with radius 30 and a left title, and keep the ✕ (Q4). On desktops the share sheet hangs from its button; in a short window it moves up and loses its caret.
- **Upload bar:** the small "open" chevron is gone when the fold button is there, so the title has room.

**Files cited** (under `frontend/src`): `index.css`, `proto` = `mockups/prototype/prototype.css`, `mockups.css` = `mockups/mockups.css`, `AuthShell.css` = `components/shared/AuthShell.css`.

**Method.** Production build of the app, served to headless Chrome with made-up API data, no server or deployment involved. Both sides were measured as computed styles and boxes. Phone: 316×684, which is the mock-up phone's inner screen (336px frame minus 10px padding). Desktop: 1118×600, the mock browser frame. Light theme and 390px/375px widths were spot-checked. Sizes that differ only because of test data are left out.

**Severity:** **H** = visibly broken, or affects most screens. **M** = noticeable side by side. **L** = 1–2px or weight nit.

---

## Short answer

1. **Colour is right.** Background, surface, text, accent, line and danger tokens match the mock-up exactly in both themes. The exception is the photo viewer (see Viewer).
2. **Shape and size are off mostly from a handful of shared rules** (S1–S6). Fixing those closes most of what you noticed about corner radius and font size.
3. **There are real layout bugs**, worth fixing whatever you decide about fidelity (table below).

### Real layout bugs

| # | Bug | Widths seen | Cause | Suggested fix |
|---|---|---|---|---|
| B1 | Library members: the email runs under "Make owner" | 316, 375, 390 | `mockups.css:198–199` `.member-meta b` has no ellipsis; two text buttons take the row | Ellipsis on name and email, and move member actions into a "⋯" menu as drawn |
| B2 | Workbench shows one huge photo per row (mock: 4) | 316, 375, 390 | `proto:596` `minmax(var(--wb-tile-min,200px))`, set inline by `WorkbenchGrid.tsx:304` | Phone rule with `repeat(4, 1fr)`, 2px gap |
| B3 | Album actions: "⋯" wraps to a second line (row 86px, not 44px) | 316 only | `proto:439` `flex-wrap: wrap` | No wrap; move "⋯" into the hero as drawn |
| B4 | "All libraries" title truncates to "All lib…" | 316 | `proto:1150` title shares a row with Upload, bell and avatar | Sub-page header with back link and full-width title, as drawn |
| B5 | "Stopped" pill breaks into "Stoppe / d" | 316 | `proto:1910,1912` pill may shrink and wrap | `white-space: nowrap; flex: none` on the pill |
| B6 | Share sheet: close "✕" overlaps the link switch by 3px | 316, 390 | `proto:976–979` 44px close button is taller than the sheet head | Taller head, or drop the ✕ and left-align the title as drawn |
| B7 | Long sheet titles crowd the ✕ and wrap, centred | 316 | `proto:976–978` | Same as B6 |

---

## Shared causes

| ID | Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|---|
| S1 | All `.btn` corners | 999px pill | 22px (`--r-lg`) | `index.css:980–989` | `.btn { border-radius: var(--r-pill) }` | H |
| S2 | Pills and circles look square-ish | true circular corners | `corner-shape: squircle` on `.btn`, `.field`, cards, header | `index.css:291–308` | Keep squircle off anything with a pill or circle radius. Browser-dependent: seen in Chrome; Safari should not support `corner-shape` yet (not tested), so an iPhone would look rounder than these screenshots | H |
| S3 | Button type and padding | 14px/600, `0 18px`; small 13px, `0 13px`; gap 7 | 13px/650, `9px 13px`; small `6px 12px`; gap 6–8 | `index.css:1073–1080, 1121–1125` | Match the mock values; icon 18px (16 small) | H |
| S4 | Secondary button fill | filled `--surface-2`, no border | `--surface` with 1px border (Filter, New album, Add photos, Share, Rename, Cancel, Skip) | `index.css:980–989` | Default `.btn` background `--lg-surface-wash`, border transparent | H |
| S5 | Base text | 13.5px / 1.4 | 16px / `normal` | `index.css:346` (nothing sets size) | Set on `.mock-app`; keep inputs at 16px | M |
| S6 | Bottom sheets | floating, 8px inset, radius 30, padding `10 18 20`, gap 10–12, no border, left title 600 20px, no ✕ | edge to edge, radius `22 22 0 0`, padding `8 16 16`, 1px border, centred 700 16.3px title, ✕ | `proto:953–982` | Restyle `.pt-sheet` once; it covers filter, share, invite, upload, processing, delete and re-run | H |
| S7 | Fields | radius 12, padding `0 12`, 14px, filled, no border | radius 22, `10 12`, 16px, bordered | `index.css:980–1001` | `--r` 12px and fill. Keep 16px on phones (stops iOS zoom, see Q1) | M |
| S8 | Text links and "‹ Back" | 14px; back in accent, gap 1 | 16px; back muted `#a39b8c`, gap 6 | `proto:173`, `proto:504` | `font-size: 14px`; back colour `--accent` | M |
| S9 | Section headings (People, Members, Photos) | 600 17px **Jost** | 700 15.2px **Figtree** | `proto:419` | Use `--font-display` 600 17px | M |
| S10 | Weights and rem rounding | 700 / 600; 14, 12.5, 11px | 650 in many places; 14.4, 12.8, 12.16, 11.52px | across `proto` | Use px values from the mock-up | L |

---

## Per screen

Rows covered by S1–S10 are not repeated.

### Phone header and tab bar

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Header height / padding | 48px, `4 14 10 18` | 54px, `10 14 10 18` | `proto:1137` | top padding 4px | L |
| Bell icon stroke | 1.75 | 2 | `components/AppServiceIndicators.tsx:7` (lucide default) | `stroke-width: 1.75` | L |
| Tab bar background | `--bg` | `--surface` | `mockups.css:97–112` | `--bg-1` | M |
| Tab label | 11px/600, gap 3 | 11.5px/400 (on 700), gap 2 | `proto:126–127` | match | M |
| Tab icon / active stroke | 23px, 1.75 | 22px, 2.5 | `proto:128` | match | M |
| Tab spacing | 30px side padding, 56px min tabs | three tabs spread evenly | `mockups.css:97–112` | match | L |

### Photos (gallery)

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Filter row inset | 16px | 12px | `mockups.css:68` | 16px | L |
| Day heading block | padding `14 16 8`, 14px, ~42px tall | `2 2 6` first / `14 2 6`, 14.4px, ~25px | `proto:307–308` | match mock padding | M |
| Live badge | 15px | 16px | `proto:326` and tile icon rules | 15px | L |
| Desktop page title | 600 30px | 700 24px | `proto:205` | match on ≥806px | M |
| Desktop title position | 81px from content top | 94px | `proto:1178` `18px 20px` | top 18px on the heading only | L |
| Desktop Filter pill | 34px, filled, pill | 34px, bordered, 22px radius | S1, S4 | — | M |
| Desktop zoom slider | 123×19, muted | 168×28, text colour | `proto:1501–1502` | narrower, muted | L |
| Desktop "Select" | 14px, 22px tall | 16px, 44px tall | `proto:173` | 14px | L |
| Desktop tile gap / radius | 3px / 4px | 2px / 3px | `proto:303` | match | L |

### Selection

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Select header | 37px, `6 16 10`, no divider | 52px, `0 12`, divider shadow | `proto:288, 735` | match | M |
| Cancel / Select all, count | 14px / 15px | 15.2px / 16px | `proto:289–290` | match | L |
| Action bar | `--bg`, mock-up padding | `--surface`, `9 2` | `proto:728` | match mock | M |

### Filter

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Segmented control | 34px, `--surface-2` fill, pad 3; 28px items 12.5px | 42px, transparent + border; 34px items 13.6px | `mockups.css:2–24`, `proto:1591–1592` | match | M |
| Active segment | raised surface with shadow | solid accent | `mockups.css:19` | raised surface | M |
| Switch | 44×27 | 46×28, lighter off track | `proto:453–456` | 44×27 | L |
| Title | one "Filter" | "Filter photos" sheet title **and** "Filter" heading | `proto:1587–1588` + sheet title | drop one | M |
| "Choose dates" chip | calendar icon | no icon | `PhotosFilter.tsx:161` | add icon | L |
| Chips | filled, no border | 1px border | `index.css:1140` | border transparent | L |

### Photo viewer

The filmstrip is in another session's work and is excluded.

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Phone top bar | 50px, `2 10 8` | 56px, `8 8 8 6` | `proto:1460` | match | L |
| Back button / icon | 34px / 18px | 40px / 22px | `proto:1437–1439` | match | M |
| Text / muted colour | `#f1ece2` / `#a8a091` | `#ece6d9` / `#cfc8ba` | `index.css:104–105` | use mock values | L |
| Star popover | pill `#26262a`, `10 14`, gap 6, caret, 24px stars | rounded rect `--surface`, `4 6`, no caret, 22px gold | `proto:142, 179` | match | M |
| Info sheet (phone) | `8 16`, gap 10, margin-top 12 | `14 16`, gap 14, margin-top 10 | `proto:811, 1446` | match | L |
| Info headings | 700 14px | 650 14.7px | `proto:1447–1449` | 700 14px | L |
| Tag chips | 400 12px, `4 10` | 600 11.8px, `5 10` | `proto:1453` | match | L |
| Desktop info panel width | 300px, full height, `18 16` | 340px, stops above the filmstrip, `14 16` | `proto:811` | 300px | M |
| Desktop buttons / arrows | 34px / 40px on `#26262a` | 38px / 44px on black 45% | `proto:855, 1721` | match | M |
| Desktop top-bar padding | `12 16` | `14 18` | `proto:777` | match | L |

### Albums

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Card inset / width | 16px / 136px | 12px / 141px | `mockups.css:68`, `proto:420` | 16px inset | L |
| Cover radius | 12px | 18px | `proto:422` | 12px | M |
| Grid gap / card gap | 12 / 6 (+6 under cover) | 14×10 / 2 | `proto:420–421` | match | M |
| Name / meta | 700 13.5 / 12px | 650 14.7 / 12.5px | `proto:426–427` | match | L |
| Section head padding | `14 16 8` | margins 18 / 8 | `proto:419` | match | L |

### An album

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Hero | full bleed to the top, glass nav, no app header | app header "Albums" stays above | `proto:445`, shell | hide header on album detail | H |
| Hero height | 236px | 190px | `proto:445` | 236px | M |
| Hero meta / title | 12.5px / normal spacing | 13.1px / −0.28px | `proto:437–438` | match | L |
| "Link on" banner | accent-soft, text colour, 16px icon, x=16 | neutral, muted, 14px, x=12 | `proto:441–443` | match | M |
| "Select" | 13.5px | 16px | `proto:173` | 13.5px | L |

### Add photos picker

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Head | 37px, no border | 65px, bottom border | `proto:482` | match | M |
| Cancel / Add, title | 14 / 15px | 16 / 16px | `proto:173, 483` | match | L |
| "Added" tag | 10px, glass | 11.2px, black 50%, `2 7` | `proto:491` | match | L |
| Footer | `10 16 28`, 12.5px, pill "Add 3" | `10 16`, 13.4px, 52px rounded rect | `proto:492` | match | M |
| Grid | 4 across | 3 across | `proto:486` `--pt-tile-min: 84px` | force 4 | M |

### Share an album

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Link field + Copy | 44px, 14px field and button | 33px, 12.5px monospace; Copy 73×34 | `proto:468–469` | 44px | M |
| Expiry control | pill, one line | 50px tall, "30 days" wraps at 316 | `proto:471–472` | smaller padding, nowrap | M |
| Row title / text / note | 600 14 / 12.5 / 500 12.5 | 700 14.7 / 12.8 / 400 12.2 | `proto:466–467` | match | L |
| Desktop | popover 372px anchored under Share, caret, left title | centred modal 520×469 that dims the page | `proto:966–974` | anchored popover ≥621px | M |

### People and a person

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Name under face | 700 13px; row gap 14 | 650 13.1px; row gap 16 | `proto:501, 495` | match | L |
| Name field | radius 12, 14px, accent ring while editing | radius 22, 600 16.8px | `proto:513`, S7 | match | M |
| "⋯" button | ghost | filled with border | S4 | ghost | L |
| Desktop face cards | 82px wide, 82px face | 114px wide, 74px face | `proto:495, 500` | match | M |
| Desktop side panel | full-height 320px column with left border, `16 18`, `--surface` | inset rounded card 328px, content height | `proto:1275–1277` | full-height split | M |

### Library, members, invite

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Card insets | 16px | 12px | `mockups.css:68` | 16px | L |
| Library name | 600 18px | 600 19px | `proto:1370` | 18px | L |
| Member row padding | `10 14` | `12 4` in a `2 14` card | `mockups.css:190–196` | match | L |
| "Owner" pill | accent-soft fill, no border | outlined | `mockups.css:201–209` | fill | M |
| Desktop members | table: Member / Role / Status | card list | `SharingPage.tsx` | table ≥806px | M |
| Desktop name card / side card | pad 0 inside list / radius 16, pad 16 | `14 16` / radius 18, pad 18 | `proto:1366–1368` | match | L |
| Invite options | gap 10, strong line when off | `12` pad, gap 12, faint line | `proto:1386–1388` | match | L |
| Invite sheet buttons | primary + Cancel | primary with paper-plane icon; ✕ only | `SharingPage.tsx` | see Q4 | L |

### Delete everything (and other confirm sheets)

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Sheet | 8px inset, radius 30, grabber | edge to edge, radius 22 | S6 | — | H |
| Icon circle | 48px | 44px | `proto:1016` | 48px | L |
| Title | left, 600 20/24 | centred 700 16.3, with ✕ | S6 | — | M |
| Body | 13.5 / 1.4 | 14.7 / 1.5 | `proto:1013` | match | M |
| Buttons | pill, 14/600 | rounded rect, 13/650 | S1, S3 | — | M |

### Notifications

Phone list matches closely: icons, padding, thumbnails and details.

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Line heights | 1.4–1.55 | `normal` / 17.5px | S5 | — | L |
| Desktop popover | 384px; thumbnails unfilled | same size and position; thumbnails have a fill | `proto:1301–1312` | none needed | L |
| Footer "Notification settings" and settings screen | drawn | absent | — | see Q5 | — |

### Upload (bar, sheet, desktop tray)

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Phone bar title and subtitle | one line each, 90px tall | wrap to two lines, 98px; progress 232px, not 264 | `proto:1831` `padding-right: 46px` for the fold button | reserve space on the title row only (overlaps the in-flight widget work) | M |
| Sheet buttons | filled pill | outlined, radius 22, 13/650 | S1, S3, S4 | — | M |
| Failed list: name / reason / "Show more" | 600 14 / 12.5 / 600 12.5 | 700 13 / 12 / 500 13 | `proto:1662–1663` | match | L |
| Lede colour | muted | full text colour | `proto:1651` | muted | L |
| Desktop tray | 372px, 18px card, failed-items row | 372px, same structure, extra outer chevron | `proto:1668` | see Q6 | L |

### Processing and stacked widgets

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Step title / sub / tag | 13.5 / 12.5 / 700 11.5 | 14 / 12 / 400 12 | `proto:1746–1749` | match | L |
| Stacked card | radius 16, pad-right 10, gap 11, front card 70px | radius 18, pad-right 46, gap 9, 98px | `proto:1628, 1831` | match | M |
| Card title / icon | 600 / 30px | 700 / 34px | `proto:1632, 1636` | match | L |
| Header collapse button | ghost | filled with border | `proto:1832` | ghost | L |

### Tools

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Phone sub-pages header | "‹ Tools" then large page title ("Health", "Repair") | app header "Tools" + "‹ Tools", no page title | `ToolsPage.tsx`, `proto:1150` | title per sub-page | M |
| Phone rows (menu) | icon tile + text, 72px, `9 14` | no icon tile, 60px, `12 14` | `proto:1851` | add icons | M |
| Chevron | 20px | 18px | `proto:1851` | 20px | L |
| Lists | margin `0 16`, no ring | 12px inset, 1px ring | `proto:1849` | match | L |
| Section head | 600 17 | 650 16.8, margin 18 | `proto:1846` | match | L |
| Status pill | 700 11px, `3 8` | 600 12.5px, `3 10` | `proto:1861` | match | M |
| Phone Repair rows | title only + chevron | title + description, plus a "Stuck upload waves" block | `ToolsPage.tsx` | see Q7 | — |
| Diagnostics stats | gap 8, 87px tall, no ring | gap 10, 98px, 1px ring | `proto:1883–1884` | match | L |
| Desktop Health | row icons, "Re-run on the whole library" card | no icons, no card | `ToolsPage.tsx` | see Q7 | — |

### Read-only (stopped) library

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Banner | `--surface-2`, radius 14, `10 12`, 13px, no border, 75px | `--surface`, radius 12, `9 14`, 13.8px, border, 116px | `proto:649` | match; shorter copy (Q8) | M |
| Locked Upload | grey `--surface-2`, text colour | accent at 45% opacity | `proto:654` | grey | M |

### All libraries

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Header | "‹ Account", title with count beside it | app header, count on its own line, muted | `AdminPage.tsx` | see B4 | M |
| Search | 40px, filled, radius 12, icon | 37px, page colour, radius 8, no icon | `proto:635` | use `.field` with icon | M |
| Avatar | `--surface-2` | accent-soft | `proto:1908` | match | L |
| Cost line | 13px muted | 600 14px text colour | `proto:1914` | match | L |
| "⋯" button | 36px, borderless | 34px, bordered, sits mid-card | `proto:1917–1930` | top right, 36px | M |

### Sign in, reset password, accept invite

The closest match of any screen.

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Input text | 14px | 16px | `AuthShell.css:120` | keep (Q1) | — |
| Button | 14px, gap 7, `0 18` | 15px, gap 8, `0 16` | `AuthShell.css:180` | match | L |
| Eye stroke | 1.75 | 2 | `AuthShell.css:135` | 1.75 | L |

### Shared album (public)

| Element | Mock-up | Real | CSS | Suggested fix | Sev |
|---|---|---|---|---|---|
| Phone hero | from the top, brand over the photo, title 28px, "Shared by … · 4 items · dates" | header bar above, title 30px / −0.3, count only | `proto:1038–1064` | overlay the header | M |
| Phone grid | 2 across under the hero, floating download card | 2 across, toolbar with Select / Download | `proto:1079` | see Q9 | L |
| Desktop | grid fills the width | tiles stop short of the right edge with 6 items (test data) | — | none | — |

### Emails

Rendered from `backend/email_utils.py` without sending. Layout, colours, radii and copy structure match.

| Element | Mock-up | Real | Where | Suggested fix | Sev |
|---|---|---|---|---|---|
| Body / button text | 13.5 / 14px | 14 / 15px | `email_utils.py:152–181` | optional | L |
| Headings look heavier | Jost 600 | Jost is not available in mail, so it falls back to Futura, which renders bold | `_DISPLAY` | drop Futura from the stack if it bothers you | L |

---

## Questions: may be deliberate

| # | Difference | Question |
|---|---|---|
| Q1 | Inputs are 16px, mock 14px | Keep 16px to stop iOS zooming on focus? (Recommended: keep) |
| Q2 | Dates read "October 10, 2024", mock "10 October 2024 · Malmö"; viewer title is the date, mock the place | Change format and add the place? |
| Q3 | Extra: "Select" beside the item count, star/like badges on tiles, "Change date", "Your rating", Cost and Download on Library | Keep? |
| Q4 | Sheets have a ✕ instead of a Cancel button | Which do you want? |
| Q5 | Missing: notification settings, "Live Photos" sidebar item, "Suggested" and "Media types" in Albums, naming banner and "Not named yet" on People, map thumbnail in viewer info, picker filter chips | Build, or drop from the mock-up? |
| Q6 | Fold and collapse chevrons on upload cards | Part of the widget work in progress? |
| Q7 | Tools rows carry descriptions and a "Stuck upload waves" block; no icons or "whole library" card | Which is current? |
| Q8 | Read-only banner copy is longer than drawn | Shorten? |
| Q9 | Public album offers Select / Download all in a toolbar, mock a floating download card | Which? |
| Q10 | Viewer phone bar has 4 buttons, mock 7 | Intentional to keep it uncluttered? |
| Q11 | Sidebar and page wording: "Places and things", "Recently deleted", "Library and sharing" vs "Places", "Recently Deleted", "Library & sharing" | Which wording? |

## Not reported as gaps: work in progress elsewhere

- Viewer filmstrip.
- "Selecting while something runs" (five-action selection bar, foldable upload widget). The `padding-right: 46px` rows above touch this.
- "Waking up Keepsake" countdown (merged in #537, its own mock-up file).

## Not compared, or only by eye

- **Not compared:** the waking screen; the shared album's access-code, expired-link and static-snapshot screens (`shared-full-2/3`, `shared-static-2`); transient states of the delete dialog (checking, wrong password, inbox) and of upload resume and story screens beyond their shared components; loading and partial states.
- **Screenshots only, no measurements:** selection bar variants, floating buttons (the desktop Select pill and scroll-to-top were not captured), light theme, desktop Tools tabs, desktop sign-in.
- **Not tested:** Safari or a real iPhone (safe areas, `corner-shape`), hover and pressed states.

## A defect in the mock-up itself

Fixed: `.fbar` was defined twice in `keepsake-redesign.html`, and the filmstrip rule squashed the filter bar to 2px. The filmstrip one is now `.filmbar`. Comparisons here used the filter-bar rule.

## Suggested order

1. Bugs B1 and B2, then B3–B7.
2. S1–S4 (buttons): one small change to `index.css`, visible everywhere.
3. S6 (sheets).
4. S5, S7–S10, then the per-screen rows.
