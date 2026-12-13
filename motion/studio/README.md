# Studio 2.0 · Telegram approvals

LeoCinema is a ten-second, 1200 × 1200 film at 30 fps. A macro wink pulls back to the puppy, the camera follows a Telegram request, and a confirmation closes the loop. The interaction is an illustrative demo. It never connects to Telegram or runs the command.

## Render locally

Start in motion/ with Node 22 or 24, a C++17 compiler, Bash, FFmpeg and Python 3. On macOS use the Xcode command line tools for C++. Allow about 4 GB of temporary space. No Blender or GPU required.

```sh
npm ci
npm run check
bash studio/prepare.sh
npm run still -- LeoCinema out/poster.png --frame=65
npm run render -- LeoCinema out/approvals-v2.mp4 --props=presets/cinema.json
```

Run prepare once before opening LeoCinema in Remotion Studio. Repeat only when the groom, timing or score changes. Use WORKERS=2 SIZE=1600 bash studio/prepare.sh for a lighter draft. The original compositions still work without this step.

## Make another episode

1. Copy presets/cinema.json. Keep the request, action and command short enough to fit one line. Set sound to false for a silent export. Check the actual approval flow before publishing.
2. Keep the wink and end pose registered. The CPU renderer in felt.cpp generates an ellipsoid puppet, curly fiber strands, camera movement, eye closure and delayed ear rotation. Each part has its own random seed to preserve strand placement. The character is designed for frontal shots. It uses procedural shading and shadows.
3. Edit Hero, Phone and Approval in src/Cinema.tsx for the next shot. The renderer supplies frames 0–106 and 247–299. Keep those ranges synchronized with the composition. The middle uses entirely editable interface graphics.
4. The original stereo cue in score.py is five bars at 120 BPM. A beat lasts 15 frames. Keep the click at frame 225 aligned with the approval touch.
5. Inspect frames 0, 12, 65, 120, 160, 202, 225, 238, 270 and 299. Review twice with sound and once muted. Check eye detail, card labels, camera direction, audio timing and the return to frame zero.

Generated PNGs and WAV live in docs/brand/cinema and are ignored by Git. Remove that folder when you finish to keep later Remotion bundles small. Keep generated films out of Git.
