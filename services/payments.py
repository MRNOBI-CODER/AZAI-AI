import io
import urllib.parse
import qrcode
from config import Config


def generate_upi_qr(amount_inr: int, note: str = "AZAI Plan Upgrade") -> bytes:
    """Generates a clean scannable UPI QR code PNG in memory."""
    upi_uri = (
        f"upi://pay?pa={urllib.parse.quote(Config.UPI_ID)}"
        f"&pn={urllib.parse.quote(Config.UPI_NAME)}"
        f"&am={amount_inr}&cu=INR&tn={urllib.parse.quote(note)}"
    )
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(upi_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
