# Glasshouse: one design for the whole web app

Approved on 25 December 2026, from a mockup in day and night colours.

## Intent

Give the console, client dashboard, shop and status page one design of their own. A greenhouse suits a product called Tomato: teams hang on a vine, and each tomato ripens as its budget is used.

## Goals

- Every page uses the same glass sheets, type, colours and controls.
- The 3D shows a fact, the share of a budget that is used, and the page says the same in text.
- Figures never wait for the 3D code.
- Sign-in, API calls, keyboard use, reduced motion and small screens work as before.

## Non-goals

- New features, new API routes or new figures.
- A theme switch. Day or night follows the device setting, and nothing is stored.
- Tailwind or any second CSS framework.

## Anti-goals

- Decoration that makes a table harder to read, or motion that does not answer a person or show a fact.
- Copied code whose licence does not allow it in a public repository.

## Approaches considered

1. Restyle with ready-made component kits. Fast, but the kits need Tailwind, and the result looks like other sites.
2. A 3D scene as the whole interface. Striking, but tables of requests and money must be quick to read and work without WebGL.
3. **Chosen:** plain glass panes for the data, and one 3D idea, the tomato, at the door, on the overview and on the client page.

## Libraries

"Plugins" in the request means libraries of the web app.

| Library | Part |
|---|---|
| React Three Fiber | The vine, the tomato at the door and on the client page, and the provider picture |
| GSAP | The fruit growing once, and the route replay |
| Framer Motion | Drawers, the markers that slide in the menu and the period buttons |
| React Bits | The counting total (CountUp) |
| ThreeUI | The water drops at the door (Condensation, MIT) |
| Aceternity UI | Ideas only: the sliding marker and the button that shows it is busy. Its licence does not allow its source to be redistributed, and this repository is public |
| Hugeicons | Menu icons (free set, MIT) |
