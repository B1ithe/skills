"""Minimal RFB 3.8 (VNC) screenshot client over Proxmox VE vncwebsocket."""

from __future__ import annotations

import ssl
import struct
import urllib.parse
import zlib
from dataclasses import dataclass
from typing import Any

import websocket

from .config import ConnectionConfig
from .errors import PveApiError

# ---------------------------------------------------------------------------
# Standard DES block cipher (FIPS 46-3) for RFC 6143 VNC Authentication
# ---------------------------------------------------------------------------

_IP = (
    58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4,
    62, 54, 46, 38, 30, 22, 14, 6, 64, 56, 48, 40, 32, 24, 16, 8,
    57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3,
    61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7,
)
_FP = (
    40, 8, 48, 16, 56, 24, 64, 32, 39, 7, 47, 15, 55, 23, 63, 31,
    38, 6, 46, 14, 54, 22, 62, 30, 37, 5, 45, 13, 53, 21, 61, 29,
    36, 4, 44, 12, 52, 20, 60, 28, 35, 3, 43, 11, 51, 19, 59, 27,
    34, 2, 42, 10, 50, 18, 58, 26, 33, 1, 41, 9, 49, 17, 57, 25,
)
_E = (
    32, 1, 2, 3, 4, 5, 4, 5, 6, 7, 8, 9, 8, 9, 10, 11,
    12, 13, 12, 13, 14, 15, 16, 17, 16, 17, 18, 19, 20, 21, 20, 21,
    22, 23, 24, 25, 24, 25, 26, 27, 28, 29, 28, 29, 30, 31, 32, 1,
)
_P = (
    16, 7, 20, 21, 29, 12, 28, 17, 1, 15, 23, 26, 5, 18, 31, 10,
    2, 8, 24, 14, 32, 27, 3, 9, 19, 13, 30, 6, 22, 11, 4, 25,
)
_PC1 = (
    57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18,
    10, 2, 59, 51, 43, 35, 27, 19, 11, 3, 60, 52, 44, 36,
    63, 55, 47, 39, 31, 23, 15, 7, 62, 54, 46, 38, 30, 22,
    14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 28, 20, 12, 4,
)
_PC2 = (
    14, 17, 11, 24, 1, 5, 3, 28, 15, 6, 21, 10, 23, 19, 12, 4,
    26, 8, 16, 7, 27, 20, 13, 2, 41, 52, 31, 37, 47, 55, 30, 40,
    51, 45, 33, 48, 44, 49, 39, 56, 34, 53, 46, 42, 50, 36, 29, 32,
)
_SHIFTS = (1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1)
_SBOX = (
    (
        14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7,
        0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
        4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0,
        15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13,
    ),
    (
        15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10,
        3, 13, 4, 7, 15, 2, 8, 14, 12, 0, 1, 10, 6, 9, 11, 5,
        0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15,
        13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9,
    ),
    (
        10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8,
        13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
        13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7,
        1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12,
    ),
    (
        7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15,
        13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
        10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4,
        3, 15, 0, 6, 10, 1, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14,
    ),
    (
        2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9,
        14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
        4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14,
        11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3,
    ),
    (
        12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11,
        10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
        9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6,
        4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13,
    ),
    (
        4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1,
        13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
        1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2,
        6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12,
    ),
    (
        13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7,
        1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
        7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8,
        2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11,
    ),
)


def _permute(val: int, table: tuple[int, ...], width: int) -> int:
    out = 0
    for pos in table:
        out = (out << 1) | ((val >> (width - pos)) & 1)
    return out


def des_encrypt_block(block8: bytes, key8: bytes) -> bytes:
    """Encrypt a single 8-byte block with standard DES (FIPS 46-3)."""
    if len(block8) != 8 or len(key8) != 8:
        raise ValueError("DES block and key must both be 8 bytes.")
    key_int = int.from_bytes(key8, "big")
    k56 = _permute(key_int, _PC1, 64)
    c = (k56 >> 28) & 0x0FFFFFFF
    d = k56 & 0x0FFFFFFF

    subkeys: list[int] = []
    for shift in _SHIFTS:
        c = ((c << shift) | (c >> (28 - shift))) & 0x0FFFFFFF
        d = ((d << shift) | (d >> (28 - shift))) & 0x0FFFFFFF
        subkeys.append(_permute((c << 28) | d, _PC2, 56))

    data_int = _permute(int.from_bytes(block8, "big"), _IP, 64)
    left = (data_int >> 32) & 0xFFFFFFFF
    right = data_int & 0xFFFFFFFF

    for rk in subkeys:
        expanded = _permute(right, _E, 32) ^ rk
        s_out = 0
        for i in range(8):
            chunk = (expanded >> (42 - 6 * i)) & 0x3F
            row = ((chunk & 0x20) >> 4) | (chunk & 0x01)
            col = (chunk >> 1) & 0x0F
            s_out = (s_out << 4) | _SBOX[i][row * 16 + col]
        f_val = _permute(s_out, _P, 32)
        left, right = right, left ^ f_val

    preout = (right << 32) | left
    return _permute(preout, _FP, 64).to_bytes(8, "big")


def _reverse_bits(byte_val: int) -> int:
    out = 0
    for _ in range(8):
        out = (out << 1) | (byte_val & 1)
        byte_val >>= 1
    return out


def vnc_auth_response(challenge: bytes, password: str) -> bytes:
    """Compute the 16-byte RFC 6143 VNC Authentication response."""
    if len(challenge) != 16:
        raise ValueError("VNC auth challenge must be 16 bytes.")
    raw_key = password.encode("utf-8", errors="ignore")[:8].ljust(8, b"\x00")
    rev_key = bytes(_reverse_bits(b) for b in raw_key)
    return des_encrypt_block(challenge[:8], rev_key) + des_encrypt_block(challenge[8:16], rev_key)


# ---------------------------------------------------------------------------
# Pure-stdlib PNG encoder
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_png_rgb(width: int, height: int, rgb_bytes: bytes | bytearray) -> bytes:
    """Encode an 8-bit RGB buffer (width * height * 3 bytes) as a valid PNG."""
    stride = width * 3
    if len(rgb_bytes) != stride * height:
        raise ValueError("RGB buffer length does not match width * height * 3.")
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # Filter type 0 (None)
        rows.extend(rgb_bytes[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# RFB 3.8 Framebuffer capture over PVE vncwebsocket
# ---------------------------------------------------------------------------


@dataclass
class VncCaptureResult:
    width: int
    height: int
    desktop_name: str
    png_bytes: bytes


class _WsByteReader:
    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._buf = bytearray()

    def recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._ws.recv()
            if not chunk:
                raise PveApiError("VNC WebSocket closed unexpectedly before frame completed.")
            if isinstance(chunk, str):
                chunk = chunk.encode("latin1")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_binary(self, data: bytes) -> None:
        self._ws.send_binary(data)


def _capture_rfb_frame(reader: _WsByteReader, password: str) -> VncCaptureResult:
    """Run RFB 3.8 handshake and capture one full Raw RGB framebuffer."""
    version = reader.recv_exact(12)
    if not version.startswith(b"RFB "):
        raise PveApiError(f"Unexpected VNC banner: {version!r}")
    minor = 8 if version >= b"RFB 003.008\n" else 3
    reader.send_binary(f"RFB 003.00{minor}\n".encode("ascii"))

    if minor >= 8:
        num_types = reader.recv_exact(1)[0]
        if num_types == 0:
            reason_len = struct.unpack(">I", reader.recv_exact(4))[0]
            reason = reader.recv_exact(reason_len).decode("utf-8", errors="replace")
            raise PveApiError(f"VNC server rejected connection: {reason}")
        sec_types = list(reader.recv_exact(num_types))
        if 1 in sec_types:
            chosen = 1
        elif 2 in sec_types:
            chosen = 2
        else:
            raise PveApiError(f"Unsupported VNC security types offered by server: {sec_types}")
        reader.send_binary(bytes([chosen]))
        if chosen == 2:
            challenge = reader.recv_exact(16)
            reader.send_binary(vnc_auth_response(challenge, password))
        sec_result = struct.unpack(">I", reader.recv_exact(4))[0]
        if sec_result != 0:
            reason_len = struct.unpack(">I", reader.recv_exact(4))[0]
            reason = reader.recv_exact(reason_len).decode("utf-8", errors="replace")
            raise PveApiError(f"VNC authentication failed: {reason}")
    else:
        sec_type = struct.unpack(">I", reader.recv_exact(4))[0]
        if sec_type == 0:
            reason_len = struct.unpack(">I", reader.recv_exact(4))[0]
            reason = reader.recv_exact(reason_len).decode("utf-8", errors="replace")
            raise PveApiError(f"VNC server rejected connection: {reason}")
        if sec_type == 2:
            challenge = reader.recv_exact(16)
            reader.send_binary(vnc_auth_response(challenge, password))
            sec_result = struct.unpack(">I", reader.recv_exact(4))[0]
            if sec_result != 0:
                raise PveApiError("VNC 3.3 authentication failed.")
        elif sec_type != 1:
            raise PveApiError(f"Unsupported RFB 3.3 security type: {sec_type}")

    # ClientInit: shared=1 so we don't disconnect existing noVNC sessions.
    reader.send_binary(b"\x01")

    # ServerInit
    server_init = reader.recv_exact(24)
    width, height = struct.unpack(">HH", server_init[:4])
    name_len = struct.unpack(">I", server_init[20:24])[0]
    desktop_name = reader.recv_exact(name_len).decode("utf-8", errors="replace")

    # SetPixelFormat: 32bpp, depth 24, little-endian, true-color, RGBX (R@0, G@8, B@16)
    pixel_fmt = struct.pack(
        ">BBBBHHHBBB3x",
        32,   # bits-per-pixel
        24,   # depth
        0,    # big-endian-flag = 0 (little-endian)
        1,    # true-colour-flag = 1
        255,  # red-max
        255,  # green-max
        255,  # blue-max
        0,    # red-shift
        8,    # green-shift
        16,   # blue-shift
    )
    reader.send_binary(b"\x00\x00\x00\x00" + pixel_fmt)

    # SetEncodings: Raw (0) + DesktopSize (-223)
    reader.send_binary(struct.pack(">BBHii", 2, 0, 2, 0, -223))

    def request_full(w: int, h: int) -> None:
        reader.send_binary(struct.pack(">BBHHHH", 3, 0, 0, 0, w, h))

    canvas = bytearray(width * height * 3)
    request_full(width, height)

    # Read messages until we have received at least one non-empty Raw pixel update
    # covering the framebuffer (or after handling a DesktopSize resize).
    got_pixels = False
    for _ in range(32):
        msg_type = reader.recv_exact(1)[0]
        if msg_type == 0:  # FramebufferUpdate
            _pad, num_rects = struct.unpack(">BH", reader.recv_exact(3))
            resized = False
            for _ in range(num_rects):
                rx, ry, rw, rh, enc = struct.unpack(">HHHHi", reader.recv_exact(12))
                if enc == -223:  # DesktopSize pseudo-encoding
                    width, height = rw, rh
                    canvas = bytearray(width * height * 3)
                    resized = True
                    continue
                if enc != 0:
                    raise PveApiError(f"Unsupported VNC rectangle encoding: {enc}")
                raw = reader.recv_exact(rw * rh * 4)
                # Copy RGB from 4-byte RGBX pixels into canvas
                for row in range(rh):
                    dst_y = ry + row
                    if dst_y >= height:
                        break
                    src_off = row * rw * 4
                    dst_off = (dst_y * width + rx) * 3
                    row_bytes = raw[src_off : src_off + rw * 4]
                    # Slice out every 4th padding byte (R,G,B,X -> R,G,B)
                    rgb_row = bytearray(rw * 3)
                    rgb_row[0::3] = row_bytes[0::4]
                    rgb_row[1::3] = row_bytes[1::4]
                    rgb_row[2::3] = row_bytes[2::4]
                    max_copy = min(len(rgb_row), (width - rx) * 3)
                    if max_copy > 0:
                        canvas[dst_off : dst_off + max_copy] = rgb_row[:max_copy]
                if rw > 0 and rh > 0:
                    got_pixels = True
            if resized:
                got_pixels = False
                request_full(width, height)
                continue
            if got_pixels:
                break
        elif msg_type == 1:  # SetColourMapEntries
            _pad, _first, num_colors = struct.unpack(">BHH", reader.recv_exact(5))
            reader.recv_exact(num_colors * 6)
        elif msg_type == 2:  # Bell
            continue
        elif msg_type == 3:  # ServerCutText
            _pad, length = struct.unpack(">3sI", reader.recv_exact(7))
            reader.recv_exact(length)
        else:
            raise PveApiError(f"Unexpected VNC server message type: {msg_type}")

    if not got_pixels or width <= 0 or height <= 0:
        raise PveApiError("Did not receive a valid framebuffer image from VNC server.")

    return VncCaptureResult(
        width=width,
        height=height,
        desktop_name=desktop_name,
        png_bytes=encode_png_rgb(width, height, canvas),
    )


def capture_pve_vnc_screenshot(
    config: ConnectionConfig,
    *,
    node: str,
    vmid: int,
    vnc_port: int | str,
    vnc_ticket: str,
    timeout: float = 15.0,
) -> VncCaptureResult:
    """Connect to Proxmox VE vncwebsocket and capture a PNG screenshot."""
    q_ticket = urllib.parse.quote(vnc_ticket, safe="")
    url = (
        f"wss://{config.host}:{config.port}/api2/json/nodes/{node}/qemu/{vmid}"
        f"/vncwebsocket?port={vnc_port}&vncticket={q_ticket}"
    )
    headers = [f"Authorization: PVEAPIToken={config.token_id}={config.token_value}"]

    if config.verify_ssl is False:
        sslopt: dict[str, Any] = {
            "cert_reqs": ssl.CERT_NONE,
            "check_hostname": False,
        }
    elif isinstance(config.verify_ssl, str):
        sslopt = {
            "cert_reqs": ssl.CERT_REQUIRED,
            "ca_certs": config.verify_ssl,
        }
    else:
        sslopt = {"cert_reqs": ssl.CERT_REQUIRED}

    ws = None
    try:
        ws = websocket.create_connection(
            url,
            header=headers,
            subprotocols=["binary"],
            sslopt=sslopt,
            timeout=timeout,
        )
        reader = _WsByteReader(ws)
        return _capture_rfb_frame(reader, password=vnc_ticket)
    except PveApiError:
        raise
    except Exception as exc:
        raise PveApiError(f"VNC screenshot failed: {exc}") from exc
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
