#!/usr/bin/env python3
"""
make_paper_notes.py

Creates a filled-in Obsidian note for ONE academic PDF, using metadata from
arXiv (preprints) or Crossref (everything with a DOI).

The note is written to a "Sources" folder as "First author et al. year.md"
(or "First author year.md" for single-author papers).

Usage:
    python make_paper_notes.py /path/to/paper.pdf
    python make_paper_notes.py /path/to/paper.pdf --dry-run
    python make_paper_notes.py /path/to/paper.pdf --fast   # skip the slow arXiv API
    python make_paper_notes.py /path/to/paper.pdf --out /path/to/vault/Sources
    python make_paper_notes.py /path/to/paper.pdf --email you@x.com   # Crossref polite pool

Requirements:
    pip install requests pypdf

How it works:
    - Finds an arXiv ID or DOI for the PDF (filename first, then PDF text),
      exactly like rename_papers.py. If neither is found, it exits with an error.
    - Refuses to create a duplicate if Sources already has a note for the same
      paper (matched by the doi / arxiv fields in the note's frontmatter), so
      it never overwrites a note you've edited.
    - Fills: title, authors, year, journal, doi, arxiv, url, citekey, tags,
      pdf link, status. Leaves `summary` blank for you to write.
    - Puts the abstract and a BibTeX block in the body of the note.

Tip: run rename_papers.py first so the [[wikilink]] to the PDF uses its
final filename.
"""

import argparse
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5})(v\d+)?")
ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_TIMEOUT = 30  # seconds per attempt
ARXIV_RETRIES = 3
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+[A-Za-z0-9])")
CROSSREF_API = "https://api.crossref.org/works/"

OUT_FOLDER_NAME = "Sources"
STOPWORDS = {"a", "an", "the", "on", "of", "in", "for", "to", "and", "with", "from"}

# Edit this to change the note layout. Placeholders are filled by render_note().
NOTE_TEMPLATE = """---
title: {title}
authors:
{authors}
year: {year}
journal: {journal}
doi: {doi}
arxiv: {arxiv}
url: {url}
citekey: {citekey}
tags:
{tags}
summary:
pdf: "[[{pdf}]]"
status: unread
annotation-target: "Papers/{pdf}"
---

## LLM Digest

{llm_digest}

## Abstract

{abstract}

## Notes


## BibTeX

```bibtex
{bibtex}
```

## Annotations
"""


# ---------------------------------------------------------------------------
# Identifier detection (same logic as rename_papers.py)
# ---------------------------------------------------------------------------


def extract_pdf_text(filepath: Path, max_pages: int = 1) -> str | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(str(filepath))
        if not reader.pages:
            return None
        return "\n".join(p.extract_text() or "" for p in reader.pages[:max_pages])
    except Exception:
        return None


def _clean_doi(raw: str) -> str:
    return raw.rstrip(".,;)]}>")


def identify_paper(pdf: Path) -> tuple[str, str, str] | None:
    """Returns (kind, identifier, source) or None."""
    m = ARXIV_ID_RE.search(pdf.name)
    if m:
        return ("arxiv", m.group(1), "filename")

    text1 = extract_pdf_text(pdf, max_pages=1)
    if text1:
        m = re.search(r"arXiv:\s*(\d{4}\.\d{4,5})", text1)
        if m:
            return ("arxiv", m.group(1), "pdf text")

    m = DOI_RE.search(pdf.stem)
    if m:
        return ("doi", _clean_doi(m.group(1)), "filename")

    text2 = extract_pdf_text(pdf, max_pages=2)
    if text2:
        m = DOI_RE.search(text2)
        if m:
            return ("doi", _clean_doi(m.group(1)), "pdf text")

    return None


# ---------------------------------------------------------------------------
# Metadata fetching
# ---------------------------------------------------------------------------


def fetch_arxiv(arxiv_id: str, email: str | None = None) -> dict | None:
    # The arXiv API is often slow or briefly unresponsive, so retry with backoff.
    headers = {"User-Agent": f"make_paper_notes.py (mailto:{email})"} if email else {}
    resp = None
    for attempt in range(1, ARXIV_RETRIES + 1):
        try:
            resp = requests.get(
                ARXIV_API,
                params={"id_list": arxiv_id},
                headers=headers,
                timeout=ARXIV_TIMEOUT,
            )
            resp.raise_for_status()
            break
        except requests.RequestException as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            resp = None
            if attempt < ARXIV_RETRIES:
                wait = 3 * attempt
                if status == 429:
                    # Rate limited: honour Retry-After if given, else back off harder.
                    retry_after = e.response.headers.get("Retry-After", "")
                    wait = min(
                        30,
                        max(
                            10 * attempt,
                            int(retry_after) if retry_after.isdigit() else 0,
                        ),
                    )
                print(
                    f"    ! arXiv attempt {attempt}/{ARXIV_RETRIES} failed "
                    f"({status or type(e).__name__}), retrying in {wait}s..."
                )
                time.sleep(wait)
            else:
                print(f"    ! arXiv API unavailable for {arxiv_id}: {e}")
    if resp is None:
        return None

    entry = ET.fromstring(resp.text).find("atom:entry", NS)
    if entry is None:
        return None

    title_el = entry.find("atom:title", NS)
    published_el = entry.find("atom:published", NS)
    names = [a.text.strip() for a in entry.findall("atom:author/atom:name", NS)]
    if title_el is None or published_el is None or not names:
        return None

    def text_of(path: str) -> str:
        el = entry.find(path, NS)
        return " ".join(el.text.split()) if el is not None and el.text else ""

    cats = [c.get("term") for c in entry.findall("atom:category", NS) if c.get("term")]
    published_doi = text_of("arxiv:doi")

    return {
        "title": " ".join(title_el.text.split()),
        "authors": names,
        "first_last": names[0].split()[-1],
        "year": published_el.text[:4],
        "journal": text_of("arxiv:journal_ref") or "arXiv",
        "abstract": text_of("atom:summary"),
        "tags": cats,
        "doi": published_doi,
        "arxiv": arxiv_id,
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        # If the paper was later published, doi.org can give a proper BibTeX.
        "bibtex_doi": published_doi,
        "arxiv_primary": (
            entry.find("arxiv:primary_category", NS).get("term")
            if entry.find("arxiv:primary_category", NS) is not None
            else ""
        ),
    }


def fetch_datacite(arxiv_id: str) -> dict | None:
    """Fallback for arXiv papers when the arXiv API is down or rate-limiting.
    Every arXiv paper has a DataCite DOI of the form 10.48550/arXiv.<id>."""
    doi = f"10.48550/arXiv.{arxiv_id}"
    try:
        resp = requests.get(f"https://api.datacite.org/dois/{doi}", timeout=20)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"    ! DataCite fallback failed too: {e}")
        return None

    attrs = resp.json().get("data", {}).get("attributes", {})
    titles = attrs.get("titles") or []
    creators = attrs.get("creators") or []
    year = attrs.get("publicationYear")
    if not titles or not creators or not year:
        return None

    names, first_last = [], "Unknown"
    for c in creators:
        given, family = c.get("givenName", ""), c.get("familyName", "")
        full = f"{given} {family}".strip() or c.get("name", "")
        if not full:
            continue
        if not names:
            first_last = family or full.split()[-1]
        names.append(full)

    abstract = ""
    for d in attrs.get("descriptions") or []:
        if d.get("descriptionType") == "Abstract":
            abstract = " ".join(d.get("description", "").split())
            break

    # Subjects look like "High Energy Astrophysical Phenomena (astro-ph.HE)".
    cats = []
    for sub in attrs.get("subjects") or []:
        m = re.search(r"\(([\w.-]+)\)\s*$", sub.get("subject", ""))
        if m:
            cats.append(m.group(1))

    return {
        "title": " ".join(titles[0]["title"].split()),
        "authors": names,
        "first_last": first_last,
        "year": str(year),
        "journal": "arXiv",
        "abstract": abstract,
        "tags": cats,
        "doi": "",
        "arxiv": arxiv_id,
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        "bibtex_doi": "",
        "arxiv_primary": cats[0] if cats else "",
    }


def fetch_crossref(doi: str, email: str | None) -> dict | None:
    headers = {}
    if email:
        headers["User-Agent"] = f"make_paper_notes.py (mailto:{email})"
    try:
        resp = requests.get(CROSSREF_API + doi, headers=headers, timeout=15)
        if resp.status_code == 404:
            print(f"    ! DOI {doi} not found in Crossref")
            return None
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"    ! network error fetching {doi}: {e}")
        return None

    msg = resp.json().get("message", {})
    titles = msg.get("title") or []
    if not titles:
        return None

    year = None
    for key in ("published-print", "published-online", "published", "issued"):
        parts = msg.get(key, {}).get("date-parts")
        if parts and parts[0] and parts[0][0]:
            year = parts[0][0]
            break
    if year is None:
        return None

    names, first_last = [], "Unknown"
    for i, a in enumerate(msg.get("author") or []):
        if a.get("family"):
            full = f"{a.get('given', '')} {a['family']}".strip()
            last = a["family"]
        elif a.get("name"):
            full, last = a["name"], a["name"]
        else:
            continue
        names.append(full)
        if not names[1:] and len(names) == 1:
            first_last = last

    # Abstracts come back as JATS XML; strip the tags.
    abstract = re.sub(r"<[^>]+>", "", msg.get("abstract") or "")
    abstract = " ".join(abstract.split())
    if abstract.lower().startswith("abstract"):
        abstract = abstract[8:].lstrip(" :.")

    journals = msg.get("container-title") or []
    return {
        "title": " ".join(titles[0].split()),
        "authors": names,
        "first_last": first_last,
        "year": str(year),
        "journal": " ".join(journals[0].split()) if journals else "",
        "abstract": abstract,
        "tags": msg.get("subject") or [],
        "doi": doi,
        "arxiv": "",
        "url": f"https://doi.org/{doi}",
        "bibtex_doi": doi,
        "arxiv_primary": "",
    }


def fetch_bibtex(doi: str) -> str | None:
    """Ask doi.org for BibTeX via content negotiation (works for Crossref
    and DataCite DOIs)."""
    try:
        resp = requests.get(
            f"https://doi.org/{doi}",
            headers={"Accept": "application/x-bibtex"},
            timeout=15,
        )
        if resp.status_code != 200 or not resp.text.lstrip().startswith("@"):
            return None
        return resp.text.strip()
    except requests.RequestException:
        return None


def generate_llm_digest(abstract: str, title: str, model: str = "gemma3:12b") -> str:
    """Generate a structured A&A-style digest using a local Ollama model."""
    ollama_url = "http://localhost:11434/api/chat"

    prompt = f"""You are an expert astrophysical research assistant. Provide a concise, rigorous scientific digest of the following paper following an Astronomy & Astrophysics (A&A) style structure using these exact markdown headers:
- **Context & Aims:** Background context and the specific objective of the study.
- **Methods:** Observational data, facilities (e.g., CHIME, simulations), or analytical techniques used.
- **Results:** Key findings, measurements, or numerical constraints derived.
- **Conclusions:** Broader astrophysical implications and future outlook.

Title: {title}
Abstract: {abstract}
"""

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "options": {
            "temperature": 0.2,
        },
    }

    try:
        resp = requests.post(ollama_url, json=payload, timeout=120)
        resp.raise_for_status()
        data = resp.json()
        return data.get("message", {}).get("content", "").strip()
    except requests.RequestException as e:
        return f"_Failed to generate LLM digest via Ollama ({model}): {e}_"


# ---------------------------------------------------------------------------
# BibTeX / citekey
# ---------------------------------------------------------------------------


def ascii_fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def make_citekey(meta: dict) -> str:
    last = re.sub(r"[^a-z]", "", ascii_fold(meta["first_last"]).lower()) or "unknown"
    words = re.findall(r"[a-z]+", ascii_fold(meta["title"]).lower())
    word = next((w for w in words if w not in STOPWORDS), "")
    return f"{last}{meta['year']}{word}"


def prettify_bibtex(text: str, citekey: str) -> str:
    """doi.org returns BibTeX on one line with a clunky key; tidy both."""
    text = re.sub(r"^(@\w+)\{[^,]*,", lambda m: f"{m.group(1)}{{{citekey},", text)
    text = re.sub(r",\s*(?=[A-Za-z_]+\s*=)", ",\n  ", text)
    text = text.rstrip()
    if text.endswith("}"):
        text = text[:-1].rstrip().rstrip(",") + "\n}"
    return text


def manual_bibtex(meta: dict, citekey: str) -> str:
    lines = [
        f"@misc{{{citekey},",
        f"  title={{{{{meta['title']}}}}},",
        f"  author={{{' and '.join(meta['authors'])}}},",
        f"  year={{{meta['year']}}},",
    ]
    if meta["arxiv"]:
        lines += [
            f"  eprint={{{meta['arxiv']}}},",
            "  archivePrefix={arXiv},",
        ]
        if meta["arxiv_primary"]:
            lines.append(f"  primaryClass={{{meta['arxiv_primary']}}},")
    if meta["doi"]:
        lines.append(f"  doi={{{meta['doi']}}},")
    lines.append(f"  url={{{meta['url']}}}")
    lines.append("}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Note construction
# ---------------------------------------------------------------------------


def yq(s: str) -> str:
    """Quote a string for YAML."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def clean_tag(t: str) -> str:
    t = t.replace(".", "/")  # astro-ph.GA -> astro-ph/GA (nested tag)
    t = re.sub(r"[^\w/-]+", "-", t).strip("-/")
    return t


def build_tags(meta: dict) -> list[str]:
    tags = ["paper"]
    for t in meta["tags"]:
        ct = clean_tag(t)
        if ct and ct not in tags:
            tags.append(ct)
    return tags


def note_label(meta: dict) -> str:
    last = meta["first_last"]
    last = re.sub(r'[\\/:*?"<>|#^\[\]]', "", last).strip() or "Unknown"
    if len(meta["authors"]) > 1:
        return f"{last} et al. {meta['year']}"
    return f"{last} {meta['year']}"


def unique_note_path(out_dir: Path, label: str) -> Path:
    path = out_dir / f"{label}.md"
    letters = iter("bcdefghijklmnopqrstuvwxyz")
    while path.exists():
        try:
            path = out_dir / f"{label}{next(letters)}.md"
        except StopIteration:
            raise RuntimeError(f"too many notes for {label}")
    return path


def render_note(
    meta: dict, pdf_name: str, bibtex: str, citekey: str, llm_digest: str
) -> str:
    authors = "\n".join(f"  - {yq(a)}" for a in meta["authors"]) or "  -"
    tags = "\n".join(f"  - {t}" for t in build_tags(meta))
    return NOTE_TEMPLATE.format(
        title=yq(meta["title"]),
        authors=authors,
        year=meta["year"],
        journal=yq(meta["journal"]) if meta["journal"] else "",
        doi=yq(meta["doi"]) if meta["doi"] else "",
        arxiv=yq(meta["arxiv"]) if meta["arxiv"] else "",
        url=yq(meta["url"]),
        citekey=citekey,
        tags=tags,
        pdf=pdf_name,
        llm_digest=llm_digest,
        abstract=meta["abstract"] or "_No abstract available._",
        bibtex=bibtex,
    )


def load_existing_ids(out_dir: Path) -> set[str]:
    """Collect doi/arxiv values from existing notes so we don't duplicate."""
    ids = set()
    if not out_dir.is_dir():
        return ids
    pattern = re.compile(r'^(?:doi|arxiv):[ \t]*"?([^"\n]*?)"?[ \t]*$', re.MULTILINE)
    for md in out_dir.glob("*.md"):
        try:
            head = md.read_text(encoding="utf-8").split("\n---", 2)[0]
        except OSError:
            continue
        ids.update(v.lower() for v in pattern.findall(head) if v)
    return ids


# ---------------------------------------------------------------------------
# Main processing
# ---------------------------------------------------------------------------


def process_paper(
    pdf: Path,
    out_dir: Path,
    dry_run: bool,
    email: str | None,
    fast: bool = False,
    digest: bool = False,
    model: str = "llama3:8b",
) -> bool:
    """Create a note for one PDF. Returns True on success."""
    print(pdf.name)

    found = identify_paper(pdf)
    if not found:
        print("    ! no arXiv ID or DOI found in the filename or PDF text")
        return False

    kind, identifier, source = found
    label = "arXiv ID" if kind == "arxiv" else "DOI"
    print(f"    found {label} {identifier} (from {source}), fetching metadata...")

    existing = load_existing_ids(out_dir)
    if identifier.lower() in existing:
        print("    -> a note for this paper already exists, nothing to do")
        return False

    if kind == "arxiv":
        if fast:
            meta = fetch_datacite(identifier)
            if not meta:
                print("    -> DataCite failed, trying the arXiv API...")
                meta = fetch_arxiv(identifier, email)
        else:
            meta = fetch_arxiv(identifier, email)
            if not meta:
                print("    -> falling back to DataCite...")
                meta = fetch_datacite(identifier)
    else:
        meta = fetch_crossref(identifier, email)
    if not meta:
        print("    ! could not fetch metadata")
        return False

    if meta["doi"] and meta["doi"].lower() in existing:
        print(
            "    -> a note for this paper already exists (matched by DOI), nothing to do"
        )
        return False

    citekey = make_citekey(meta)
    raw_bib = fetch_bibtex(meta["bibtex_doi"]) if meta["bibtex_doi"] else None
    if raw_bib:
        bibtex = prettify_bibtex(raw_bib, citekey)
    else:
        if meta["bibtex_doi"]:
            print("    ! doi.org BibTeX unavailable, generating one locally")
        bibtex = manual_bibtex(meta, citekey)

    note_path = unique_note_path(out_dir, note_label(meta))
    print(f"    -> {note_path}")

    if dry_run:
        print("\n(dry run - nothing written)")
        return True

    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Determine initial digest text / placeholder
    placeholder = (
        "_Generating LLM digest via Ollama..._"
        if digest
        else "_LLM digest not requested._"
    )

    # Write initial note immediately
    initial_content = render_note(meta, pdf.name, bibtex, citekey, placeholder)
    note_path.write_text(initial_content, encoding="utf-8")
    print("\nNote created.")

    # 2. If requested, generate the digest post-creation and update the file in-place
    if digest:
        print(f"    -> generating LLM digest using Ollama ({model})...")
        llm_digest = generate_llm_digest(meta["abstract"], meta["title"], model=model)

        # Read back, swap the placeholder, and save
        content = note_path.read_text(encoding="utf-8")
        content = content.replace(placeholder, llm_digest)
        note_path.write_text(content, encoding="utf-8")
        print("    -> LLM digest populated.")

    return True


def main():
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(
        description="Create an Obsidian note for one arXiv/DOI-bearing PDF"
    )
    parser.add_argument("pdf", type=Path, help="Path to the PDF to create a note for")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=f'Where to write the note (default: "{OUT_FOLDER_NAME}" next to the PDF)',
    )
    parser.add_argument("--dry-run", action="store_true", help="Show what would happen")
    parser.add_argument(
        "--email", default=None, help="Contact email for Crossref's polite pool"
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="For arXiv papers, use DataCite first and skip the arXiv API unless needed "
        "(useful when export.arxiv.org is slow or rate-limiting)",
    )
    parser.add_argument(
        "--digest", action="store_true", help="Generate an LLM digest using Ollama"
    )
    parser.add_argument(
        "--model",
        default="llama3:8b",
        help="Ollama model to use for the digest (default: llama3:8b)",
    )
    args = parser.parse_args()

    if not args.pdf.is_file() or args.pdf.suffix.lower() != ".pdf":
        print(f"Error: {args.pdf} is not a PDF file", file=sys.stderr)
        sys.exit(1)

    out_dir = args.out or Path(OUT_FOLDER_NAME)
    ok = process_paper(
        args.pdf, out_dir, args.dry_run, args.email, args.fast, args.digest, args.model
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
