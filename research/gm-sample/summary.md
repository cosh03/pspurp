## Sample: 500 games, 467 analysed

Status: ok 467, error 28, too-big 4, dl-fail 1 

| Build kind | Games |
|---|---|
| VM | 315 (67 %) |
| exe-only | 121 (26 %) |
| YYC | 29 (6 %) |
| unknown | 1 (0 %) |
| no-gm-data | 1 (0 %) |

Of games with a data.win (344): VM 315 (92 %), YYC 29 (8 %)

| Bytecode (WAD) | VM | YYC |
|---|---|---|
| 13 | 1 | 0 |
| 14 | 1 | 0 |
| 15 | 11 | 0 |
| 16 | 42 | 0 |
| 17 | 260 | 29 |

| Runtime era (chunk heuristic) | VM | YYC |
|---|---|---|
| GMS1.x | 40 | 0 |
| 2.0–2.2 | 0 | 0 |
| 2.3.x | 111 | 8 |
| 2022.x–2023.x | 115 | 12 |
| 2024.x+ | 49 | 9 |

VM games, sizes (MB): data.win median 14.0 / p75 40.7 / p90 92.2; textures (TXTR) median 0.2 / p90 8.8; audio (AUDO) median 9.7 / p90 71.0

VM games with data.win < 16 MB: 164 (52 %); with textures < 8 MB and data.win < 24 MB: 192 (61 %)

Window size (VM): larger 110, <=1280x720 77, <=960x544 66, <=480x272 62

VM games using extensions (EXTN non-empty): 26 (8 %); shaders (SHDR non-empty): 151 (48 %)

No data.win: ('exe-only', 'exe', '') 58, ('exe-only', 'zip', '') 38, ('exe-only', 'exe', 'nsis') 19, ('exe-only', '7z/rar', '') 4, ('exe-only', 'zip', 'nsis') 2, ('unknown', 'other', '') 1, ('no-gm-data', 'zip', '') 1
