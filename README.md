# cube

A real-time 3D Rubik's Cube that runs in your terminal. It is a single Python file with no dependencies.

![A frame rendered by claude_cube.py, mid-way through a U turn](docs/screenshot.png)

The cube is drawn by a small software rasteriser. Each terminal cell holds two square pixels, using the `▀` half block with separate 24-bit foreground and background colours. That gives you a lit, perspective-correct cube with anti-aliased rounded stickers. Layer turns are animated. You can grab a sticker with the mouse and drag it to turn its layer.

## Run

```bash
python3 claude_cube.py              # 3×3
python3 cube4x4.py                  # 4×4
python3 claude_cube.py --size 5     # any size from 2 to 9
```

You need Python 3.8+ and a terminal with truecolor. Most modern terminals have it: kitty, WezTerm, iTerm2, GNOME Terminal, Alacritty, Windows Terminal (via WSL) and Termux. The mouse features also need SGR mouse reporting, which the same terminals support. Native Windows isn't supported, so use WSL there.

```bash
python3 claude_cube.py --snapshot   # print one frame without the interactive UI
python3 claude_cube.py --selftest   # run the logic tests
```

## Features

- **Drag to turn.** Grab any sticker and drag it. The program picks the layer and direction that best match your drag from the current viewing angle. Dragging a centre sticker turns the middle slice.
- **Free orbit.** Drag the background to spin the cube in any direction, including upside down. A flick keeps it spinning briefly. The scroll wheel zooms.
- **Controls relative to your view.** `r` always turns the face on your right, wherever the camera is. Typed algorithms work the same way.
- **Snap views.** The camera settles at angles where one face fills about 65% of the width and its neighbour 35%, with a gentle tilt so the top face shows a little. Left and right arrows walk around the cube in 8 stops. Up and down tip it 45° on screen, the same every press: ↑ once to look at the bottom, ↓ to tip back, or keep pressing to tumble it all the way round.
- **Peeks.** See the hidden sides without rotating the cube. *Edge* mode outlines the cube's silhouette with thin bands in the colours of the hidden stickers just behind each edge. *Face* mode floats each hidden face beside the cube, X-ray style.
- **Speedcubing timer.** Space scrambles the cube, and the timer starts on your first turn. It shows moves, TPS (turns per second), best time and a solve celebration.
- **Any size.** 2×2 up to 9×9 from the same engine. Big-cube notation works: inner layers (`2R`), wide turns (`Rw`, `3Rw`), and `M E S` turn all the inner layers.
- **Full notation.** Face turns, slices (`M E S`), wide turns (`Rw` or `r`), whole-cube rotations (`x y z`), primes and doubles. Press Enter to type a sequence such as `R U R' U'`.
- **Undo and redo**, a flat map of all six faces and a move history in the side panel.

## Controls

| Key | Action |
|-----|--------|
| `r u f l d b` | turn the face on your right / top / front / left / bottom / back clockwise |
| `R U F L D B` (shift) | the same turns counter-clockwise |
| `m e s` / `M E S` | middle slices (all inner layers on bigger cubes) |
| `2`–`9` then a face key | that inner layer, e.g. `2` `r` = `2R` |
| `w` then a face key | wide turn, e.g. `w` `r` = `Rw` (`3` `w` `r` = `3Rw`) |
| `x y z` / `X Y Z` | rotate the whole cube |
| mouse drag on a sticker | turn that layer |
| mouse drag elsewhere | orbit · wheel zooms |
| arrow keys | orbit (step between views in snap mode) |
| `g` | toggle snap views |
| `p` | cycle peeks: off → edges → faces |
| `a` | toggle anti-aliasing (smooth or crisp pixels) |
| `0` | reset the camera |
| `+` `-` | zoom |
| space | scramble and arm the timer |
| Enter | type a move sequence |
| Backspace / `Ctrl-Z` | undo |
| `Ctrl-Y` | redo |
| `Ctrl-N` | reset the cube |
| `[` `]` | slower / faster turns |
| Tab | hide the side panel |
| `?` | help |
| `q` | quit |

## How it works

- **Model.** There are 27 cubies with integer positions. Each sticker is keyed by the world direction it faces. A turn rotates the cubies in a layer by a quarter turn, so animating a turn just means drawing that layer rotated part of the way.
- **Renderer.** Faces are projected with perspective and filled triangle by triangle with a depth buffer. They are lit with Lambert shading plus a specular highlight. Sticker edges are anti-aliased by measuring each pixel's distance from a rounded rectangle.
- **Output.** Pairs of pixel rows become one row of `▀` cells. A colour escape code is only sent when the colour changes. Each frame is written in one go using synchronized output to avoid tearing.
- **Camera.** A quaternion trackball, so there is no gimbal lock and no limit on how far you can spin. Relative controls work out which cube face points right, up and toward you, then translate your move into the cube's own frame.
