#!/usr/bin/env python3
"""
rename_papers.py

Automatically renames academic PDF files to "LastName_Year_Title.pdf" using
metadata pulled from the arXiv API (for arXiv preprints) or the Crossref API
(for DOI-bearing papers from other publishers: journals, IEEE, Springer,
Elsevier, etc).

Usage:
    python rename_papers.py /path/to/folder                      # do the renames
    python rename_papers.py /path/to/folder --dry-run             # just show what would happen
    python rename_papers.py /path/to/folder --email you@x.com     # use Crossref's polite pool

Requirements:
    pip install requests pypdf

How it finds an identifier for each file:
    0. Already-renamed check:
       Before anything else, the file's name is compared against the
       "new_name" column of "rename_log.csv" in the target folder. If it's
       there, the file was already renamed by this script on a previous run,
       so it is skipped immediately (no PDF parsing, no API calls).
    1. arXiv:
       a. First, it looks at the filename itself (e.g. "2307.05839v1.pdf").
       b. If that fails, it opens the PDF and scans the first page of text
          for a string like "arXiv:2307.05839".
    2. DOI (used if no arXiv ID was found):
       a. Looks at the filename for a "10.xxxx/xxxx" pattern.
       b. If that fails, opens the PDF and scans the first couple of pages
          for a DOI string (either "doi:10.xxxx/xxxx" or a
          "https://doi.org/10.xxxx/xxxx" URL) and queries Crossref for
          title / year / first author.
    3. If neither an arXiv ID nor a DOI is found, the file is left alone and
       reported as skipped. (This is what happens to files that are already
       nicely named, like "Amiri_2018_ApJ_863_48.pdf" — nothing is touched.)

A log of every rename (old name -> new name) is written to
"rename_log.csv" in the target folder, so you can always undo manually.
"""

import argparse
import csv
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5})(v\d+)?")
ARXIV_API = "http://export.arxiv.org/api/query"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}

# DOIs: "10." then a 4-9 digit registrant code, a slash, then a suffix made
# of the usual "safe" DOI characters. This is intentionally a bit loose
# since DOI suffixes vary a lot between publishers.
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+[A-Za-z0-9])")
CROSSREF_API = "https://api.crossref.org/works/"

MAX_TITLE_WORDS = 8  # how many words of the title to keep in the filename
MAX_TITLE_CHARS = 60  # hard cap on title portion length

LOG_FILENAME = "rename_log.csv"


# ---------------------------------------------------------------------------
# Rename log
# ---------------------------------------------------------------------------


def load_renamed_names(log_path: Path) -> set[str]:
    """Return the set of filenames that previous runs already renamed
    (i.e. every value in the 'new_name' column of rename_log.csv)."""
    if not log_path.exists():
        return set()
    try:
        with open(log_path, newline="") as f:
            reader = csv.DictReader(f)
            return {row["new_name"] for row in reader if row.get("new_name")}
    except (OSError, csv.Error) as e:
        print(f"! could not read {log_path}: {e} (continuing without it)")
        return set()


# ---------------------------------------------------------------------------
# Identifier detection
# ---------------------------------------------------------------------------


def find_arxiv_id_in_filename(filename: str) -> str | None:
    match = ARXIV_ID_RE.search(filename)
    return match.group(1) if match else None


def find_arxiv_id_in_pdf(filepath: Path) -> str | None:
    text = extract_pdf_text(filepath, max_pages=1)
    if not text:
        return None
    match = re.search(r"arXiv:\s*(\d{4}\.\d{4,5})", text)
    return match.group(1) if match else None


def find_doi_in_filename(filename: str) -> str | None:
    # Strip the extension so ".pdf" doesn't get glommed onto a trailing DOI.
    stem = Path(filename).stem
    match = DOI_RE.search(stem)
    return _clean_doi(match.group(1)) if match else None


def find_doi_in_pdf(filepath: Path) -> str | None:
    text = extract_pdf_text(filepath, max_pages=2)
    if not text:
        return None
    match = DOI_RE.search(text)
    return _clean_doi(match.group(1)) if match else None


def _clean_doi(raw: str) -> str:
    # Trim common trailing punctuation that ends up glued on when a DOI
    # appears at the end of a sentence/line in extracted PDF text.
    return raw.rstrip(".,;)]}>")


def extract_pdf_text(filepath: Path, max_pages: int = 1) -> str | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(str(filepath))
        if not reader.pages:
            return None
        pages = reader.pages[:max_pages]
        return "\n".join(p.extract_text() or "" for p in pages)
    except Exception:
        return None


def identify_paper(pdf: Path) -> tuple[str, str, str] | None:
    """Returns (kind, identifier, source) where kind is 'arxiv' or 'doi',
    or None if nothing was found."""
    arxiv_id = find_arxiv_id_in_filename(pdf.name)
    if arxiv_id:
        return ("arxiv", arxiv_id, "filename")

    arxiv_id = find_arxiv_id_in_pdf(pdf)
    if arxiv_id:
        return ("arxiv", arxiv_id, "pdf text")

    doi = find_doi_in_filename(pdf.name)
    if doi:
        return ("doi", doi, "filename")

    doi = find_doi_in_pdf(pdf)
    if doi:
        return ("doi", doi, "pdf text")

    return None


# ---------------------------------------------------------------------------
# Metadata fetching
# ---------------------------------------------------------------------------


def fetch_metadata_arxiv(arxiv_id: str) -> dict | None:
    try:
        resp = requests.get(ARXIV_API, params={"id_list": arxiv_id}, timeout=15)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"    ! network error fetching {arxiv_id}: {e}")
        return None

    root = ET.fromstring(resp.text)
    entry = root.find("atom:entry", ATOM_NS)
    if entry is None:
        return None

    title_el = entry.find("atom:title", ATOM_NS)
    published_el = entry.find("atom:published", ATOM_NS)
    authors = entry.findall("atom:author/atom:name", ATOM_NS)

    if title_el is None or published_el is None or not authors:
        return None

    title = " ".join(title_el.text.split())  # collapse whitespace/newlines
    year = published_el.text[:4]
    first_author = authors[0].text.strip()

    return {"title": title, "year": year, "first_author": first_author}


def fetch_metadata_doi(doi: str, email: str | None) -> dict | None:
    headers = {}
    if email:
        # Crossref's "polite pool": include contact info in the User-Agent
        # for faster, more reliable responses.
        headers["User-Agent"] = f"rename_papers.py (mailto:{email})"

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

    title_list = msg.get("title") or []
    if not title_list:
        return None
    title = " ".join(title_list[0].split())

    year = _extract_year(msg)
    if year is None:
        return None

    authors = msg.get("author") or []
    if authors and authors[0].get("family"):
        first_author = authors[0]["family"]
    elif authors and authors[0].get("name"):
        # Some entries (e.g. organizations) only have a "name" field.
        first_author = authors[0]["name"]
    else:
        first_author = "Unknown"

    return {"title": title, "year": str(year), "first_author": first_author}


def _extract_year(msg: dict) -> int | None:
    for key in ("published-print", "published-online", "published", "issued"):
        date_parts = msg.get(key, {}).get("date-parts")
        if date_parts and date_parts[0] and date_parts[0][0]:
            return date_parts[0][0]
    return None


def fetch_metadata(kind: str, identifier: str, email: str | None) -> dict | None:
    if kind == "arxiv":
        return fetch_metadata_arxiv(identifier)
    elif kind == "doi":
        return fetch_metadata_doi(identifier, email)
    return None


# ---------------------------------------------------------------------------
# Filename construction
# ---------------------------------------------------------------------------


def last_name(full_name: str) -> str:
    # Heuristic: last space-separated token is the surname.
    # Handles "Jane Q. Smith" -> "Smith", "Jane Smith" -> "Smith".
    parts = full_name.strip().split()
    return parts[-1] if parts else full_name.strip()


def sanitize_title(title: str) -> str:
    # Strip characters that are awkward in filenames.
    cleaned = re.sub(r"[^\w\s-]", "", title)
    words = cleaned.split()[:MAX_TITLE_WORDS]
    short = "_".join(words)
    return short[:MAX_TITLE_CHARS].rstrip("_")


def sanitize_name(name: str) -> str:
    return re.sub(r"[^\w-]", "", name)


def build_filename(meta: dict, suffix: str) -> str:
    ln = sanitize_name(last_name(meta["first_author"])) or "Unknown"
    yr = meta["year"]
    title = sanitize_title(meta["title"]) or "Untitled"
    return f"{ln}_{yr}_{title}{suffix}"


def unique_path(target: Path) -> Path:
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    n = 2
    while True:
        candidate = target.with_name(f"{stem}_{n}{suffix}")
        if not candidate.exists():
            return candidate
        n += 1


# ---------------------------------------------------------------------------
# Main processing
# ---------------------------------------------------------------------------


def process_folder(folder: Path, dry_run: bool, email: str | None) -> None:
    pdfs = sorted(p for p in folder.iterdir() if p.suffix.lower() == ".pdf")
    if not pdfs:
        print("No PDF files found.")
        return

    log_path = folder / LOG_FILENAME
    already_renamed = load_renamed_names(log_path)

    log_rows = []

    for pdf in pdfs:
        print(f"\n{pdf.name}")

        # Skip anything this script has already renamed in a previous run:
        # no PDF parsing and no API calls needed.
        if pdf.name in already_renamed:
            print(f"    -> already renamed (found in {LOG_FILENAME}), skipping")
            continue

        found = identify_paper(pdf)
        if not found:
            print("    -> no arXiv ID or DOI found, skipping (leaving as-is)")
            continue

        kind, identifier, source = found
        label = "arXiv ID" if kind == "arxiv" else "DOI"
        print(f"    found {label} {identifier} (from {source}), fetching metadata...")

        meta = fetch_metadata(kind, identifier, email)
        # Be polite to the APIs: arXiv asks for a delay between requests;
        # Crossref is more lenient but a short pause is still considerate.
        time.sleep(3 if kind == "arxiv" else 1)

        if not meta:
            print("    ! could not fetch metadata, skipping")
            continue

        new_name = build_filename(meta, pdf.suffix.lower())
        if new_name == pdf.name:
            print("    -> already correctly named")
            continue

        new_path = unique_path(pdf.with_name(new_name))
        print(f"    -> {new_path.name}")
        log_rows.append([pdf.name, new_path.name, kind, identifier])

        if not dry_run:
            pdf.rename(new_path)

    if log_rows and not dry_run:
        write_header = not log_path.exists()
        with open(log_path, "a", newline="") as f:
            writer = csv.writer(f)
            if write_header:
                writer.writerow(["old_name", "new_name", "id_type", "identifier"])
            writer.writerows(log_rows)
        print(f"\nLogged {len(log_rows)} rename(s) to {log_path}")

    if dry_run:
        print("\n(dry run - no files were actually renamed)")


def main():
    parser = argparse.ArgumentParser(
        description="Rename arXiv/DOI-bearing PDFs to LastName_Year_Title.pdf"
    )
    parser.add_argument("folder", type=Path, help="Folder containing the PDFs")
    parser.add_argument(
        "--dry-run", action="store_true", help="Show what would happen without renaming"
    )
    parser.add_argument(
        "--email",
        default=None,
        help="Contact email for Crossref's polite pool (optional, recommended)",
    )
    args = parser.parse_args()

    if not args.folder.is_dir():
        print(f"Error: {args.folder} is not a folder", file=sys.stderr)
        sys.exit(1)

    process_folder(args.folder, args.dry_run, args.email)


if __name__ == "__main__":
    main()
