#!/usr/bin/env python3
"""
md_to_pandoc.py

Turns an Obsidian draft that cites papers with wikilinks, e.g.

    Bursts repeat [[Sand et al. 2023]], [[Amiri et al. 2018]].

into pandoc-style citations

    Bursts repeat [@sand2023chime; @amiri2018first].

and writes a references.bib built from the BibTeX blocks in your Sources
notes (the ones created by make_paper_notes.py). Only papers you actually
cite end up in references.bib.

Usage:
    python md_to_pandoc.py /path/to/Draft.md
    python md_to_pandoc.py /path/to/Draft.md --sources /path/to/vault/Sources
    python md_to_pandoc.py /path/to/Draft.md --out-dir /path/to/build
    python md_to_pandoc.py /path/to/Draft.md --tex               # also run pandoc -> Draft.tex
    python md_to_pandoc.py /path/to/Draft.md --tex --body-only   # .tex without the preamble
    python md_to_pandoc.py /path/to/Draft.md --tex --cite-engine biblatex

Output (in --out-dir, default: next to the draft):
    <Draft>.pandoc.md   the converted draft (with `bibliography:` set in its
                        YAML header)
    references.bib      BibTeX for every cited paper

Then build with pandoc, e.g.:
    pandoc Draft.pandoc.md --citeproc -o Draft.docx
    pandoc Draft.pandoc.md --citeproc -o Draft.pdf        # needs LaTeX
    pandoc Draft.pandoc.md --natbib -o Draft.tex          # keep \\cite{} for LaTeX

Details:
    - Adjacent links ("[[A]], [[B]]" or "[[A]] [[B]]") are merged into one
      bracket: [@a; @b].
    - Aliases and heading links ([[Note|text]], [[Note#Heading]]) still count
      as citations of Note.
    - Embeds (![[...]]), code blocks, and the draft's YAML header are left
      untouched.
    - Wikilinks that don't match a note in Sources are left as they are and
      listed at the end (they're probably normal internal links).
"""

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

# [[Note]], [[Note|alias]], [[Note#Heading]] -- but not ![[embed]]
LINK = r"(?<!!)\[\[([^\]|#]+?)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]"
LINK_RE = re.compile(LINK)
# One or more links separated only by spaces/tabs and an optional , or ;
RUN_RE = re.compile(rf"{LINK}(?:[ \t]*[,;]?[ \t]*{LINK})*")

BIB_BLOCK_RE = re.compile(r"```bibtex[ \t]*\n(.*?)\n```", re.DOTALL)
BIB_KEY_RE = re.compile(r"^@\w+\s*\{\s*([^,\s]+)\s*,", re.MULTILINE)
CITEKEY_FM_RE = re.compile(r"^citekey:[ \t]*\"?([^\"\n]+?)\"?[ \t]*$", re.MULTILINE)


# ---------------------------------------------------------------------------
# Reading the Sources notes
# ---------------------------------------------------------------------------


def load_sources(sources_dir: Path) -> dict[str, tuple[str, str]]:
    """Map lowercase note name -> (bibtex key, full bibtex entry)."""
    sources: dict[str, tuple[str, str]] = {}
    key_owner: dict[str, str] = {}

    for md in sorted(sources_dir.glob("*.md")):
        text = md.read_text(encoding="utf-8")
        block = BIB_BLOCK_RE.search(text)
        if not block:
            continue  # not a paper note (or it has no BibTeX)
        bibtex = block.group(1).strip()

        key_match = BIB_KEY_RE.search(bibtex)
        if key_match:
            key = key_match.group(1)
        else:
            fm = CITEKEY_FM_RE.search(text)
            if not fm:
                print(f"! {md.name}: BibTeX block has no key, skipping")
                continue
            key = fm.group(1)

        if key in key_owner:
            print(
                f"! duplicate citekey '{key}' in '{md.stem}' and "
                f"'{key_owner[key]}' -- edit one of them or pandoc will complain"
            )
        key_owner[key] = md.stem
        sources[md.stem.lower()] = (key, bibtex)

    return sources


# ---------------------------------------------------------------------------
# Converting the draft
# ---------------------------------------------------------------------------


def convert_run(run: str, sources, used: dict, unresolved: set) -> str:
    keys, leftovers = [], []
    for m in LINK_RE.finditer(run):
        name = m.group(1).strip().split("/")[-1]  # tolerate [[Sources/Note]]
        entry = sources.get(name.lower())
        if entry:
            key, bibtex = entry
            if key not in keys:
                keys.append(key)
            used[key] = bibtex
        else:
            unresolved.add(name)
            leftovers.append(m.group(0))

    if not keys:
        return run
    cite = "[" + "; ".join(f"@{k}" for k in keys) + "]"
    return cite + (" " + " ".join(leftovers) if leftovers else "")


def split_frontmatter(text: str) -> tuple[str, str]:
    """Return (frontmatter_including_fences, body). Frontmatter may be ''."""
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            end_line = text.find("\n", end + 1)
            end_line = len(text) if end_line == -1 else end_line + 1
            return text[:end_line], text[end_line:]
    return "", text


def convert_body(body: str, sources, used: dict, unresolved: set) -> str:
    out, in_fence = [], False
    for line in body.split("\n"):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            out.append(line)
        elif in_fence:
            out.append(line)
        else:
            out.append(
                RUN_RE.sub(
                    lambda m: convert_run(m.group(0), sources, used, unresolved), line
                )
            )
    return "\n".join(out)


def set_bibliography(frontmatter: str, bib_name: str) -> str:
    """Make sure the YAML header points at the .bib file."""
    line = f"bibliography: {bib_name}"
    if not frontmatter:
        return f"---\n{line}\n---\n\n"
    if re.search(r"^bibliography:", frontmatter, re.MULTILINE):
        return re.sub(
            r"^bibliography:.*$", line, frontmatter, count=1, flags=re.MULTILINE
        )
    # insert before the closing fence
    head, _, tail = frontmatter.rstrip("\n").rpartition("\n---")
    return f"{head}\n{line}\n---\n" + tail.lstrip("-")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="Convert Obsidian [[wikilink]] citations to pandoc citations"
    )
    parser.add_argument("draft", type=Path, help="The markdown draft to convert")
    parser.add_argument(
        "--sources",
        type=Path,
        default=None,
        help='Folder with your paper notes (default: "Sources" next to the draft)',
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Where to write the converted draft and references.bib (default: next to the draft)",
    )
    parser.add_argument(
        "--tex",
        action="store_true",
        help="Also run pandoc to produce <Draft>.tex next to references.bib (needs pandoc installed)",
    )
    parser.add_argument(
        "--body-only",
        action="store_true",
        help="With --tex: output only the document body (no preamble), for pasting "
        "into a journal template. Default is a complete, compilable .tex file.",
    )
    parser.add_argument(
        "--cite-engine",
        choices=["natbib", "biblatex"],
        default="natbib",
        help="With --tex: LaTeX citation package to target (default: natbib)",
    )
    args = parser.parse_args()

    if not args.draft.is_file():
        print(f"Error: {args.draft} is not a file", file=sys.stderr)
        sys.exit(1)
    sources_dir = args.sources or (args.draft.parent / "Sources")
    if not sources_dir.is_dir():
        print(
            f"Error: sources folder {sources_dir} not found (use --sources)",
            file=sys.stderr,
        )
        sys.exit(1)
    out_dir = args.out_dir or args.draft.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    sources = load_sources(sources_dir)
    if not sources:
        print(
            f"Error: no notes with BibTeX blocks found in {sources_dir}",
            file=sys.stderr,
        )
        sys.exit(1)

    text = args.draft.read_text(encoding="utf-8")
    frontmatter, body = split_frontmatter(text)

    used: dict[str, str] = {}
    unresolved: set[str] = set()
    new_body = convert_body(body, sources, used, unresolved)

    bib_name = "references.bib"
    new_text = set_bibliography(frontmatter, bib_name) + new_body

    out_md = out_dir / f"{args.draft.stem}.pandoc.md"
    out_md.write_text(new_text, encoding="utf-8")
    (out_dir / bib_name).write_text(
        "\n\n".join(used[k] for k in sorted(used)) + "\n", encoding="utf-8"
    )

    print(f"Converted {len(used)} cited paper(s):")
    for k in sorted(used):
        print(f"    @{k}")
    print(f"\nWrote {out_md}\nWrote {out_dir / bib_name}")
    if unresolved:
        print("\nLeft unchanged (no matching note in Sources):")
        for name in sorted(unresolved):
            print(f"    [[{name}]]")

    if args.tex:
        if not shutil.which("pandoc"):
            print(
                "\n! pandoc not found on PATH, so no .tex was written. Install it, then run:"
            )
            print(
                f'    pandoc "{out_md.name}" --{args.cite_engine} -s -o "{args.draft.stem}.tex"'
            )
            sys.exit(1)
        out_tex = out_dir / f"{args.draft.stem}.tex"
        cmd = ["pandoc", out_md.name, f"--{args.cite_engine}", "-o", out_tex.name]
        if not args.body_only:
            cmd.insert(2, "-s")
        result = subprocess.run(cmd, cwd=out_dir, capture_output=True, text=True)
        if result.returncode != 0:
            print(f"\n! pandoc failed:\n{result.stderr}", file=sys.stderr)
            sys.exit(1)
        if args.cite_engine == "natbib":
            # BibTeX appends .bib itself; pandoc leaves the extension on, which
            # not every LaTeX setup tolerates.
            tex = out_tex.read_text(encoding="utf-8")
            tex = tex.replace(
                f"\\bibliography{{{bib_name}}}",
                f"\\bibliography{{{Path(bib_name).stem}}}",
            )
            out_tex.write_text(tex, encoding="utf-8")
        print(f"Wrote {out_tex}")
        print(f"\nUpload {out_tex.name} + {bib_name} together (e.g. to Overleaf).")
    else:
        print(
            f'\nBuild with:  pandoc "{out_md.name}" --citeproc -o "{args.draft.stem}.docx"'
        )
        print(
            f'For LaTeX:   pandoc "{out_md.name}" --natbib -s -o "{args.draft.stem}.tex"  (or re-run with --tex)'
        )


if __name__ == "__main__":
    main()
