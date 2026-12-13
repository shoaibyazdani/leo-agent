# LEO Motion

For the ten-second Telegram approval film with 3D felt and original sound, follow the [Studio 2.0 setup](studio/README.md) before opening LeoCinema.

Four seven-second Remotion compositions share the [LEO brand kit](../docs/brand/README.md). Inspect [the announcement](../docs/brand/announcement.png) and [homepage](../docs/brand/homepage.png) before making a new shot.

## First render

Use Node 22 or 24 and npm. From the extracted folder or repo root, keep `docs/brand` beside `motion`. The CLI reads the two PNGs from that folder. The first render may download Chrome Headless Shell.

```sh
cd motion
npm ci
npm run check
npm run studio
```

In Studio choose a composition and edit its props. For reproducible exports, save each brief as a JSON file in `presets/`. Run these examples from `motion/` in a second terminal.

```sh
npm run still -- LeoWide out/cover.png --frame=114
npm run render -- LeoWide out/approvals.mp4
npm run render -- LeoSquare out/review.mp4 --props=presets/review.json
npm run render -- LeoStory out/story.mp4
npm run render -- LeoCommand out/command.mp4 --props=presets/command.json
```

If browser downloads are restricted, append `--browser-executable=/absolute/path/to/chrome` to a render or still command. Use a Chromium build with WebGL2 and SwiftShader. Set `--concurrency=1` on small machines. Fonts ship with npm. There are no model keys, runtime network assets or live terminal calls.

## Choose a scene

| Composition | Size | Content |
| --- | --- | --- |
| LeoWide | 1920 × 1080 | Release header, hovering glass keys, five puppies and three timed checks |
| LeoSquare | 1080 × 1080 | Repositioned pack and keycaps for the feed |
| LeoStory | 1080 × 1920 | Vertical layout with a typed command |
| LeoCommand | 1920 × 1080 | Terminal demo beside the laptop artwork. The terminal types, waits and shows example output. The pack is still. |

The first three share `line1`, `line2`, `feature`, `accent` (mint, lilac or peach), `command` (Story only) and `clip`. LeoCommand takes `headline`, `command` and `result`. Use short copy. Confirm commands and product claims before publishing. Demo output is illustrative.

## How the pack moves

- `src/Brand.tsx` contains the palette, logo crop, glass, stitched paths and timed sparks.
- `src/Pack.tsx` projects the original felt artwork onto a subdivided Three.js surface. `src/rig.ts` defines the relief, head and paw movement, small staggered hops and check reveals at 1, 2 and 3 seconds. The front-facing texture retains the wool and shadows. It has no back views or simulated strands. Keep rotations small. Changing the PNG dimensions or crop breaks registration.
- `src/index.tsx` places the components, fits the headlines and declares the Studio controls. `src/Command.tsx` is a second layout. Keep time deterministic with frame / fps. The clips loop after 210 frames at 30 fps and have no audio.
- For a different story, provide a rendered lower scene in `docs/brand/` and set `clip` to its basename, e.g. `fetch.mp4`. This replaces the relief and sparks. Use a seamless 7-second, 30 fps, silent shot with black along its top edge and a roughly 3.09:1 frame (e.g. 3344 × 1082). Keep important action in the middle 75% for narrower crops. A Blender render with groomed fibers works here. A clip with the checklist baked in will still show a checklist even after a copy change.
- To change the timing, adjust the shader, sparks and composition duration together. For a new visual identity, create separate art and update the crop coordinates in Brand and Command.

## Review before sharing

Render stills at frames 0, 36, 96, 158 and 209. Inspect fur edges, headline spacing, the checklist, and phone crops. Play two cycles to check the seam. Use frame 114 as a reduced-motion poster. Commit reusable source and presets. Keep renders and dependencies out of Git.
