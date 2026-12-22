#!/usr/bin/env python3
"""Writes a printable QR sticker for this box. Usage: python3 make_qr.py [output.png]"""
import json
import sys
from pathlib import Path

import qrcode
from PIL import Image, ImageDraw, ImageFont

from identity import box_id, qr_payload

config = json.loads((Path(__file__).resolve().parent / "config.json").read_text())
code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_Q, box_size=20, border=4)
code.add_data(qr_payload(config))
code.make(fit=True)
qr = code.make_image().convert("RGB")
page = Image.new("RGB", (qr.width, qr.height + 170), "white")
page.paste(qr, (0, 0))
draw = ImageDraw.Draw(page)
font = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
draw.text((page.width / 2, qr.height + 40), config["machine_name"], "black", ImageFont.truetype(font, 90), "mm")
draw.text((page.width / 2, qr.height + 120), f"Box {box_id()}", "black", ImageFont.truetype(font, 32), "mm")
out = sys.argv[1] if len(sys.argv) > 1 else "qr-sticker.png"
page.save(out, dpi=(300, 300))
print("Wrote", out)
