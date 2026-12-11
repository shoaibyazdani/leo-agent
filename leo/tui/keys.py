"""Incremental parsing of terminal input into key events.

A terminal delivers raw bytes: printable UTF-8, control characters, escape
sequences for special keys, and bracketed-paste payloads. This module turns
that stream into :class:`Key` values without touching a file descriptor, so it
is fully unit-testable and shared by the POSIX reader and the Windows fallback.

Chunking is the hard part: an escape sequence, a paste, or a multi-byte
character can be split across reads. The parser keeps a buffer and only emits
an event once the bytes are unambiguous. A lone ``ESC`` is ambiguous (it is
also the start of every sequence), so the terminal layer calls
:meth:`KeyParser.flush` after its read timeout, which resolves it into an Esc
key press.
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass, replace


#: Arrow-style keys that may arrive as ``CSI X`` (xterm) or ``SS3 X``.
_SIMPLE_CSI = {
    ord("A"): "up",
    ord("B"): "down",
    ord("C"): "right",
    ord("D"): "left",
    ord("H"): "home",
    ord("F"): "end",
}

#: ``CSI n ~`` parameter keys.
_TILDE_KEYS = {
    1: "home",
    2: "insert",
    3: "delete",
    4: "end",
    5: "pgup",
    6: "pgdn",
    7: "home",
    8: "end",
    11: "f1",
    12: "f2",
    13: "f3",
    14: "f4",
    15: "f5",
    17: "f6",
    18: "f7",
    19: "f8",
    20: "f9",
    21: "f10",
    23: "f11",
    24: "f12",
}

#: ``SS3 X`` keys (application cursor mode, F1-F4).
_SS3_KEYS = {
    ord("A"): "up",
    ord("B"): "down",
    ord("C"): "right",
    ord("D"): "left",
    ord("H"): "home",
    ord("F"): "end",
    ord("P"): "f1",
    ord("Q"): "f2",
    ord("R"): "f3",
    ord("S"): "f4",
}


def decode_modifier(value: int) -> tuple[bool, bool, bool]:
    """Decode an xterm modifier parameter into ``(shift, alt, ctrl)``.

    The parameter is ``1 + bitmask`` where bit 1 is Shift, bit 2 is Alt and
    bit 4 is Ctrl. ``0`` and ``1`` both mean "no modifier".
    """
    bits = max(0, int(value) - 1)
    return bool(bits & 1), bool(bits & 2), bool(bits & 4)


@dataclass(frozen=True)
class Key:
    """One input event.

    ``kind`` is ``"text"`` for literal input (one or more characters), ``"key"``
    for a named key, ``"paste"`` for a bracketed-paste payload, or ``"eof"``.
    For ``"text"`` the characters go into the composer in order; for ``"key"``
    ``name`` is the key name (``enter``, ``up``, ``backspace``, …) and the
    modifier flags say how it was pressed.
    """

    kind: str = "key"
    name: str = ""
    text: str = ""
    ctrl: bool = False
    shift: bool = False
    alt: bool = False

    def is_key(self, *names: str) -> bool:
        return self.kind == "key" and self.name in names

    def with_mods(self, *, ctrl: bool | None = None, shift: bool | None = None,
                  alt: bool | None = None) -> "Key":
        return replace(
            self,
            ctrl=self.ctrl if ctrl is None else ctrl,
            shift=self.shift if shift is None else shift,
            alt=self.alt if alt is None else alt,
        )


def text_key(text: str) -> Key:
    return Key(kind="text", text=text)


def key(name: str, *, ctrl: bool = False, shift: bool = False, alt: bool = False) -> Key:
    return Key(kind="key", name=name, ctrl=ctrl, shift=shift, alt=alt)


PASTE_START = b"\x1b[200~"
PASTE_END = b"\x1b[201~"
#: Guard against an unterminated paste (a stuck terminal) consuming memory.
MAX_PASTE_BYTES = 4 * 1024 * 1024
#: Guard against a nonsense escape sequence locking the parser.
MAX_SEQUENCE_BYTES = 64


def _modifier_key(name: str, shift: bool, alt: bool, ctrl: bool) -> Key:
    # Shift on a printable or navigation key is informational; Shift+Enter and
    # Shift+Tab are the ones the composer acts on.
    return Key(kind="key", name=name, ctrl=ctrl, shift=shift, alt=alt)


class KeyParser:
    """Feed bytes, receive :class:`Key` events. One parser per input stream."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._pasting: bytearray | None = None

    def feed(self, data: bytes, *, final: bool = False) -> list[Key]:
        if data:
            self._buf.extend(data)
        events: list[Key] = []
        while self._buf:
            if self._pasting is not None:
                marker = self._buf.find(PASTE_END)
                if marker < 0:
                    if len(self._buf) > MAX_PASTE_BYTES:
                        # Keep a bounded tail so the terminal can recover.
                        del self._buf[: len(self._buf) - MAX_PASTE_BYTES]
                    break
                payload = bytes(self._buf[:marker])
                del self._buf[: marker + len(PASTE_END)]
                self._pasting = None
                events.append(Key(kind="paste", text=payload.decode("utf-8", "replace")))
                continue

            first = self._buf[0]

            if first == 0x1B:  # ESC
                produced, consumed = self._parse_escape(final=final)
                if consumed == 0:
                    break  # wait for more bytes
                events.extend(produced)
                del self._buf[:consumed]
                continue

            if first in (0x0D, 0x0A):
                del self._buf[:1]
                events.append(key("enter"))
                continue
            if first == 0x09:
                del self._buf[:1]
                events.append(key("tab"))
                continue
            if first in (0x7F, 0x08):
                del self._buf[:1]
                events.append(key("backspace"))
                continue
            if first == 0x00:
                del self._buf[:1]
                events.append(key("space", ctrl=True))
                continue
            if 0x01 <= first <= 0x1A:
                # Ctrl+A..Ctrl+Z. Enter/tab/backspace were handled above.
                del self._buf[:1]
                events.append(key(chr(first + 0x60), ctrl=True))
                continue
            if 0x1C <= first <= 0x1F:
                del self._buf[:1]
                events.append(key({0x1C: "\\", 0x1D: "]", 0x1E: "^", 0x1F: "_"}[first], ctrl=True))
                continue

            # Printable UTF-8: decode exactly one code point.
            length = _utf8_length(first)
            if length == 0:  # invalid lead byte; drop it
                del self._buf[:1]
                continue
            if length > len(self._buf):
                if not final:
                    break
                # Broken/final truncated sequence: emit a replacement, drop one.
                del self._buf[:1]
                events.append(text_key("�"))
                continue
            raw = bytes(self._buf[:length])
            try:
                char = raw.decode("utf-8")
            except UnicodeDecodeError:
                del self._buf[:1]
                events.append(text_key("�"))
                continue
            del self._buf[:length]
            events.append(text_key(char))
        return events

    def flush(self) -> list[Key]:
        """Resolve pending ambiguity (a lone ESC) after a read timeout."""
        if not self._buf:
            return []
        if self._buf == b"\x1b":
            self._buf.clear()
            return [key("esc")]
        return self.feed(b"", final=True)

    # ------------------------------------------------------------------
    def _parse_escape(self, *, final: bool) -> tuple[list[Key], int]:
        """Parse one escape sequence. Returns ``(events, bytes_consumed)``.

        ``0`` consumed means "incomplete, wait for more bytes".
        """
        buf = self._buf
        if len(buf) == 1:
            if not final:
                return [], 0
            return [key("esc")], 1

        second = buf[1]
        if second == ord("["):  # CSI
            final_index = _find_csi_final(buf, start=2)
            if final_index is None:
                if len(buf) > MAX_SEQUENCE_BYTES:
                    return [], 1  # drop the ESC, let the rest parse as text
                return [], 0
            final_byte = buf[final_index]
            params = bytes(buf[2:final_index])
            consumed = final_index + 1
            if final_byte == ord("~"):
                return self._tilde_sequence(params), consumed
            if final_byte == ord("u"):
                return self._csi_u(params), consumed
            if final_byte in _SIMPLE_CSI:
                name = _SIMPLE_CSI[final_byte]
                shift, alt, ctrl = _split_params(params)
                return [_modifier_key(name, shift, alt, ctrl)], consumed
            if final_byte == ord("Z"):
                return [key("tab", shift=True)], consumed
            # Mouse reports and other unknown CSI: consume, emit nothing.
            return [], consumed

        if second == ord("O"):  # SS3
            if len(buf) < 3:
                if not final:
                    return [], 0
                return [key("esc")], 1
            third = buf[2]
            if third in _SS3_KEYS:
                return [key(_SS3_KEYS[third])], 3
            return [], 3

        # Alt+<char>: decode one UTF-8 code point after the ESC.
        rest = bytes(buf[1:])
        length = _utf8_length(rest[0])
        if length == 0:
            return [key("esc")], 1
        if len(rest) < length:
            if not final:
                return [], 0
            return [key("esc")], 1
        try:
            char = rest[:length].decode("utf-8")
        except UnicodeDecodeError:
            return [key("esc")], 1
        if char in ("\r", "\n"):
            return [key("enter", alt=True)], 1 + length
        if char == "\t":
            return [key("tab", alt=True)], 1 + length
        return [Key(kind="text", text=char, alt=True)], 1 + length

    def _tilde_sequence(self, params: bytes) -> list[Key]:
        parts = params.split(b";") if params else [b""]
        try:
            code = int(parts[0]) if parts[0] else 0
        except ValueError:
            return []
        # modifyOtherKeys: ESC [ 27 ; modifiers ; keycode ~
        if code == 27 and len(parts) >= 3:
            try:
                modifier = int(parts[1])
                keycode = int(parts[2])
            except ValueError:
                return []
            shift, alt, ctrl = decode_modifier(modifier)
            name = _code_to_key_name(keycode)
            if name:
                return [_modifier_key(name, shift, alt, ctrl)]
            return []
        if code == 200:
            self._pasting = bytearray()
            return []
        if code == 201:
            return []
        name = _TILDE_KEYS.get(code)
        if name is None:
            return []
        shift, alt, ctrl = _split_params(parts[1] if len(parts) > 1 else b"")
        return [_modifier_key(name, shift, alt, ctrl)]

    def _csi_u(self, params: bytes) -> list[Key]:
        parts = params.split(b";") if params else [b""]
        try:
            code = int(parts[0]) if parts[0] else 0
        except ValueError:
            return []
        modifier = 1
        if len(parts) > 1 and parts[1]:
            try:
                modifier = int(parts[1])
            except ValueError:
                modifier = 1
        shift, alt, ctrl = decode_modifier(modifier)
        name = _code_to_key_name(code)
        if name:
            return [_modifier_key(name, shift, alt, ctrl)]
        if code >= 32:
            try:
                char = chr(code)
            except ValueError:
                return []
            # Ctrl+letter reported as a code point: surface it as the control
            # key the composer understands.
            if ctrl and char.isalpha():
                return [key(char.lower(), ctrl=True)]
            return [Key(kind="text", text=char, shift=shift, alt=alt)]
        return []


def _code_to_key_name(code: int) -> str | None:
    return {
        13: "enter",
        9: "tab",
        27: "esc",
        127: "backspace",
        32: "space",
    }.get(code)


def _split_params(params: bytes) -> tuple[bool, bool, bool]:
    """Modifiers from a bare CSI parameter list (``b"1;2"`` means Shift)."""
    if b";" not in params:
        return False, False, False
    try:
        modifier = int(params.rsplit(b";", 1)[1])
    except ValueError:
        return False, False, False
    return decode_modifier(modifier)


def _find_csi_final(buf: bytearray, start: int) -> int | None:
    """Index of the final byte of a CSI sequence, or None if incomplete."""
    limit = min(len(buf), start + MAX_SEQUENCE_BYTES)
    for index in range(start, limit):
        if 0x40 <= buf[index] <= 0x7E:
            return index
    return None


def _utf8_length(first: int) -> int:
    if first < 0x80:
        return 1
    if 0xC2 <= first <= 0xDF:
        return 2
    if 0xE0 <= first <= 0xEF:
        return 3
    if 0xF0 <= first <= 0xF4:
        return 4
    return 0
