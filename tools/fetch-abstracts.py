# -*- coding: utf-8 -*-
"""Collect the public abstract of every publication into tools/abstracts.json.

    python tools/fetch-abstracts.py              # fetch only what is missing
    python tools/fetch-abstracts.py --refresh    # fetch everything again
    python tools/fetch-abstracts.py --only pub-9 pub-13

This is the only networked step of the publication pages, and it is run by hand: the page
generator (tools/build-pub-pages.py) reads the cached file and never touches the network, so
CI stays deterministic. An abstract written in tools/abstracts.json with "source": "manual" is
never overwritten; use it for papers whose abstract no service exposes.

Sources, tried in order for each publication (first hit wins):
  arXiv API · Zenodo API · OpenAlex (by DOI) · Crossref (by DOI) · the abstract meta tags of
  the ARPI (IRIS, University of Pisa) record page · those of the publisher page the DOI resolves to.
"""
from __future__ import annotations

import argparse
import html as htmllib
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "tools", "abstracts.json")
UA = "Mozilla/5.0 (compatible; abstract-fetcher/1.0)"
MIN_LEN = 200  # anything shorter is a stub, not an abstract


def get(url, accept="*/*"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def clean(text):
    if not text:
        return ""
    text = re.sub(r"(?s)<jats:title>.*?</jats:title>", " ", text)  # Crossref "Abstract" heading
    text = re.sub(r"<[^>]+>", " ", text)
    text = htmllib.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(Abstract|ABSTRACT)[\s.:—-]+", "", text)
    return text


def from_arxiv(url):
    m = re.search(r"arxiv\.org/abs/([\w.\-/]+?)(?:v\d+)?$", url)
    if not m:
        return None
    xml = get("https://export.arxiv.org/api/query?id_list=" + m.group(1))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entry = ET.fromstring(xml).find("a:entry", ns)
    summary = entry.find("a:summary", ns) if entry is not None else None
    return clean(summary.text) if summary is not None else None


def from_zenodo(url):
    m = re.search(r"zenodo\.org/records?/(\d+)", url)
    if not m:
        return None
    data = json.loads(get("https://zenodo.org/api/records/" + m.group(1), "application/json"))
    return clean(data.get("metadata", {}).get("description"))


def doi_of(url):
    m = re.search(r"doi\.org/(10\.[^\s?#]+)", url)
    return urllib.parse.unquote(m.group(1)) if m else None


def from_openalex(doi):
    data = json.loads(get("https://api.openalex.org/works/doi:" + urllib.parse.quote(doi, safe="/"),
                          "application/json"))
    inv = data.get("abstract_inverted_index")
    if not inv:
        return None
    words = sorted((pos, w) for w, positions in inv.items() for pos in positions)
    return clean(" ".join(w for _, w in words))


def from_crossref(doi):
    data = json.loads(get("https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/"),
                          "application/json"))
    return clean(data.get("message", {}).get("abstract"))


def from_meta(url):
    """Abstract from the meta tags of a landing page (ARPI record, or the publisher page a DOI
    resolves to). Only tags that carry the abstract itself, so a site blurb never slips in."""
    page = get(url, "text/html")
    for name in ("citation_abstract", "DCTERMS.abstract", "dc.description", "DC.description",
                 "description", "og:description"):
        for m in re.finditer(r'<meta[^>]+(?:name|property)="%s"[^>]+content="([^"]*)"' % re.escape(name), page, re.I):
            text = clean(m.group(1))
            if len(text) >= MIN_LEN and not text.endswith("…") and not text.endswith("..."):
                return text
    return None


def candidates(pub):
    """(source label, url, fetcher) in order of preference."""
    links = {i["label"]: i["url"] for i in pub.get("identifiers", [])}
    out = []
    for label, url in links.items():
        if label == "arXiv":
            out.append(("arXiv", url, lambda u=url: from_arxiv(u)))
    for label, url in links.items():
        if label == "Zenodo":
            out.append(("Zenodo", url, lambda u=url: from_zenodo(u)))
    for label, url in links.items():
        doi = doi_of(url)
        if label == "SSRN" and not doi:
            m = re.search(r"abstract=(\d+)", url)
            doi = m and "10.2139/ssrn." + m.group(1)
        if doi:
            out.append(("OpenAlex", "https://doi.org/" + doi, lambda d=doi: from_openalex(d)))
            out.append(("Crossref", "https://doi.org/" + doi, lambda d=doi: from_crossref(d)))
    for label, url in links.items():
        if label == "ARPI":
            out.append(("ARPI", url, lambda u=url: from_meta(u)))
    for label, url in links.items():
        doi = doi_of(url)
        if doi:
            out.append(("Publisher", "https://doi.org/" + doi, lambda u="https://doi.org/" + doi: from_meta(u)))
    # one DOI reached through two labels would be asked twice
    seen, unique = set(), []
    for c in out:
        if (c[0], c[1]) not in seen:
            seen.add((c[0], c[1]))
            unique.append(c)
    return unique


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()

    profile = json.load(io.open(os.path.join(ROOT, "profile.json"), encoding="utf-8"))
    cache = json.load(io.open(OUT, encoding="utf-8")) if os.path.exists(OUT) else {}

    found = missing = 0
    for pub in profile["publications"]:
        pid = pub["id"]
        if args.only and pid not in args.only:
            continue
        old = cache.get(pid)
        if old and (old.get("source") == "manual" or not args.refresh):
            continue
        hit = None
        for source, url, fetch in candidates(pub):
            try:
                text = fetch()
            except Exception as e:  # one service being down must not stop the others
                print("  %s %s: %s" % (pid, source, e.__class__.__name__))
                text = None
            time.sleep(1)  # be polite: these are free public services
            if text and len(text) >= MIN_LEN:
                hit = {"abstract": text, "source": source, "sourceUrl": url}
                break
        if hit:
            cache[pid] = hit
            found += 1
            print("%-7s %-8s %4d chars  %s" % (pid, hit["source"], len(hit["abstract"]), pub["title"][:60]))
        else:
            missing += 1
            print("%-7s --       none        %s" % (pid, pub["title"][:60]))

    ordered = {k: cache[k] for k in sorted(cache, key=lambda k: int(k.split("-")[1]))}
    io.open(OUT, "w", encoding="utf-8", newline="\n").write(
        json.dumps(ordered, indent=2, ensure_ascii=False) + "\n")
    print("\nfetched %d, still without an abstract %d, cached in total %d" % (found, missing, len(ordered)))


if __name__ == "__main__":
    sys.exit(main())
