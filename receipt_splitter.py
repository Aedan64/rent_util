#!/usr/bin/env python3
import argparse
from decimal import Decimal
from getpass import getpass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
import webbrowser

ROOT = Path(__file__).resolve().parent
MAX_BYTES = 20 * 1024 * 1024
FILE_TYPES = {".pdf", ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff"}
WEBHOOK_PATTERN = re.compile(r"https://discord\.com/api/(?:v\d+/)?webhooks/\d+/[\w-]+")
NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
POSITIVE_MONEY = re.compile(rf"(?:USD\s*|\$\s*)?({NUMBER}(?:\.\d{{2}})?)", re.I)
USD_MENTION = re.compile(rf"(?<![\w$\-−(])(?:USD\s*|\$\s*){NUMBER}(?:\.\d{{2}})?(?![\w.,])", re.I)
LABEL = re.compile(
    r"^\s*(?:(?:invoice|order|payment|receipt)\s+)?"
    r"(?P<label>total\s+(?:amount\s+)?(?:due|paid|payment|charged)|"
    r"grand\s+total|amount\s+(?:due|paid|requested|charged|to\s+pay)|"
    r"balance\s+due|payment\s+(?:amount|requested)|(?:invoice\s+)?total\s+amount|"
    r"total)\b\s*[:=]?\s*",
    re.I,
)
OTHER_CURRENCY = re.compile(r"[€£¥₹]|\b(?:EUR|GBP|JPY|CAD|AUD|NZD|MXN|CHF)\b", re.I)
BILL_TYPES = {
    "other": "Receipt split",
    "frontier": "Frontier Internet",
    "lakeland": "Lakeland Electric Utilities",
    "rent": "Rent",
}
FRONTIER_TOTAL = re.compile(r"total\s+balance\s*:?\s*", re.I)
LAKELAND_TOTAL = re.compile(r"total\s+amount\s+due\b(?:\s+by\s+\d{1,2}/\d{1,2}/\d{2,4})?\s*:?\s*", re.I)
RENT_PAYMENT = re.compile(r"payment\s*[:：]\s*", re.I)


def money_to_cents(value):
    match = POSITIVE_MONEY.fullmatch(value.strip())
    if not match or len(match[1]) > 15:
        raise ValueError("Enter a USD total like 125.40.")
    cents = int(Decimal(match[1].replace(",", "")) * 100)
    if not 0 < cents <= 99_999_999_999:
        raise ValueError("Enter an amount from $0.01 through $999,999,999.99.")
    return cents


def format_money(cents):
    return f"${cents // 100:,}.{cents % 100:02d}"


def find_total(text):
    candidates = []
    for page in text.split("\f"):
        lines = [line.strip() for line in page.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            label = LABEL.match(line)
            if not label:
                continue
            tail = line[label.end():].strip()
            # Some scanned layouts place the value on the next OCR line.
            if not tail and index + 1 < len(lines):
                tail = lines[index + 1]
            tail = re.sub(r"\s*USD$", "", tail, flags=re.I).strip()
            if not POSITIVE_MONEY.fullmatch(tail):
                continue
            try:
                cents = money_to_cents(tail)
            except ValueError:
                continue
            kind = " ".join(label["label"].lower().split())
            priority = 3 if kind.endswith(("requested", "due", "to pay")) else 2
            candidates.append((priority, index, cents, kind))
    if not candidates:
        amounts = {match[0] for match in USD_MENTION.finditer(text)}
        if len(amounts) == 1 and not OTHER_CURRENCY.search(text):
            try:
                cents = money_to_cents(amounts.pop())
            except ValueError:
                pass
            else:
                return {
                    "total": f"{cents // 100}.{cents % 100:02d}",
                    "confident": False,
                    "detail": f"Found {format_money(cents)} without a total label. Confirm it before posting.",
                }
        return {"total": "", "confident": False, "detail": "No labeled total found. Enter it from the document."}
    _, _, cents, label = max(candidates, key=lambda item: item[:2])
    confident = len({item[2] for item in candidates}) == 1 and not OTHER_CURRENCY.search(text)
    return {
        "total": f"{cents // 100}.{cents % 100:02d}",
        "confident": confident,
        "detail": f"Found {format_money(cents)} labeled “{label}”."
        if confident else "Check the suggested total against the document. Currency or totals may differ.",
    }


def labeled_totals(lines, pattern, *, payment_row=False):
    amounts = []
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        value = line[match.end():]
        if not value and index + 1 < len(lines):
            value = lines[index + 1]
        if payment_row:
            matches = list(USD_MENTION.finditer(value))
            if not matches and index + 1 < len(lines) and USD_MENTION.fullmatch(lines[index + 1]):
                matches = [USD_MENTION.fullmatch(lines[index + 1])]
            value = matches[0][0] if len(matches) == 1 else ""
        try:
            amounts.append(money_to_cents(value))
        except ValueError:
            amounts.append(None)
    return amounts


def known_bill(category, amounts, label, *, ready=True):
    distinct = set(amounts)
    if len(distinct) != 1 or None in distinct:
        return {"category": category, "total": "", "confident": False,
                "detail": f"Could not confirm the full amount for {BILL_TYPES[category]}. Enter it from the document."}
    cents = distinct.pop()
    return {
        "category": category,
        "total": f"{cents // 100}.{cents % 100:02d}",
        "confident": ready,
        "detail": f"Found {format_money(cents)} labeled “{label}”."
        if ready else f"Found a {format_money(cents)} payment. Confirm it covers the full rent before posting.",
    }


def scan_receipt(text):
    pages = [[" ".join(line.split()) for line in page.splitlines() if line.strip()]
             for page in text.split("\f")]
    normalized = " ".join(line for page in pages for line in page).casefold()
    if not OTHER_CURRENCY.search(text):
        if re.search(r"\b(?:my\s*)?frontier\b", normalized):
            for page in pages:
                for index, line in enumerate(page):
                    if line.casefold().startswith("service summary"):
                        # The balance before the service summary is the prior bill's remainder.
                        amounts = labeled_totals(page[index + 1:index + 9], FRONTIER_TOTAL)
                        return known_bill("frontier", amounts, "Total balance in Service Summary")
            return known_bill("frontier", [], "Total balance in Service Summary")
        if re.search(r"\blakeland electric\b", normalized):
            amounts = labeled_totals(pages[0], LAKELAND_TOTAL)
            return known_bill("lakeland", amounts, "Total Amount Due")
        if all(marker in normalized for marker in ("transaction activity", "make payment", "payment methods")):
            for page in pages:
                activity = []
                in_activity = False
                for line in page:
                    if line.casefold() == "transaction activity":
                        in_activity = True
                    elif in_activity and line.casefold().startswith(("future charges", "view all")):
                        break
                    elif in_activity:
                        activity.append(line)
                if in_activity:
                    amounts = labeled_totals(activity, RENT_PAYMENT, payment_row=True)
                    paid_in_full = len(amounts) == 1 and "no balance due" in normalized
                    return known_bill("rent", amounts, "Payment in Transaction activity", ready=paid_in_full)
            return known_bill("rent", [], "Payment in Transaction activity")
    return {"category": "other", **find_total(text)}


def split_message(cents, people, category="other"):
    share = (cents + people - 1) // people
    return (
        f"**{BILL_TYPES[category]}**\nTotal: **{format_money(cents)}** across **{people}** people\n"
        f"**{format_money(share)} per person**"
    )


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def send_to_discord(webhook, filename, document, content):
    payload = {
        "content": content,
        "allowed_mentions": {"parse": []},
        "attachments": [{"id": 0, "filename": filename}],
    }
    boundary = uuid4().hex
    file_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
        f"Content-Type: application/json\r\n\r\n{json.dumps(payload)}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"{filename}\"\r\n"
        f"Content-Type: {file_type}\r\n\r\n".encode(),
        document,
        f"\r\n--{boundary}--\r\n".encode(),
    ]
    request = Request(webhook + "?wait=true", data=b"".join(parts), headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": "ReceiptSplitter/1.0",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            message = json.load(response)
    except HTTPError as error:
        if error.code == 413:
            raise ValueError("Discord rejected the attachment size. Try a smaller file.") from None
        if error.code == 429:
            raise ValueError("Discord is rate limiting the webhook. Wait briefly and try again.") from None
        if error.code >= 500:
            raise ValueError("Discord could not confirm delivery. Check the channel before trying again.") from None
        raise ValueError(f"Discord rejected the post (HTTP {error.code}). Check the webhook and channel.") from None
    except (URLError, OSError, ValueError):
        raise ValueError("Discord could not confirm delivery. Check the channel before trying again.") from None
    ids = [str(message.get(key, "")) for key in ("guild_id", "channel_id", "id")]
    return "https://discord.com/channels/" + "/".join(ids) if all(i.isdigit() for i in ids) else ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, status, content, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, status, data):
        self.send_body(status, json.dumps(data).encode(), "application/json")

    def same_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if not self.same_host() or self.path != "/":
            self.send_error(404)
            return
        try:
            page = (ROOT / "index.html").read_text()
            page = page.replace("__DISCORD_CONFIGURED__", "true" if self.server.webhook else "false")
            self.send_body(200, page.encode(), "text/html; charset=utf-8")
        except OSError:
            self.send_error(500, "Could not load index.html")

    def do_POST(self):
        if (not self.same_host()
                or self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}"
                or self.headers.get("X-Receipt-Splitter") != "1"):
            self.send_json(403, {"error": "Open the local app in your browser."})
            return
        url = urlsplit(self.path)
        if url.path not in {"/scan", "/post"}:
            self.send_error(404)
            return
        fields = {key: values[0] for key, values in parse_qs(url.query).items()}
        name = fields.get("filename", "")
        extension = Path(name).suffix.lower()
        try:
            if extension not in FILE_TYPES:
                raise ValueError("Choose a PDF or a supported image.")
            filename = re.sub(r"[^A-Za-z0-9_. -]", "_", Path(name).stem)[:100].strip(" .")
            filename = (filename or "receipt") + extension
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BYTES:
                raise ValueError("Choose a file up to 20 MiB.")
            document = self.rfile.read(length)
            if len(document) != length:
                raise ValueError("The upload was interrupted.")
            if url.path == "/scan":
                result = self.scan(document, extension)
            else:
                result = self.publish(fields, document, filename)
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
            return
        self.send_json(200, result)

    def scan(self, document, extension):
        try:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / ("receipt" + extension)
                path.write_bytes(document)
                scanned = subprocess.run([self.server.ocr, str(path)], capture_output=True,
                                         text=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("OCR could not finish. Enter the total manually.") from None
        if scanned.returncode:
            detail = "OCR supports PDFs of up to 20 pages." if "20 pages" in scanned.stderr else "OCR could not read this file."
            raise ValueError(detail + " Enter the total manually.")
        return scan_receipt(scanned.stdout)

    def publish(self, fields, document, filename):
        if not self.server.webhook:
            raise ValueError("Restart the script with a Discord webhook to enable posting.")
        cents = money_to_cents(fields.get("total", ""))
        people = fields.get("people", "")
        if not re.fullmatch(r"\d{1,2}", people) or not 2 <= int(people) <= 99:
            raise ValueError("Enter a household size from 2 to 99.")
        category = fields.get("category", "other")
        if category not in BILL_TYPES:
            raise ValueError("Choose one of the available charge types.")
        key = fields.get("post_id", "")
        if not re.fullmatch(r"[a-f0-9-]{36}", key):
            raise ValueError("Reload the page before posting.")
        with self.server.post_lock:
            if key in self.server.posts:
                return self.server.posts[key]
            content = split_message(cents, int(people), category)
            link = send_to_discord(self.server.webhook, filename, document, content)
            result = {"link": link}
            self.server.posts[key] = result
            return result


def read_local_webhook(path):
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return ""
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip() == "DISCORD_WEBHOOK_URL":
            value = value.strip()
            if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1]
            return value
    return ""


def main():
    parser = argparse.ArgumentParser(description="Split a receipt and post it to a Discord channel.")
    parser.add_argument("--preview", action="store_true", help="Run without a Discord webhook.")
    parser.add_argument("--no-browser", action="store_true", help="Print the URL without opening it.")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    webhook = ""
    if not args.preview:
        webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        if not webhook:
            try:
                webhook = read_local_webhook(ROOT / ".env")
            except (OSError, UnicodeError):
                parser.error("Could not read .env beside the script. Check its permissions and save it as UTF-8.")
        if not webhook:
            webhook = getpass("Discord webhook URL (press Enter for preview only): ").strip()
        if webhook and not WEBHOOK_PATTERN.fullmatch(webhook):
            parser.error("Use the webhook URL copied from Discord, without any query parameters.")
    cache = Path.home() / "Library" / "Caches" / "ReceiptSplitter"
    cache.mkdir(parents=True, exist_ok=True)
    ocr = cache / "read_receipt"
    source = ROOT / "read_receipt.swift"
    if not ocr.exists() or ocr.stat().st_mtime < source.stat().st_mtime:
        with tempfile.TemporaryDirectory(dir=cache) as folder:
            binary = Path(folder) / "read_receipt"
            try:
                subprocess.run(["swiftc", str(source), "-o", str(binary)], check=True)
            except (OSError, subprocess.CalledProcessError):
                parser.exit(1, "Could not build OCR. On macOS, install the command line tools with xcode-select --install.\n")
            binary.replace(ocr)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.webhook = webhook
        server.ocr = str(ocr)
        server.posts = {}
        server.post_lock = Lock()
        url = f"http://127.0.0.1:{server.server_port}"
        print(f"Receipt Splitter is running at {url}. Press Control-C to stop.", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
