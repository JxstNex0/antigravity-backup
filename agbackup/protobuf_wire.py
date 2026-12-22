"""Pure-Python protobuf wire-format helpers for Antigravity summary caches.

Handles:
1. Reading, merging, and writing `agyhub_summaries_proto.pb` (a map<string, bytes>
   encoded as repeated field 1 entries `{ 1: conversation_id, 2: raw_summary }`).
2. Lossless wire-level URI/path rewriting inside `raw_summary` blobs when a
   project is restored to a different folder path or machine.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple


WIRE_VARINT = 0
WIRE_64BIT = 1
WIRE_LEN = 2
WIRE_32BIT = 5


class ProtobufWireError(ValueError):
    """Raised when bytes cannot be cleanly parsed as protobuf wire format."""


def read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    """Decode an unsigned base-128 varint starting at `pos`."""
    val = 0
    shift = 0
    length = len(buf)
    while pos < length:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ProtobufWireError("Varint exceeds 10 bytes")
    raise ProtobufWireError("Truncated varint")


def encode_varint(val: int) -> bytes:
    """Encode a non-negative integer as a base-128 varint."""
    if val < 0:
        # Protobuf encodes negative int32/int64 as 10-byte two's complement
        val &= (1 << 64) - 1
    out = bytearray()
    while True:
        chunk = val & 0x7F
        val >>= 7
        if val:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def encode_field(field_num: int, wire_type: int, raw_value: bytes) -> bytes:
    """Encode a single protobuf field back to wire bytes."""
    tag = encode_varint((field_num << 3) | wire_type)
    if wire_type == WIRE_LEN:
        return tag + encode_varint(len(raw_value)) + raw_value
    return tag + raw_value


def parse_wire_fields(buf: bytes) -> List[Tuple[int, int, bytes]]:
    """Parse all top-level protobuf fields from `buf`.

    Returns list of `(field_num, wire_type, raw_value_bytes)` where:
    - For WIRE_VARINT: `raw_value_bytes` is the exact varint byte slice.
    - For WIRE_64BIT / WIRE_32BIT: the exact 8 or 4 bytes.
    - For WIRE_LEN: the payload bytes (without the length prefix).
    """
    pos = 0
    length = len(buf)
    fields: List[Tuple[int, int, bytes]] = []
    while pos < length:
        tag, pos = read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 7
        if field_num <= 0:
            raise ProtobufWireError(f"Invalid field number {field_num}")
        if wire_type == WIRE_VARINT:
            start = pos
            _, pos = read_varint(buf, pos)
            fields.append((field_num, wire_type, buf[start:pos]))
        elif wire_type == WIRE_64BIT:
            if pos + 8 > length:
                raise ProtobufWireError("Truncated 64-bit field")
            fields.append((field_num, wire_type, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == WIRE_LEN:
            ln, pos = read_varint(buf, pos)
            if pos + ln > length:
                raise ProtobufWireError("Truncated length-delimited field")
            fields.append((field_num, wire_type, buf[pos : pos + ln]))
            pos += ln
        elif wire_type == WIRE_32BIT:
            if pos + 4 > length:
                raise ProtobufWireError("Truncated 32-bit field")
            fields.append((field_num, wire_type, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ProtobufWireError(f"Unsupported wire type {wire_type}")
    return fields


def encode_wire_fields(fields: Sequence[Tuple[int, int, bytes]]) -> bytes:
    """Re-encode parsed wire fields into bytes."""
    parts = [encode_field(fn, wt, val) for fn, wt, val in fields]
    return b"".join(parts)


def parse_agyhub_summaries_pb(data: bytes) -> Tuple[Dict[str, bytes], List[Tuple[int, int, bytes]]]:
    """Parse `agyhub_summaries_proto.pb`.

    Returns `(entries_by_conv_id, other_fields)` so unknown top-level fields
    are preserved verbatim on write.
    """
    if not data:
        return {}, []
    fields = parse_wire_fields(data)
    entries: Dict[str, bytes] = {}
    other_fields: List[Tuple[int, int, bytes]] = []
    for fn, wt, val in fields:
        if fn == 1 and wt == WIRE_LEN:
            try:
                sub = parse_wire_fields(val)
                key: Optional[str] = None
                payload: Optional[bytes] = None
                for sfn, swt, sval in sub:
                    if sfn == 1 and swt == WIRE_LEN:
                        key = sval.decode("utf-8")
                    elif sfn == 2 and swt == WIRE_LEN:
                        payload = sval
                if key is not None and payload is not None:
                    entries[key] = payload
                    continue
            except (ProtobufWireError, UnicodeDecodeError):
                pass
        other_fields.append((fn, wt, val))
    return entries, other_fields


def encode_agyhub_summaries_pb(
    entries: Dict[str, bytes],
    other_fields: Sequence[Tuple[int, int, bytes]] = (),
) -> bytes:
    """Encode `(conversation_id -> raw_summary)` map back into `agyhub_summaries_proto.pb`."""
    out_fields: List[Tuple[int, int, bytes]] = []
    for cid, raw_summary in entries.items():
        if not raw_summary:
            continue
        entry_bytes = encode_wire_fields(
            [
                (1, WIRE_LEN, cid.encode("utf-8")),
                (2, WIRE_LEN, raw_summary),
            ]
        )
        out_fields.append((1, WIRE_LEN, entry_bytes))
    out_fields.extend(other_fields)
    return encode_wire_fields(out_fields)


def _is_printable_text(data: bytes) -> bool:
    """Return True if `data` is clean UTF-8 text (no binary control bytes)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    for ch in text:
        code = ord(ch)
        if code < 32 and ch not in ("\t", "\n", "\r"):
            return False
    return True


def rewrite_uris_in_protobuf(
    blob: bytes,
    replacements: Sequence[Tuple[str, str]],
) -> bytes:
    """Losslessly rewrite URI/path strings inside a protobuf wire message.

    Updates varint length prefixes at every nesting level. If a segment cannot
    be safely parsed as either printable UTF-8 text or a valid submessage,
    it is left untouched.
    """
    if not blob or not replacements:
        return blob

    byte_repls = [(old.encode("utf-8"), new.encode("utf-8")) for old, new in replacements if old and old != new]
    if not byte_repls:
        return blob

    def contains_any(buf: bytes) -> bool:
        return any(old_b in buf for old_b, _ in byte_repls)

    if not contains_any(blob):
        return blob

    def rewrite_message(buf: bytes, depth: int = 0) -> bytes:
        if depth > 16 or not contains_any(buf):
            return buf
        try:
            fields = parse_wire_fields(buf)
        except ProtobufWireError:
            return buf

        changed = False
        new_fields: List[Tuple[int, int, bytes]] = []
        for fn, wt, val in fields:
            if wt == WIRE_LEN and contains_any(val):
                if _is_printable_text(val):
                    new_val = val
                    for old_b, new_b in byte_repls:
                        if old_b in new_val:
                            new_val = new_val.replace(old_b, new_b)
                    if new_val != val:
                        changed = True
                        val = new_val
                else:
                    # Try recursive submessage rewrite
                    rewritten = rewrite_message(val, depth + 1)
                    if rewritten != val:
                        changed = True
                        val = rewritten
            new_fields.append((fn, wt, val))

        return encode_wire_fields(new_fields) if changed else buf

    return rewrite_message(blob)
