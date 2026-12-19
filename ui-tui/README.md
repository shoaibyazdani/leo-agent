# leo-tui

The Tier-2 full-screen frontend: Node + React + Ink, run as its own process by
`leo --tui` (`--ink` on `leo tui`). It is a client of LEO's local API and never
imports the Python package.

```sh
npm install
npm run build      # dist/index.mjs
npm start          # needs a running `leo serve`
npm run dev        # rebuild on change
npm test           # node --test on the pure theme bridge
npm run typecheck
```

Environment forwarded by the Python launcher:

| Variable | Meaning |
|---|---|
| `LEO_TUI_API_URL` | local API base URL (default `http://127.0.0.1:8765`) |
| `LEO_TUI_PROTOCOL` | gateway protocol version |
| `LEO_TUI_CONVERSATION` | conversation id to resume |
| `LEO_TUI_MODEL`, `LEO_TUI_PROVIDER` | launch-time display hints |
| `LEO_TUI_CWD` | working directory shown in the header |
| `LEO_API_TOKEN` | forwarded when the server requires a bearer token |

The protocol is documented in `docs/TUI_TIER2.md`; the Python side lives in
`leo/gateway/tui_protocol.py`, `leo/interfaces/tui_routes.py` and
`leo/tui/ink.py`.
