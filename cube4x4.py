#!/usr/bin/env python3
"""A 4×4×4 cube in the terminal. The engine lives in claude_cube.py, which
handles any size from 2 to 9; this just starts it at 4×4.

    python3 cube4x4.py              play
    python3 cube4x4.py --snapshot   print one frame and exit

Inner layers: press 2 then a face key (2 r = 2R). Wide turns: w then a face
key (w r = Rw), or type moves with Enter: R 2R Rw 3Rw' x2.
"""

from claude_cube import main

if __name__ == "__main__":
    main(default_size=4)
