"""Who this box is, and the QR code text that leads the app to it."""
import re
from pathlib import Path
from urllib.parse import quote, urlencode


def box_id() -> str:
    """Last 8 digits of the Raspberry Pi's factory serial number."""
    match = re.search(r"^Serial\s*:\s*([0-9a-f]+)", Path("/proc/cpuinfo").read_text(), re.M)
    return match.group(1)[-8:] if match else "unknown"


def qr_payload(config: dict) -> str:
    """addr lets the phone find the box quickly; id proves it reached the right one."""
    return "mmsk-cnc://connect?" + urlencode(
        {"id": box_id(), "addr": config["adapter_address"], "name": config["machine_name"]},
        safe=":", quote_via=quote)
