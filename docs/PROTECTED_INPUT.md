# Protected input: one channel for secrets a tool needs

LEO sometimes needs a credential that must never reach the model, a
transcript, a tool record, a log or memory. The owner's `sudo` password is the
first real consumer; a secret request from clarify uses the same channel.

## The channel

`leo/security/protected_input.py`

| piece | guarantee |
|---|---|
| `request_secret(prompt=..., purpose=...)` | Tool code asks the surface for one secret. Raises `ProtectedInputUnavailable` when the surface has no protected prompt - never a plaintext fallback. |
| `set_protected_requester()` / `reset_...()` | A transport installs a requester around its turn only. Chat channels, scheduled runs, subagents and unattended work have none. |
| `SecretValue` | Bytes live in a mutable buffer. `str()`, `repr()`, f-strings and `%s` return `[REDACTED]`; `destroy()` overwrites the buffer. It has no JSON form. |

The value moves from the human's prompt straight to the tool that asked. It
is never a tool argument (the model cannot supply it), never a tool result
(the model never sees it), and never an event payload (the stream carries the
prompt text only). The clarify envelope carries `secret: true` for these
requests, but `ask_operator` itself has no secret mode: its answer is returned
to the model as a tool result, which is exactly what a secret must avoid.

## Sudo elevation

`run_as_admin` (`leo/tools/elevation_tools.py`) runs one approved command with
administrator privileges:

1. The normal executor gate applies: HIGH risk, an approval card naming the
   command, one-shot approval consumption, credential-shaped command text
   refused before it is recorded, and a refusal for delegated agent work.
2. The tool asks the owner for the password through the protected prompt. The
   prompt names the command; it never contains a credential.
3. `leo/security/elevation.py` runs one `sudo` invocation on a pseudo-terminal
   with echo disabled (if echo cannot be disabled, the elevation is refused):
   - `sudo -k` first: a cached timestamp is dropped, so nothing is reused
     silently;
   - `-S -p ''`: the password is read from the PTY, with no prompt text, and
     the secret is wiped as soon as it has been written;
   - the command runs as `/bin/sh -c 'exec 0</dev/null; <command>'`, so the
     elevated child can never read the buffered password;
   - a root-side watchdog signals the whole process group at the deadline
     (the unprivileged parent cannot reliably stop a root child), and the
     parent's own TERM/KILL is only the backstop;
   - output is drained with a hard per-stream cap (a spewing command cannot
     exhaust memory);
   - `sudo -k` again in `finally`.
4. A wrong password runs nothing and yields a generic authentication failure.
   Output is capped per stream. It is not redacted against the password
   afterwards: LEO wipes the secret as soon as it is written, so there is
   nothing left to redact with. The password cannot reach the output by
   construction -- terminal echo is off, it is never in argv or the
   environment, and the elevated command's stdin is `/dev/null`.

One password, one command. There is no stored credential and no long-lived
elevation.

## Surfaces

| surface | protected prompt | notes |
|---|---|---|
| Ink TUI (`leo --tui`) | masked overlay | reuses `clarify.request`/`clarify.respond` with `secret: true`; the answer is never published |
| terminal TUI (`leo chat`, full screen) | masked modal | drawn by the TUI; bounded buffer, cleared when the prompt closes. The line-mode fallback (pipes, injected input) has no protected prompt and refuses |
| web dashboard / Electron desktop | `secret.request` SSE frame + `POST /secret/respond` | origin-guarded, operator principals only, one-shot, 8 pending requests cap, no echo on errors |
| WhatsApp / Telegram / other chat channels | none | `run_as_admin` refuses; a password is never accepted in chat |
| scheduled or delegated work | none | refuses |

The executor refuses `run_as_admin` before an approval card exists when the
turn has no protected prompt or runs in delegated work, so the owner is never
asked to approve an elevation that could not proceed.

## Limits (what is not claimed)

- The loopback API is trusted like every other local route; a process running
  as the owner, or a compromised renderer, could read what is typed.
- The password exists in memory while it is used. LEO wipes its own buffer
  immediately after writing it to the PTY, but `sudo` itself holds it while it
  authenticates - that window is unavoidable and short. LEO never persists,
  records, logs or forwards it.
- The PTY is the protected prompt's transport, not a sandbox: `sudo` still
  decides the policy (and may be configured NOPASSWD).
- The channel covers sudo on POSIX. Windows has no `sudo` equivalent here, so
  the tool refuses there.
