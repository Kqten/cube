# Terminal Rubik's Cube

Interactive 3×3 cube in the terminal — chunky 3D view, orbit with arrow keys, silhouette peeks.

## Run

```bash
python3 rubiks.py
```

Preview without the interactive UI:

```bash
python3 rubiks.py --test
# or:
cat demo.ansi   # after generating via --test / scramble in-app
```

Needs a terminal with color (truecolor preferred). Stickers are `█` blocks with dark grooves between them so the cube reads as three faces.

## Controls

| Key | Action |
|-----|--------|
| `u r f d l b` | CW face turns |
| `U R F D L B` | CCW turns |
| `← → ↑ ↓` | orbit the view |
| `0` | reset camera |
| `2` then face | 180° |
| `s` | scramble |
| `n` | reset cube |
| `v` | toggle 3D / net |
| `m` | type moves (`R U R' U'`) |
| `h` | help |
| `q` | quit |

Hidden faces on the silhouette (e.g. L on the left, B on the back of U) show as thin color peeks for edge cubies only.
