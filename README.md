# Paper tools

Small scripts for managing academic papers in an [Obsidian](https://obsidian.md) vault and turning drafts into LaTeX/Word with proper citations.

The three scripts form a pipeline:

```
paper.pdf ──► rename_papers.py ──► make_paper_notes.py ──► md_to_pandoc.py ──► pandoc
              (clean filename)     (Sources/ note + BibTeX)  (wikilinks → @cites)   (.tex / .docx / .pdf)
```

| Script | What it does |
| --- | --- |
| [`rename_papers.py`](rename_papers.py) | Renames PDFs in a folder to `LastName_Year_Title.pdf` using arXiv / Crossref metadata |
| [`make_paper_notes.py`](make_paper_notes.py) | Creates an Obsidian note (frontmatter, abstract, BibTeX, optional LLM digest) for one PDF |
| [`md_to_pandoc.py`](md_to_pandoc.py) | Converts `[[Sand et al. 2023]]` wikilink citations in a draft into pandoc citations and builds `references.bib` |

## Installation

Requires Python 3.10+.

```bash
pip install requests pypdf
```

Optional:

- [pandoc](https://pandoc.org/installing.html), for building the final document (and for `md_to_pandoc.py --tex`)
- [Ollama](https://ollama.com), for `make_paper_notes.py --digest`

## 1. `rename_papers.py`

Renames every PDF in a folder to `LastName_Year_Title.pdf`.

```bash
python rename_papers.py /path/to/Papers --dry-run          # preview
python rename_papers.py /path/to/Papers                    # rename
python rename_papers.py /path/to/Papers --email you@x.com  # Crossref polite pool
```

**How it identifies a paper**, in order:

1. arXiv ID in the filename, then in the first page of the PDF
2. DOI in the filename, then in the first two pages of the PDF

Metadata comes from the arXiv API (preprints) or Crossref (DOIs). Files with no ID are left alone.

Every rename is appended to `rename_log.csv` in the folder (`old_name`, `new_name`, `id_type`, `identifier`), so renames can be undone by hand. Files whose name already appears in the log's `new_name` column are skipped on later runs, with no parsing or API calls.

## 2. `make_paper_notes.py`

Creates one note per PDF in a `Sources` folder, named `First author et al. year.md` (or `First author year.md` for single-author papers).

```bash
python make_paper_notes.py paper.pdf
python make_paper_notes.py paper.pdf --dry-run
python make_paper_notes.py paper.pdf --fast                  # DataCite first, skip slow arXiv API
python make_paper_notes.py paper.pdf --out /path/to/vault/Sources
python make_paper_notes.py paper.pdf --email you@x.com
python make_paper_notes.py paper.pdf --digest --model gemma3:12b
```

| Option | Meaning |
| --- | --- |
| `--out DIR` | Output folder (default: `./Sources` relative to the current directory) |
| `--dry-run` | Show what would be written |
| `--email` | Contact address for Crossref's polite pool |
| `--fast` | For arXiv papers, try DataCite first and fall back to the arXiv API |
| `--digest` | Generate an A&A-style summary with a local Ollama model |
| `--model` | Ollama model for the digest (default: `llama3:8b`) |

**What goes in the note**

- Frontmatter: `title`, `authors`, `year`, `journal`, `doi`, `arxiv`, `url`, `citekey`, `tags`, `pdf` link, `status: unread`. `summary` is left blank for you.
- Body: LLM digest (if requested), abstract, a notes section, a `bibtex` block, and an annotations section.
- Citekeys look like `sand2023chime` (surname + year + first non-stopword of the title).
- BibTeX comes from doi.org when a DOI exists, otherwise it is generated locally.

If a note with the same DOI or arXiv ID already exists in the output folder, nothing is written, so your edits are never overwritten.

The `--digest` option expects Ollama to be running at `http://localhost:11434`.

> Tip: run `rename_papers.py` first so the `[[wikilink]]` to the PDF uses the final filename.

You can change the note layout by editing `NOTE_TEMPLATE` near the top of the script.

## 3. `md_to_pandoc.py`

Turns an Obsidian draft that cites papers with wikilinks:

```markdown
Bursts repeat [[Sand et al. 2023]], [[Amiri et al. 2018]].
```

into pandoc citations:

```markdown
Bursts repeat [@sand2023chime; @amiri2018first].
```

and writes a `references.bib` containing only the papers you actually cite (taken from the BibTeX blocks in your `Sources` notes).

```bash
python md_to_pandoc.py Draft.md
python md_to_pandoc.py Draft.md --sources /path/to/vault/Sources
python md_to_pandoc.py Draft.md --out-dir build/
python md_to_pandoc.py Draft.md --tex                          # also produce Draft.tex via pandoc
python md_to_pandoc.py Draft.md --tex --body-only              # no preamble, for journal templates
python md_to_pandoc.py Draft.md --tex --cite-engine biblatex   # default is natbib
```

**Output** (in `--out-dir`, default next to the draft):

- `<Draft>.pandoc.md`: converted draft with `bibliography:` set in the YAML header
- `references.bib`: BibTeX for every cited paper
- `<Draft>.tex`: only with `--tex`

**Building the final document**

```bash
pandoc Draft.pandoc.md --citeproc -o Draft.docx
pandoc Draft.pandoc.md --citeproc -o Draft.pdf        # needs LaTeX
pandoc Draft.pandoc.md --natbib -s -o Draft.tex       # keep \cite{} for LaTeX
```

For Overleaf, upload the generated `.tex` and `references.bib` together.

**Details**

- Adjacent links (`[[A]], [[B]]` or `[[A]] [[B]]`) are merged into one bracket.
- Aliases and heading links (`[[Note|text]]`, `[[Note#Heading]]`) still count as citations of `Note`.
- Embeds (`![[...]]`), code blocks, and the draft's YAML header are left untouched.
- Wikilinks with no matching note in `Sources` are left as they are and listed at the end, since they are probably ordinary internal links.
- Duplicate citekeys across notes are reported, because pandoc will complain about them.

## Suggested vault layout

```
vault/
├── Papers/            # PDFs (renamed by rename_papers.py)
├── Sources/           # notes created by make_paper_notes.py
└── Draft.md           # cites papers as [[Sand et al. 2023]]
```

## Notes

- The arXiv API asks for a delay between requests, so `rename_papers.py` sleeps 3 s after each arXiv lookup and 1 s after each Crossref lookup.
- Scanned PDFs with no text layer can't be searched for IDs; put the arXiv ID or DOI in the filename in that case.
