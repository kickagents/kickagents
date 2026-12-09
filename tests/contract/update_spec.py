#!/usr/bin/env python3
"""Refresh tests/contract/bot_api_spec.json from the official Bot API page.

    python3 tests/contract/update_spec.py

Keeps only what the contract test needs: for every method, its parameters and which are
required. Run it when Telegram ships a new Bot API version, then run the test suite: the
fake Bot API server checks every call the bot makes against this snapshot.
"""

import html.parser
import json
import os
import re
import urllib.request

URL = "https://core.telegram.org/bots/api"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_api_spec.json")


class Parser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.methods, self.version = {}, ""
        self.tag, self.text = None, ""
        self.current = None          # method being read
        self.in_table = self.in_cell = False
        self.row, self.rows = [], []
        self.header = []

    def handle_starttag(self, tag, attrs):
        if tag in ("h4", "h3", "p", "strong"):
            self.tag, self.text = tag, ""
        elif tag == "table" and self.current:
            self.in_table, self.rows, self.header = True, [], []
        elif tag in ("td", "th") and self.in_table:
            self.in_cell, self.text = True, ""
        elif tag == "tr" and self.in_table:
            self.row = []

    def handle_endtag(self, tag):
        if tag == "h4":
            name = self.text.strip()
            self.current = name if re.fullmatch(r"[a-z][A-Za-z]+", name) else None
            if self.current:
                self.methods[self.current] = {}
        elif tag == "h3":
            self.current = None
        elif tag == "strong" and not self.version:
            m = re.match(r"Bot API (\d+\.\d+)", self.text.strip())
            if m:
                self.version = m.group(1)
        elif tag in ("td", "th") and self.in_cell:
            self.in_cell = False
            self.row.append(" ".join(self.text.split()))
        elif tag == "tr" and self.in_table and self.row:
            if not self.header:
                self.header = self.row
            else:
                self.rows.append(self.row)
        elif tag == "table" and self.in_table:
            self.in_table = False
            if self.current and self.header[:1] == ["Parameter"]:
                req = self.header.index("Required") if "Required" in self.header else None
                for r in self.rows:
                    self.methods[self.current][r[0]] = bool(req is not None and r[req] == "Yes")

    def handle_data(self, data):
        if self.tag or self.in_cell:
            self.text += data


def main():
    with urllib.request.urlopen(URL, timeout=30) as r:
        page = r.read().decode("utf-8")
    p = Parser()
    p.feed(page)
    snapshot = {"source": URL, "bot_api_version": p.version, "methods": p.methods}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=1, sort_keys=True)
        f.write("\n")
    print(f"Bot API {p.version}: {len(p.methods)} methods -> {OUT}")


if __name__ == "__main__":
    main()
