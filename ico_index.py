"""
A compact, read-only index of the ICO register of data protection fee payers.

The ICO publishes every live registration as a daily download (~1.4 million
entries, ~270 MB zipped CSV). The register has no company numbers, so the only
way to look a company up is by name, corroborated by postcode.

We keep none of the register itself. Each normalised name, and each
name|postcode pair, is reduced to a 64-bit hash and stored in a sorted array.
That answers the one question we ask ("is there an entry with this name, and
this postcode?") in about 20 MB of memory, without holding 1.4 million
organisations' addresses.

    python ico_index.py build  ico_index.bin        # download + build
    python ico_index.py lookup ico_index.bin "ACME LTD" "SW1A 1AA"

THE RULE: a miss means "we could not find you", never "you are not
registered". Trading names and address typos make real registrations look
absent.
"""

import bisect
import csv
import hashlib
import io
import re
import struct
import sys
import urllib.request
import zipfile
from array import array
from datetime import date

LISTING_URL = ("https://ico.org.uk/about-the-ico/what-we-do/"
               "register-of-fee-payers/download-the-register/")
MAGIC = b"ICOIDX01"

# Kept identical to acdata-leads/ico_gap.py so both systems agree on a match.
NOISE = re.compile(r"\b(LIMITED|LTD|PLC|LLP|LP|THE|COMPANY|CO|UK|GROUP)\b")


def normalise(name):
    s = re.sub(r"[^A-Z0-9 ]", " ", (name or "").upper())
    s = NOISE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def postcode(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _h(s):
    return int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "big")


class Index:
    def __init__(self, names, pairs, built, live):
        self.names, self.pairs, self.built, self.live = names, pairs, built, live

    @staticmethod
    def _has(arr, value):
        i = bisect.bisect_left(arr, value)
        return i < len(arr) and arr[i] == value

    def lookup(self, company_name, company_postcode):
        """'found' (name and postcode match), 'name_only' (a same-named entry
        elsewhere — could be a different organisation), or 'not_found'."""
        n = normalise(company_name)
        if not n:
            return "not_found"
        pc = postcode(company_postcode)
        if pc and self._has(self.pairs, _h(f"{n}|{pc}")):
            return "found"
        if self._has(self.names, _h(n)):
            return "name_only"
        return "not_found"

    def to_bytes(self):
        head = MAGIC + self.built.encode().ljust(10) + struct.pack(
            "<QQQ", self.live, len(self.names), len(self.pairs))
        return head + self.names.tobytes() + self.pairs.tobytes()

    @classmethod
    def from_bytes(cls, blob):
        if blob[:8] != MAGIC:
            raise ValueError("not an ICO index file")
        built = blob[8:18].decode().strip()
        live, nn, np_ = struct.unpack("<QQQ", blob[18:42])
        names, pairs = array("Q"), array("Q")
        names.frombytes(blob[42:42 + nn * 8])
        pairs.frombytes(blob[42 + nn * 8:42 + (nn + np_) * 8])
        return cls(names, pairs, built, live)


def _download_url():
    req = urllib.request.Request(LISTING_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        html = r.read().decode("utf8", "ignore")
    m = re.search(r'href="(/media2/[^"]+register-of-data-controllers[^"]+\.zip)"', html)
    if not m:
        sys.exit("Could not find the register download link on " + LISTING_URL)
    return "https://ico.org.uk" + m.group(1)


def build():
    url = _download_url()
    print(f"Downloading {url.rsplit('/', 1)[-1]} ...", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=900) as r:
        blob = r.read()
    today = date.today().isoformat()
    names, pairs, live = set(), set(), 0
    z = zipfile.ZipFile(io.BytesIO(blob))
    member = next(n for n in z.namelist() if n.lower().endswith(".csv"))
    with z.open(member) as fh:
        for row in csv.DictReader(io.TextIOWrapper(fh, encoding="utf8", errors="ignore")):
            if (row.get("End_date_of_registration") or "9999") < today:
                continue  # lapsed: treat as not registered
            live += 1
            pc = postcode(row.get("Organisation_postcode"))
            for candidate in [row.get("Organisation_name")] + \
                    (row.get("Trading_names") or "").split(";"):
                n = normalise(candidate)
                if n:
                    names.add(_h(n))
                    pairs.add(_h(f"{n}|{pc}"))
    idx = Index(array("Q", sorted(names)), array("Q", sorted(pairs)), today, live)
    print(f"{live:,} live registrations -> {len(names):,} names, "
          f"{len(pairs):,} name+postcode pairs")
    return idx


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "build":
        data = build().to_bytes()
        open(sys.argv[2], "wb").write(data)
        print(f"Wrote {sys.argv[2]} ({len(data) / 1e6:.1f} MB)")
    elif len(sys.argv) >= 4 and sys.argv[1] == "lookup":
        idx = Index.from_bytes(open(sys.argv[2], "rb").read())
        print(idx.lookup(sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else ""),
              f"(register of {idx.built})")
    else:
        sys.exit(__doc__)
