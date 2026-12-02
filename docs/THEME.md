# PSPURP pixel theme

One pixel-art look is shared by the desktop app, the PSP cover launcher
([cosh03/pspurp-launcher](https://github.com/cosh03/pspurp-launcher)) and the HOME-menu plugin
([cosh03/pspurp-menu](https://github.com/cosh03/pspurp-menu)). The players' error screens use the same colours.

## Where it lives

The theme source is a small folder, `pspurp-theme`, that is being folded into this repository as **`theme/`**
(owner decision): it has no repository of its own. Until the move is done it is kept next to the PSP sources.
Its contents:

| File | What it is |
|---|---|
| `theme.json` | The single source of truth: dark and light palettes, font roles, spacing. |
| `gen.py` | Generator. `gen.py` prints the targets, `gen.py --write` writes them. |
| `fonts/` | Press Start 2P and Pixel Operator TTFs with their licence files. |

`gen.py --write` produces:

- `src/theme.h` in **pspurp-launcher** and **pspurp-menu**: `TH_<MODE>_<NAME>_RGB` (0xRRGGBB) and `_565` (PSP
  RGB565) for every colour, short `TH_<NAME>` aliases for the dark palette (the PSP uses dark only), and
  `TH_<SPACING>` constants;
- `pspurp/ui/theme_tokens.py` in this app (`DARK`, `LIGHT`, fonts, spacing).

The generated files are committed in each repository; edit `theme.json` and regenerate, never the outputs. When
the folder moves to `theme/`, the generator's target paths become relative to a checkout layout where the
launcher and menu repositories sit next to this one.

## Palette

| Token | Dark | Light | Use |
|---|---|---|---|
| `bg` | `#12121E` | `#F3F0FA` | Window / screen background |
| `surface` | `#1A1A2B` | `#FFFFFF` | Panels, cards |
| `bar_bg` | `#2C2C3E` | `#E2DCF0` | Title and status bars |
| `edge` | `#9668E2` | `#7A4FD0` | Pixel borders |
| `text` | `#ECECF2` | `#1C1830` | Main text |
| `text2` | `#BFBFCB` | `#3E3A55` | Secondary text |
| `dim` | `#9292A4` | `#5E5A76` | Hints, disabled |
| `sel` | `#42306E` | `#E2D6FB` | Selection background |
| `accent` | `#C49CFF` | `#6A3BC8` | Accent, focus |
| `shadow` | `#000000` | `#C7BEDD` | Drop shadow (2 px offset) |
| `warn` | `#FFAA5A` | `#B35C00` | Warnings |
| `error` | `#FF6B81` | `#C2253F` | Errors |
| `ok` | `#7CD992` | `#237A3A` | Success |

Spacing (px): border 1, frame 2, shadow offset 2, padding 8, gap 4, row height 19.

## Fonts

| Role | Font | Size | Licence |
|---|---|---|---|
| Wordmark, headers, badges | [Press Start 2P](https://fonts.google.com/specimen/Press+Start+2P) by CodeMan38 | 8 px | SIL OFL 1.1 |
| PSP UI text / titles | [Pixel Operator](https://www.dafont.com/pixel-operator.font) (regular, bold) by Jayvee Enaguas | 16 px | CC0 1.0 |
| PSP hints, counters | Pixel Operator 8 | 8 px | CC0 1.0 |
| HOME menu plugin | built-in 8x8 bitmap font (`pspurp-menu/src/font8x8.c`, ASCII) | 8 px | — |

The launcher bakes the TTFs into a 1-bit atlas with `tools/bakefont.sh`. The app ships Press Start 2P and Pixel
Operator in `pspurp/assets/fonts/` with their licence texts.

## Licence

The theme itself (`theme.json`, `gen.py` and the generated `theme.h` / `theme_tokens.py`) is Copyright (c) 2026
PSPURP contributors, MIT licence, so the MIT launcher and HOME-menu plugin can use it as well as this GPL app.
The fonts keep their own licences (table above).
