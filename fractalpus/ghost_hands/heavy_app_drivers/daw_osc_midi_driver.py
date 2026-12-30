"""DAW OSC 1.0, SMF Type 0/1 MIDI, and ReaScript driver (pure stdlib).

Implements RFC-compliant OSC 1.0 message/bundle encoding & decoding, real UDP
loopback verification on ``127.0.0.1``, Standard MIDI File generation/header
parsing, ReaScript Lua/Python generators, and non-intrusive DAW probing.
"""

from __future__ import annotations

import shutil
import socket
import struct
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

WINDOWS_CREATE_NO_WINDOW = 0x08000000

OscArg = int | float | str | bytes


def _pad4(raw: bytes) -> bytes:
    """Null-pad bytes to a 4-byte boundary."""
    rem = len(raw) % 4
    if rem == 0:
        return raw
    return raw + (b"\x00" * (4 - rem))


def _encode_osc_string(value: str) -> bytes:
    return _pad4(value.encode("utf-8") + b"\x00")


def _read_osc_string(data: bytes, offset: int) -> tuple[str, int]:
    end = data.find(b"\x00", offset)
    if end == -1:
        raise ValueError("Unterminated OSC string")
    text = data[offset:end].decode("utf-8")
    next_offset = (end + 4) & ~3
    if next_offset > len(data):
        raise ValueError("Truncated OSC string padding")
    return text, next_offset


def encode_osc_message(address: str, *args: OscArg) -> bytes:
    """Encode an RFC-compliant OSC 1.0 message."""
    if not address.startswith("/"):
        raise ValueError(f"OSC address must start with '/', got {address!r}")

    type_tags: list[str] = [","]
    payload_parts: list[bytes] = []

    for arg in args:
        if isinstance(arg, bool):
            raise TypeError("OSC 1.0 arguments must be int, float, str, or bytes (not bool)")
        if isinstance(arg, int):
            type_tags.append("i")
            payload_parts.append(struct.pack(">i", arg))
        elif isinstance(arg, float):
            type_tags.append("f")
            payload_parts.append(struct.pack(">f", arg))
        elif isinstance(arg, str):
            type_tags.append("s")
            payload_parts.append(_encode_osc_string(arg))
        elif isinstance(arg, (bytes, bytearray)):
            blob = bytes(arg)
            type_tags.append("b")
            payload_parts.append(struct.pack(">I", len(blob)) + _pad4(blob))
        else:
            raise TypeError(f"Unsupported OSC argument type: {type(arg).__name__}")

    return _encode_osc_string(address) + _encode_osc_string("".join(type_tags)) + b"".join(payload_parts)


def decode_osc_message(data: bytes) -> tuple[str, list[OscArg]]:
    """Decode an RFC-compliant OSC 1.0 message."""
    if len(data) < 4 or len(data) % 4 != 0:
        raise ValueError("OSC message length must be a positive multiple of 4 bytes")
    address, offset = _read_osc_string(data, 0)
    if not address.startswith("/"):
        raise ValueError(f"Invalid OSC address {address!r}")

    if offset >= len(data):
        return address, []

    typetag, offset = _read_osc_string(data, offset)
    if not typetag.startswith(","):
        raise ValueError(f"Invalid OSC type tag string {typetag!r}")

    args: list[OscArg] = []
    for tag in typetag[1:]:
        if tag == "i":
            if offset + 4 > len(data):
                raise ValueError("Truncated OSC int32")
            (val,) = struct.unpack_from(">i", data, offset)
            offset += 4
            args.append(val)
        elif tag == "f":
            if offset + 4 > len(data):
                raise ValueError("Truncated OSC float32")
            (val,) = struct.unpack_from(">f", data, offset)
            offset += 4
            args.append(val)
        elif tag == "s":
            text, offset = _read_osc_string(data, offset)
            args.append(text)
        elif tag == "b":
            if offset + 4 > len(data):
                raise ValueError("Truncated OSC blob length")
            (blob_len,) = struct.unpack_from(">I", data, offset)
            offset += 4
            padded_len = (blob_len + 3) & ~3
            if offset + padded_len > len(data):
                raise ValueError("Truncated OSC blob payload")
            args.append(data[offset : offset + blob_len])
            offset += padded_len
        else:
            raise ValueError(f"Unsupported OSC type tag {tag!r}")

    return address, args


def encode_osc_bundle(
    messages: Sequence[bytes | tuple[str, Sequence[OscArg]]],
    timetag: int = 1,
) -> bytes:
    """Encode an OSC 1.0 ``#bundle`` packet."""
    parts = [b"#bundle\x00", struct.pack(">Q", int(timetag))]
    for item in messages:
        if isinstance(item, bytes):
            payload = item
        else:
            addr, msg_args = item
            payload = encode_osc_message(addr, *msg_args)
        parts.append(struct.pack(">I", len(payload)))
        parts.append(payload)
    return b"".join(parts)


def decode_osc_bundle(data: bytes) -> tuple[int, list[bytes]]:
    """Decode an OSC 1.0 ``#bundle`` packet."""
    if len(data) < 16 or not data.startswith(b"#bundle\x00"):
        raise ValueError("Invalid OSC bundle header")
    (timetag,) = struct.unpack_from(">Q", data, 8)
    offset = 16
    elements: list[bytes] = []
    while offset < len(data):
        if offset + 4 > len(data):
            raise ValueError("Truncated OSC bundle element length")
        (elem_len,) = struct.unpack_from(">I", data, offset)
        offset += 4
        if offset + elem_len > len(data):
            raise ValueError("Truncated OSC bundle element payload")
        elements.append(data[offset : offset + elem_len])
        offset += elem_len
    return timetag, elements


def verify_osc_udp_loopback(
    address: str = "/fractalpus/transport/play",
    args: Sequence[OscArg] = (1, 120.0, "ping"),
    include_bundle: bool = True,
    timeout_sec: float = 2.0,
) -> dict[str, Any]:
    """Perform a real ``127.0.0.1`` UDP socket round-trip for OSC message and bundle."""
    msg_bytes = encode_osc_message(address, *args)
    start = time.perf_counter()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as recv_sock, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as send_sock:
        recv_sock.bind(("127.0.0.1", 0))
        recv_sock.settimeout(float(timeout_sec))
        port = recv_sock.getsockname()[1]

        send_sock.sendto(msg_bytes, ("127.0.0.1", port))
        raw_msg, _ = recv_sock.recvfrom(65535)
        dec_addr, dec_args = decode_osc_message(raw_msg)
        msg_ok = dec_addr == address and len(dec_args) == len(args)

        bundle_ok = True
        bundle_count = 0
        if include_bundle:
            bundle_bytes = encode_osc_bundle([msg_bytes, (address, list(args))], timetag=1)
            send_sock.sendto(bundle_bytes, ("127.0.0.1", port))
            raw_bundle, _ = recv_sock.recvfrom(65535)
            timetag, elements = decode_osc_bundle(raw_bundle)
            bundle_count = len(elements)
            bundle_ok = timetag == 1 and bundle_count == 2 and all(
                decode_osc_message(el)[0] == address for el in elements
            )

    latency_ms = round((time.perf_counter() - start) * 1000.0, 3)
    return {
        "ok": msg_ok and bundle_ok,
        "message_roundtrip_ok": msg_ok,
        "bundle_roundtrip_ok": bundle_ok,
        "decoded_message": (dec_addr, dec_args),
        "decoded_bundle_count": bundle_count,
        "port": port,
        "latency_ms": latency_ms,
    }


def _encode_vlq(value: int) -> bytes:
    """Encode a non-negative integer as a MIDI variable-length quantity."""
    if value < 0:
        raise ValueError(f"VLQ value must be non-negative, got {value!r}")
    out = [value & 0x7F]
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(out))


def generate_smf_bytes(
    notes: Sequence[dict[str, Any]] = (),
    *,
    bpm: float = 120.0,
    ppq: int = 480,
    smf_type: int = 1,
    track_name: str = "FractalpusTrack",
) -> bytes:
    """Generate Standard MIDI File (Type 0 or Type 1) bytes using pure stdlib."""
    if smf_type not in (0, 1):
        raise ValueError(f"smf_type must be 0 or 1, got {smf_type!r}")
    if float(bpm) <= 0:
        raise ValueError(f"bpm must be positive, got {bpm!r}")
    if int(ppq) <= 0:
        raise ValueError(f"ppq must be positive, got {ppq!r}")

    ppq_val = int(ppq)
    us_per_quarter = max(1, round(60_000_000.0 / float(bpm)))
    tempo_event = b"\x00\xff\x51\x03" + us_per_quarter.to_bytes(3, "big")
    name_bytes = track_name.encode("utf-8")
    name_event = b"\x00\xff\x03" + _encode_vlq(len(name_bytes)) + name_bytes

    events: list[tuple[int, int, bytes]] = []
    for note in notes:
        pitch = int(note.get("pitch", 60)) & 0x7F
        velocity = int(note.get("velocity", 100)) & 0x7F
        channel = int(note.get("channel", 0)) & 0x0F
        start_tick = max(0, int(note.get("start_tick", 0)))
        duration_tick = max(1, int(note.get("duration_tick", ppq_val)))
        events.append((start_tick, 1, bytes([0x90 | channel, pitch, velocity])))
        events.append((start_tick + duration_tick, 0, bytes([0x80 | channel, pitch, 0])))

    events.sort(key=lambda item: (item[0], item[1]))

    note_stream = bytearray()
    last_tick = 0
    for tick, _order, payload in events:
        delta = tick - last_tick
        last_tick = tick
        note_stream.extend(_encode_vlq(delta))
        note_stream.extend(payload)
    end_of_track = b"\x00\xff\x2f\x00"

    if smf_type == 0:
        track_data = tempo_event + name_event + bytes(note_stream) + end_of_track
        tracks = [track_data]
    else:
        meta_track = tempo_event + end_of_track
        note_track = name_event + bytes(note_stream) + end_of_track
        tracks = [meta_track, note_track]

    header = b"MThd" + struct.pack(">IHHH", 6, smf_type, len(tracks), ppq_val)
    chunks = [header]
    for trk in tracks:
        chunks.append(b"MTrk" + struct.pack(">I", len(trk)) + trk)
    return b"".join(chunks)


def parse_smf_header(data: bytes) -> dict[str, Any]:
    """Parse a Standard MIDI File header and count ``MTrk`` chunks."""
    if len(data) < 14 or data[:4] != b"MThd":
        return {
            "format": -1,
            "num_tracks": 0,
            "division": 0,
            "valid": False,
            "track_chunks": 0,
        }
    (header_len, fmt, num_tracks, division) = struct.unpack_from(">IHHH", data, 4)
    offset = 8 + header_len
    track_chunks = 0
    while offset + 8 <= len(data):
        chunk_id = data[offset : offset + 4]
        (chunk_len,) = struct.unpack_from(">I", data, offset + 4)
        offset += 8 + chunk_len
        if chunk_id == b"MTrk":
            track_chunks += 1
    valid = header_len == 6 and fmt in (0, 1, 2) and track_chunks == num_tracks
    return {
        "format": fmt,
        "num_tracks": num_tracks,
        "division": division,
        "valid": valid,
        "track_chunks": track_chunks,
    }


def generate_reascript_lua(
    track_name: str = "FractalpusTrack",
    bpm: float = 120.0,
    insert_track: bool = True,
) -> str:
    """Generate a REAPER ReaScript Lua script."""
    lines = [
        "-- Generated by Fractalpus daw_osc_midi_driver",
        f"reaper.SetCurrentBPM(0, {float(bpm)}, true)",
    ]
    if insert_track:
        lines.extend(
            [
                "local idx = reaper.CountTracks(0)",
                "reaper.InsertTrackAtIndex(idx, true)",
                "local tr = reaper.GetTrack(0, idx)",
                f"reaper.GetSetMediaTrackInfo_String(tr, 'P_NAME', {track_name!r}, true)",
            ]
        )
    lines.append("")
    return "\n".join(lines)


def generate_reascript_python(
    track_name: str = "FractalpusTrack",
    bpm: float = 120.0,
    insert_track: bool = True,
) -> str:
    """Generate a REAPER ReaScript Python script."""
    lines = [
        "# Generated by Fractalpus daw_osc_midi_driver",
        "import reaper_python as rp",
        "",
        f"rp.RPR_SetCurrentBPM(0, {float(bpm)}, True)",
    ]
    if insert_track:
        lines.extend(
            [
                "idx = rp.RPR_CountTracks(0)",
                "rp.RPR_InsertTrackAtIndex(idx, True)",
                "tr = rp.RPR_GetTrack(0, idx)",
                f"rp.RPR_GetSetMediaTrackInfo_String(tr, 'P_NAME', {track_name!r}, True)",
            ]
        )
    lines.append("")
    return "\n".join(lines)


class DawOscMidiDriver:
    """Convenience builder and loopback verifier for DAW OSC control."""

    def transport_message(self, action: str, value: float = 1) -> bytes:
        """Build a transport control OSC message (e.g. play/stop/record)."""
        clean_action = action.strip().lstrip("/")
        if not clean_action:
            raise ValueError("action must be non-empty")
        return encode_osc_message(f"/fractalpus/transport/{clean_action}", value)

    def track_volume_message(self, track_index: int, gain_db: float) -> bytes:
        """Build a track volume OSC message."""
        return encode_osc_message(f"/fractalpus/track/{int(track_index)}/volume", float(gain_db))

    def automation_message(self, track_index: int, param: str, value: float) -> bytes:
        """Build a track parameter automation OSC message."""
        clean_param = param.strip().lstrip("/")
        if not clean_param:
            raise ValueError("param must be non-empty")
        return encode_osc_message(
            f"/fractalpus/track/{int(track_index)}/automation/{clean_param}",
            float(value),
        )

    def verify_loopback(
        self,
        address: str = "/fractalpus/transport/play",
        args: Sequence[OscArg] = (1, 120.0, "ping"),
        include_bundle: bool = True,
        timeout_sec: float = 2.0,
    ) -> dict[str, Any]:
        """Run a real ``127.0.0.1`` UDP OSC loopback verification."""
        return verify_osc_udp_loopback(
            address=address,
            args=args,
            include_bundle=include_bundle,
            timeout_sec=timeout_sec,
        )


def probe_daw_capability() -> dict[str, Any]:
    """Probe common DAW installations (REAPER, Ableton, FL Studio) without launching."""
    candidates: list[tuple[str, list[str]]] = [
        ("reaper", ["reaper", "C:/Program Files/REAPER (x64)/reaper.exe", "C:/Program Files/REAPER/reaper.exe"]),
        ("ableton", ["Ableton Live", "C:/ProgramData/Ableton/Live 12 Suite/Program/Ableton Live 12 Suite.exe"]),
        ("fl_studio", ["FL64", "C:/Program Files/Image-Line/FL Studio 2024/FL64.exe", "C:/Program Files/Image-Line/FL Studio 21/FL64.exe"]),
    ]
    detected: list[dict[str, Any]] = []
    first_binary: str | None = None

    for name, paths in candidates:
        found: str | None = shutil.which(paths[0])
        if found is None and sys.platform == "win32":
            for candidate in paths[1:]:
                if Path(candidate).exists():
                    found = candidate
                    break
        if found is not None and first_binary is None:
            first_binary = found
        detected.append({"name": name, "installed": found is not None, "binary_path": found})

    installed = first_binary is not None
    return {
        "driver": "daw",
        "installed": installed,
        "detected_daws": detected,
        "binary_path": first_binary,
        "mode": "live_os_app" if installed else "protocol_loopback_only",
    }
