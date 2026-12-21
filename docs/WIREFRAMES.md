# Wireframes — ShortLink

Server-rendered Jinja2 + HTMX + Tailwind. Mobile-friendly, clean, light/dark aware. Wireframes are low-fidelity; the agent chooses spacing and colors but must keep structure and element names.

## 1. Landing page `/`

```
┌──────────────────────────────────────────────────────────┐
│ ShortLink                               [Log in] [Sign up]│
├──────────────────────────────────────────────────────────┤
│                                                          │
│        Shorten links. Track clicks. Stay in control.     │
│                                                          │
│   ┌──────────────────────────────────┐  ┌────────────┐   │
│   │ Paste a long URL…                │  │  Shorten   │   │
│   └──────────────────────────────────┘  └────────────┘   │
│   (Clicking "Shorten" while logged out → login page)     │
│                                                          │
│     ⚡ Fast redirects    📊 Click analytics    ⏱ Expiry   │
└──────────────────────────────────────────────────────────┘
```

## 2. Register / Login `/register`, `/login`

```
┌─────────────────────────────┐
│        Log in               │
│  Email    [______________]  │
│  Password [______________]  │
│  [ Log in ]                 │
│  No account? Sign up        │
│  (inline error area)        │
└─────────────────────────────┘
```

## 3. Dashboard `/dashboard`

```
┌────────────────────────────────────────────────────────────────────┐
│ ShortLink     Dashboard                         user@mail.com [Log out]│
├────────────────────────────────────────────────────────────────────┤
│ Create new link                                                    │
│ Long URL  [https://example.com/very/long/path…            ]        │
│ Alias (optional) [my-link ]   Expires (optional) [ date/time ]     │
│                                                  [ Create link ]   │
│ ✔ Created: https://sho.rt/aB3xK9Q   [Copy]                         │
├────────────────────────────────────────────────────────────────────┤
│ Your links          Search [_________]  Status [All ▾]             │
│ ┌───────────┬──────────────────────┬────────┬────────┬───────────┐ │
│ │ Short     │ Original             │ Clicks │ Status │ Actions   │ │
│ ├───────────┼──────────────────────┼────────┼────────┼───────────┤ │
│ │ /aB3xK9Q  │ https://example.c…   │ 1,204  │ Active │ Copy Stats│ │
│ │           │                      │        │        │ Disable Del│ │
│ │ /promo    │ https://shop.com/…   │ 87     │Expired │ Copy Stats│ │
│ │ /old1     │ https://blog.io/…    │ 12     │Disabled│ Enable Del│ │
│ └───────────┴──────────────────────┴────────┴────────┴───────────┘ │
│                                         ‹ Prev   Page 1/5   Next › │
└────────────────────────────────────────────────────────────────────┘
```

Behaviors: create form submits via HTMX and prepends the new row. Disable/Enable toggles inline. Delete asks for confirmation (modal or `hx-confirm`). Status badges: Active (green), Disabled (gray), Expired (amber).

## 4. Link analytics `/dashboard/links/{code}`

```
┌────────────────────────────────────────────────────────────────┐
│ ← Back   /aB3xK9Q  →  https://example.com/very/long/path…      │
│ Status: Active   Created: 2026-12-01   Expires: never          │
├────────────────────────────────────────────────────────────────┤
│  Total clicks: 1,204     Last 7 days: 310     Last click: 2m ago│
│  Range: [7d] [30d]                                              │
│  Clicks per day                                                 │
│   ▂▃▅▇▅▃▂▄▆█▅▃  (simple bar chart, inline SVG or Chart.js CDN)  │
├────────────────────────────────────────────────────────────────┤
│ Recent clicks                                                   │
│  Time (UTC)           Referrer              User agent          │
│  2026-12-21 10:02     twitter.com           Chrome / macOS      │
│  2026-12-21 09:58     (direct)              Safari / iOS        │
├────────────────────────────────────────────────────────────────┤
│ [ Edit expiry ]  [ Disable ]  [ Delete ]                        │
└────────────────────────────────────────────────────────────────┘
```

## 5. Error pages (public)

```
404  "This short link doesn't exist."     [Go home]
410  "This link has expired or was disabled by its owner."   [Go home]
429  "Too many requests. Try again in a minute."
```

## 6. UI rules

- Empty states: "You haven't created any links yet."
- All forms show field-level validation errors inline.
- Buttons disable during submit; show a spinner via HTMX indicators.
- Accessible: labels, focus states, sufficient contrast, keyboard navigable.
