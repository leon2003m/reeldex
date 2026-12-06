# Vendored frontend files

Nothing here is loaded from a CDN at runtime. Reproduce / verify with `scripts/fetch_vendor.sh`
(curl + tar only, no Node.js; it checks every file against `SHA256SUMS`, or rewrites it with
`GENERATE=1`).

| Files | Source | Version | License |
|---|---|---|---|
| `maplibre-gl-csp.js`, `maplibre-gl-csp-worker.js`, `maplibre-gl.css` | npm `maplibre-gl` (CSP build: no blob workers or inline code needed) | 5.24.0 | BSD-3-Clause (`maplibre-gl.LICENSE.txt`) |
| `pmtiles.js` | npm `pmtiles` (dist/pmtiles.js, global `pmtiles`) | 4.5.0 | BSD-3-Clause |
| `basemaps.js` | npm `@protomaps/basemaps` (dist/basemaps.js, global `basemaps`): Protomaps map style layers | 5.7.2 | BSD-3-Clause |
| `sprites/{light,dark}{,@2x}.{json,png}` | `protomaps/basemaps-assets`, commit `028c18f713baecad011301ff7a69acc39bcc2ae7` | v4 sprites | see that repo |
| `fullcalendar/global.js`, `fullcalendar/skeleton.css`, `fullcalendar/breezy/{global.js,theme.css}` | npm `fullcalendar` (vanilla bundle `all/global.js`, global `FullCalendar`, with its own date shim, no extra polyfill; `skeleton.css`; the `breezy` theme plugin and stylesheet; the theme's palette file is not used, `dates.css` maps its variables onto the app's tokens): the calendar on `/dates` | 7.1.4 | MIT (`fullcalendar/LICENSE.md`) |
| `fonts/Geist-Variable.woff2`, `fonts/GeistMono-Variable.woff2` | npm `geist` (dist/fonts/geist-sans, dist/fonts/geist-mono): the UI typefaces, loaded by `tokens.css` | 1.9.2 | SIL OFL 1.1 (`fonts/OFL-Geist.txt`) |
| `fonts/Noto Sans {Regular,Medium,Italic}/{0-255,256-511,512-767,7680-7935,8192-8447,8448-8703}.pbf` | same commit | Noto Sans (SIL OFL 1.1, `fonts/OFL.txt`) | OFL-1.1 |

Only the glyph ranges for Latin text, Latin Extended-A/B, Latin Extended Additional and general punctuation/currency are
included; characters outside them are not drawn on the basemap (the rest of the UI is unaffected).

The map data itself is a Protomaps PMTiles extract of OpenStreetMap data (see
`scripts/fetch_tiles.sh`); attribution is shown on the map.
