# PSPURP brand set

The PSPURP logo is a pixel-art phoenix with a pixel "PSPURP" wordmark.
Phoenix painted with Gemini, pixel-edited by the PSPURP team.

## Files

| File | Size | Use |
|---|---|---|
| `phoenix-16.png`, `phoenix-32.png`, `phoenix-48.png` | 16, 32, 48 px | Hand-made small sizes (favicons, tiny icons, menus) |
| `phoenix-64.png` | 64 px | The master phoenix (transparent) |
| `phoenix-64-on-dark.png` | 64 px | The master on the brand background |
| `phoenix-128.png`, `phoenix-256.png`, `phoenix-512.png` | 2x, 4x, 8x | Integer upscales of the 64 |
| `pspurp-logo-horizontal.png` (+ `-2x`) | 284x64 (568x128) | Phoenix + wordmark + tagline, side by side |
| `pspurp-logo-stacked.png` (+ `-2x`) | 218x110 (436x220) | Phoenix above the wordmark + tagline |
| `phoenix-painting-2048.png` | 2048 px | The source painting; only for big art, prefer the pixel art |
| `social-preview-1280x640.png` | 1280x640 | GitHub social preview (lockup at 4x on the background) |
| `phoenix-FINAL-64.npy`, `lockup.py` | | Palette-indexed master and the script that builds the lockups |

The app icons in `pspurp/assets/` are generated from this folder by `packaging/make_icon.py`.

## Palette

| Colour | Hex |
|---|---|
| Background | `#0b0a12` |
| Wordmark "PSP" | `#d8c6ff` |
| Wordmark "URP" | `#8f5cff` |
| Wordmark shadow | `#4a2a8a` |
| Tagline | `#7b3fe4` |

## Rules

- Scale only by **integer factors with nearest-neighbour** (2x, 3x, 4x ...). Never smooth or fractional scaling.
- For a size that is not an integer multiple, use the largest integer scale that fits and pad the rest.
- Place it on transparency or on the `#0b0a12` background.
- Use a hand-made size (16/32/48/64) when one matches instead of scaling another size.
