#!/usr/bin/env python3
"""
khqr.py — turn a static ABA merchant KHQR into a per-amount QR.

A static KHQR is EMVCo TLV. To charge a specific amount you:
  - set tag 01 to "12" (dynamic)
  - insert or replace tag 54 with the amount
  - set the right currency in tag 53 (116 = USD, 410 = KHR)
  - recompute tag 63, CRC16-CCITT-FALSE over everything up to and including "6304"

    python khqr.py --qr "<static payload>" --amount 3.00 --currency USD --out qr.png
    python khqr.py --selftest
"""

import argparse
import sys


def tlv_parse(payload):
    out = []
    i = 0
    n = len(payload)
    while i + 4 <= n:
        tag = payload[i:i + 2]
        try:
            ln = int(payload[i + 2:i + 4])
        except ValueError:
            raise ValueError("bad length at %d: %r" % (i, payload[i:i + 4]))
        val = payload[i + 4:i + 4 + ln]
        if len(val) != ln:
            raise ValueError("truncated tag %s" % tag)
        out.append((tag, val))
        i += 4 + ln
    return out


def tlv_build(pairs):
    buf = []
    for tag, val in pairs:
        ln = len(val)
        if ln > 99:
            raise ValueError("value too long for tag %s" % tag)
        buf.append("%s%02d%s" % (tag, ln, val))
    return "".join(buf)


def crc16(payload):
    crc = 0xFFFF
    for ch in payload:
        crc ^= ord(ch) << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return "%04X" % crc


def make(payload, amount, currency="USD"):
    """Return a new QR payload charging exactly `amount`.

    Currency tag: ABA PayWay itself emits 840 for USD (ISO 4217). The older
    Bakong code 116 made the ABA app fall back to the merchant account's riel.
    """
    pairs = tlv_parse(payload)
    cur = "840" if currency.upper() == "USD" else "410"

    out = []
    seen = set()
    for tag, val in pairs:
        if tag == "63":
            continue
        if tag == "01":
            val = "12"                       # 12 = dynamic (has an amount)
        elif tag == "53":
            val = cur
        elif tag == "54":
            val = amount
            seen.add("54")
            out.append((tag, val))
            continue
        out.append((tag, val))

    if "54" not in seen:
        # amount sits after the currency tag, before the country tag
        idx = None
        for i, (t, _) in enumerate(out):
            if t == "58":
                idx = i
                break
        entry = ("54", amount)
        if idx is None:
            out.append(entry)
        else:
            out.insert(idx, entry)

    if not any(t == "53" for t, _ in out):
        out.insert(0, ("53", cur))

    body = tlv_build(out) + "6304"
    return body + crc16(body)


def check(payload):
    """True when the CRC in tag 63 matches the payload."""
    if len(payload) < 4:
        return False
    body = payload[:-4]
    given = payload[-4:].upper()
    return body.endswith("6304") and crc16(body) == given


def render(payload, path, box=8, border=4):
    import qrcode
    img = qrcode.make(payload, box_size=box, border=border)
    img.save(path)
    return path


def selftest():
    # build a valid static sample: 00, 01, 29, 52, 53, 58, 59, 60, 63
    base = tlv_build([
        ("00", "01"),
        ("01", "11"),
        ("29", "abaakhppxxx@abaa"),
        ("52", "5812"),
        ("53", "116"),
        ("58", "KH"),
        ("59", "X4 GAMING"),
        ("60", "PHNOM PENH"),
    ]) + "6304"
    sample = base + crc16(base)
    print("sample  :", sample)
    print("sample ok:", check(sample))
    print("tags    :", len(tlv_parse(sample)))

    built = make(sample, "3.00", "USD")
    print("built   :", built)
    print("crc ok  :", check(built))
    print("amount  :", [v for t, v in tlv_parse(built) if t == "54"])
    print("dynamic :", [v for t, v in tlv_parse(built) if t == "01"])
    print("currency:", [v for t, v in tlv_parse(built) if t == "53"])

    khr = make(sample, "12302", "KHR")
    print("khr     :", [v for t, v in tlv_parse(khr) if t in ("53", "54")], "crc", check(khr))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--qr", help="static KHQR payload string")
    ap.add_argument("--amount")
    ap.add_argument("--currency", default="USD")
    ap.add_argument("--out", default="qr.png")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        selftest()
        sys.exit(0)

    if not a.qr or not a.amount:
        ap.error("--qr and --amount required")

    p = make(a.qr.strip(), a.amount, a.currency)
    print(p)
    print("crc ok:", check(p))
    render(p, a.out)
    print("written:", a.out)
