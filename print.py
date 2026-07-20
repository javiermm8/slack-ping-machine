# Created by Sonnet 5
# Modified by me to print text instead of images

"""
Minimal standalone client for the iBleem/JK01-style BLE thermal printer.

This talks to the printer directly over Bluetooth LE, using the "V5X"
protocol family. JK01 and this exact protocol were already reverse-engineered
by the open-source TiMini-Print project (Apache-2.0):
https://github.com/Dejniel/TiMini-Print

Install dependencies:
    pip install bleak crc8 pillow

Usage:
    python3 print.py "Hello world" [blackening 1-5]
"""

from __future__ import annotations

import asyncio
import sys

import crc8
from bleak import BleakClient, BleakScanner
from PIL import Image, ImageDraw, ImageFont

# --- BLE identifiers for the V5X protocol family ---
CONTROL_WRITE_UUID = "0000ae01-0000-1000-8000-00805f9b34fb"  # short commands
NOTIFY_UUID = "0000ae02-0000-1000-8000-00805f9b34fb"  # printer -> us
BULK_WRITE_UUID = "0000ae03-0000-1000-8000-00805f9b34fb"  # image data

PRINTER_NAME = "JK01"  # advertised BLE name -- change if yours differs
PRINT_WIDTH = 384  # dots; standard for this printer family (48 bytes/row)

BULK_CHUNK_SIZE = 180  # bytes per BLE write during the image transfer
BULK_WRITE_DELAY = 0.03  # seconds between chunks

# --- Frame format ---
#   22 21 | CMD | 00 | LEN (2 bytes, little-endian) | PAYLOAD | CRC8(PAYLOAD) | FF
PREFIX = bytes([0x22, 0x21])


def make_packet(cmd: int, payload: bytes = b"") -> bytes:
    length = len(payload).to_bytes(2, "little")
    checksum = crc8.crc8(payload).digest()[0]
    return PREFIX + bytes([cmd, 0x00]) + length + payload + bytes([checksum, 0xFF])


# Fixed handshake / control packets -- exact bytes observed on the wire.
CONNECT_INIT = bytes.fromhex("2221B10001000000FF")  # send once, right after connecting
GET_SERIAL = bytes.fromhex("2221A70000000000")
FINALIZE = bytes.fromhex("2221AD000100000000")  # send after all image data

# Firmware blackening levels 1-5 map to these density bytes (cmd 0xA2).
DENSITY_LEVELS = (0x58, 0x5A, 0x5D, 0x5F, 0x62)

# The printer can ask the sender to pause/resume mid-transfer (e.g. its
# internal buffer is full). These are the known marker packets across V5X
# and its clones.
PAUSE_PATTERNS = {
    bytes.fromhex("AA01"),
    bytes.fromhex("5178AE0101001070FF"),
    bytes.fromhex("2221A800010020E0FF"),
    bytes.fromhex("2221AE0101001070FF"),
    bytes.fromhex("2221AE0001000000"),
}
RESUME_PATTERNS = {
    bytes.fromhex("AA00"),
    bytes.fromhex("5178AE0101000000FF"),
    bytes.fromhex("2221A80001003090FF"),
    bytes.fromhex("2221AE0101000000FF"),
    bytes.fromhex("2221AE0001001000"),
}


def text_to_image(
    text: str,
    width: int = PRINT_WIDTH,
    font_size: int = 24,
    margin: int = 5,
) -> Image.Image:
    for candidate in [
        "arial.ttf",
        "Arial.ttf",
        "DejaVuSans.ttf",
    ]:
        try:
            font = ImageFont.truetype(candidate, font_size)
            print("Loaded:", candidate)
            break
        except Exception:
            pass
    else:
        raise RuntimeError("No TTF font found")

    measure_img = Image.new("L", (width, 10000), 255)
    measure_draw = ImageDraw.Draw(measure_img)

    max_width = width - margin * 2
    lines = []

    for paragraph in text.splitlines() or [""]:
        if not paragraph.strip():
            lines.append("")
            continue

        words = paragraph.split()
        current = words[0]

        for word in words[1:]:
            candidate = current + " " + word

            bbox = measure_draw.textbbox((0, 0), candidate, font=font)
            candidate_width = bbox[2] - bbox[0]

            if candidate_width <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word

        lines.append(current)

    line_height = measure_draw.textbbox((0, 0), "Ag", font=font)[3] + 6
    height = margin * 2 + line_height * len(lines)

    img = Image.new("L", (width, int(height)), 255)
    draw = ImageDraw.Draw(img)

    y = margin
    for line in lines:
        draw.text((margin, y), line, fill=0, font=font)
        y += line_height

    return img


def image_to_bitmap(img: Image.Image) -> tuple[bytes, int]:
    img = img.convert("1")

    width, height = img.size
    px = img.load()

    out = bytearray()

    for y in range(height):
        for x in range(0, width, 8):
            byte = 0

            for bit in range(8):
                if x + bit >= width:
                    continue

                pixel = px[x + bit, y]

                # Printer expects 1 = black dot
                if pixel == 0:
                    byte |= 1 << bit

            out.append(byte)

    return bytes(out), height


async def find_char(client: BleakClient, uuid: str):
    for service in client.services:
        for char in service.characteristics:
            if char.uuid.lower() == uuid.lower():
                return char
    return None


async def print_bitmap(bitmap: bytes, height: int, blackening: int = 3):
    print(f"Scanning for '{PRINTER_NAME}'...")

    device = await BleakScanner.find_device_by_name(
        PRINTER_NAME,
        timeout=10.0,
    )

    if device is None:
        print("Printer not found. Make sure it's powered on and in range.")
        return

    may_send = asyncio.Event()
    may_send.set()  # not paused by default

    def on_notify(_, data: bytearray) -> None:
        data = bytes(data)
        if data in PAUSE_PATTERNS:
            print("  (printer requested pause)")
            may_send.clear()
        elif data in RESUME_PATTERNS:
            print("  (printer requested resume)")
            may_send.set()
        else:
            print(f"  notify: {data.hex()}")

    async with BleakClient(device) as client:
        print(f"Connected to {device.name} ({device.address})")

        notify_char = await find_char(client, NOTIFY_UUID)
        control_char = await find_char(client, CONTROL_WRITE_UUID)
        bulk_char = await find_char(client, BULK_WRITE_UUID)
        if not all([notify_char, control_char, bulk_char]):
            print("Could not find the expected characteristics. GATT table:")
            for service in client.services:
                for char in service.characteristics:
                    print(f"  {service.uuid} / {char.uuid} props={char.properties}")
            return

        await client.start_notify(notify_char, on_notify)

        print("Sending handshake...")
        await client.write_gatt_char(control_char, CONNECT_INIT, response=False)
        await asyncio.sleep(0.5)  # printer replies with its firmware version

        density = bytes([DENSITY_LEVELS[max(1, min(5, blackening)) - 1]])
        await client.write_gatt_char(control_char, make_packet(0xA2, density), response=False)
        await asyncio.sleep(0.05)

        mode_suffix = bytes.fromhex("30000000")  # standard mode (not label/gray)
        start_payload = height.to_bytes(2, "little") + mode_suffix
        await client.write_gatt_char(control_char, make_packet(0xA9, start_payload), response=False)
        await asyncio.sleep(0.05)

        print(
            f"Printing {PRINT_WIDTH}x{height} dots "
            f"({len(bitmap)} bytes)"
        )

        for offset in range(0, len(bitmap), BULK_CHUNK_SIZE):
            await may_send.wait()  # honor any pause request from the printer
            chunk = bitmap[offset:offset + BULK_CHUNK_SIZE]
            await client.write_gatt_char(bulk_char, chunk, response=False)

            await asyncio.sleep(BULK_WRITE_DELAY)

        print("Finalizing print job...")
        await client.write_gatt_char(control_char, FINALIZE, response=False)
        await asyncio.sleep(2.0)  # give the printer time to finish and notify
        print("Done.")


async def print_text(text: str, blackening: int = 3):
    image = text_to_image(text)
    bitmap, height = image_to_bitmap(image)
    await print_bitmap(bitmap, height, blackening)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(
            'Usage: python print.py '
            '"Hello world" [blackening 1-5]'
        )
        raise SystemExit(1)

    text = sys.argv[1]
    level = int(sys.argv[2]) if len(sys.argv) > 2 else 3

    asyncio.run(print_text(text, level))
