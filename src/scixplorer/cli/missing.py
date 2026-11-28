"""The ``scix-missing`` command: papers like the ones a manuscript cites, that it does not cite.

::

    scix-missing paper.tex                 # the papers paper.tex cites, from its .bib file
    scix-missing references.bib            # every entry of a BibTeX file
    scix-missing paper.tex --bibtex >> references.bib

Given a LaTeX file, the references are the entries of its BibTeX files
(``\\bibliography{...}`` or ``\\addbibresource{...}``) that the text cites.
Without a BibTeX file they are the ``\\bibitem`` entries of the file itself, or
of the ``.bbl`` file beside it. A reference is identified by its DOI, its arXiv
number or its bibcode.

SciX is asked twice. Once for the references, by ``identifier:``, which reads
all three kinds; then for the documents whose title and abstract are worded
like theirs, with the ``similar()`` operator. That operator reads at most 200
documents, leaves them out of its answer, and takes about fifteen seconds
however many it is given, so the references go to it a hundred at a time (what
one request can hold), the requests run together, and a document's scores are
added up.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote_plus, unquote

from .. import __version__
from .._config import config
from ..client import get_default_client
from ..exceptions import SciXError
from ..models.document import Document
from ..query import Sender
from ..utils import parse_bibcode
from .output import FIELDS, Style, listing

__all__ = ["Reference", "Source", "main", "read", "read_bibitems", "read_bibtex"]

#: The references one ``similar()`` request is given: what fits in the address of a request.
BATCH = 100

#: The longest query sent, in bytes once encoded; SciX refuses a request line of more than 4094.
MAX_QUERY = 3000

#: About how long ``similar()`` takes, in seconds: what the progress bar is paced by.
EXPECTED = 15.0

#: How long to wait for an answer, in seconds, when the configuration allows less.
TIMEOUT = 90.0

_DOI = re.compile(r"""10\.\d{4,9}/[^\s{}"<>\\]+""")
_ARXIV = re.compile(r"(\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?")
_ARXIV_MENTION = re.compile(r"arxiv(?::\s*|\.org/(?:abs|pdf)/)" + _ARXIV.pattern, re.IGNORECASE)
_RECORD = re.compile(r"(?:adsabs\.harvard\.edu|scixplorer\.org)/abs/([^/\s{}?#]+)")
_UNESCAPE = re.compile(r"\{?\\([_&%#$])\}?")
_COMMENT = re.compile(r"(?<!\\)%.*")
_INCLUDED = re.compile(r"\\(?:input|include|subfile)\s*\{([^}]+)\}")
_BIBLIOGRAPHY = re.compile(r"\\(?:bibliography|addbibresource|addglobalbib|addsectionbib)\s*(?:\[[^\]]*\])?\s*\{([^}]+)\}")
_CITE = re.compile(r"\\[A-Za-z]*cite[A-Za-z]*\*?\s*(?:\[[^\]]*\]\s*)*\{([^}]*)\}")
_BIBITEM = re.compile(r"\\bibitem\s*(?:\[(?:[^\[\]]|\[[^\]]*\])*\])?\s*\{([^}]*)\}")
_ENTRY = re.compile(r"@\s*([A-Za-z]+)\s*([{(])")
_KEY = re.compile(r"\s*([^,\s{}()]+)\s*,")
_FIELD = re.compile(r"([A-Za-z][\w-]*)\s*=\s*")


@dataclass(frozen=True)
class Reference:
    """One reference of a manuscript: its citation key, and the identifiers found for it."""

    key: str
    identifiers: tuple[str, ...] = ()


@dataclass
class Source:
    """The references read from a file, where they were found, and what could not be read."""

    references: list[Reference]
    where: str
    notes: list[str] = field(default_factory=list)


# Identifiers.


def _plain(text: str) -> str:
    """``text`` without the escapes LaTeX needs: ``\\_`` and ``{\\_}`` are ``_``."""
    return _UNESCAPE.sub(r"\1", text)


def _bibcode(text: str) -> str | None:
    text = unquote(text.strip())
    try:
        parse_bibcode(text)
    except ValueError:
        return None
    return text


def _doi(text: str) -> str | None:
    match = _DOI.search(unquote(_plain(text)))
    if match is None:
        return None
    doi = match[0].rstrip(".,;:")
    while doi.endswith((")", "]")) and doi.count("(") + doi.count("[") < doi.count(")") + doi.count("]"):
        doi = doi[:-1].rstrip(".,;:")
    return doi


def _identifiers(key: str, *, doi: str = "", eprint: str = "", text: str = "") -> tuple[str, ...]:
    """The bibcode, DOI and arXiv number of a reference, from its key, those fields and anything else said of it."""
    found: list[str] = []
    record = _RECORD.search(text)
    for bibcode in (_bibcode(key), _bibcode(record[1]) if record else None):
        if bibcode is not None and bibcode not in found:
            found.append(bibcode)
    identifier = _doi(doi) or _doi(text)
    if identifier is not None:
        found.append(identifier)
    number = _ARXIV.fullmatch(re.sub(r"^arxiv:\s*", "", _plain(eprint).strip(), flags=re.IGNORECASE))
    number = number or _ARXIV_MENTION.search(_plain(text))
    if number is not None:
        found.append(f"arXiv:{number[1]}")
    return tuple(found)


# BibTeX.


def _closing(text: str, start: int, opener: str = "{") -> int:
    """The position after the brace (or parenthesis) that closes the ``opener`` before ``start``.

    If nothing closes it, one more than the length of ``text``: as if it were closed just after the end.
    """
    depth, position = (1 if opener == "{" else 0), start
    while position < len(text):
        character = text[position]
        if character == "\\":
            position += 1
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0 and opener == "{":
                return position + 1
        elif character == ")" and depth == 0 and opener == "(":
            return position + 1
        position += 1
    return len(text) + 1


def _fields(body: str) -> dict[str, str]:
    """The fields of one BibTeX entry: ``name = {value}``, ``name = "value"`` or ``name = value``."""
    fields: dict[str, str] = {}
    position = 0
    while True:
        match = _FIELD.search(body, position)
        if match is None:
            return fields
        start = match.end()
        if body[start : start + 1] == "{":
            end = _closing(body, start + 1)
            value = body[start + 1 : end - 1]
        elif body[start : start + 1] == '"':
            end = start + 1
            depth = 0
            while end < len(body) and (body[end] != '"' or depth):
                depth += {"{": 1, "}": -1}.get(body[end], 0)
                end += 1
            value, end = body[start + 1 : end], end + 1
        else:
            end = body.find(",", start)
            end = len(body) if end < 0 else end
            value = body[start:end]
        fields.setdefault(match[1].lower(), " ".join(value.split()))
        position = end


def read_bibtex(text: str) -> list[Reference]:
    """The entries of a BibTeX file, each with the identifiers its fields give."""
    references: list[Reference] = []
    position = 0
    while True:
        match = _ENTRY.search(text, position)
        if match is None:
            return references
        position = end = _closing(text, match.end(), match[2])
        named = _KEY.match(text, match.end())
        if match[1].lower() in ("comment", "string", "preamble") or named is None:
            continue
        key = named[1]
        fields = _fields(text[named.end() : end - 1])
        said = " ".join(fields.get(name, "") for name in ("adsurl", "url", "note", "howpublished"))
        identifiers = _identifiers(key, doi=fields.get("doi", ""), eprint=fields.get("eprint", ""), text=said)
        references.append(Reference(key, identifiers))


# LaTeX.


def read_bibitems(text: str) -> list[Reference]:
    """The ``\\bibitem`` entries of a LaTeX or ``.bbl`` file, each with the identifiers its text gives."""
    text = _COMMENT.sub("", text)
    items = list(_BIBITEM.finditer(text))
    references: list[Reference] = []
    for item, following in zip(items, [*items[1:], None]):
        end = following.start() if following is not None else len(text)
        said = text[item.end() : end].split("\\end{thebibliography}")[0]
        references.append(Reference(item[1].strip(), _identifiers(item[1].strip(), text=said)))
    return references


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _with_inputs(path: Path, seen: set[Path]) -> Iterator[str]:
    """The text of a LaTeX file without its comments, then that of the files it inputs."""
    if path.resolve() in seen or len(seen) > 200:
        return
    seen.add(path.resolve())
    text = _COMMENT.sub("", _text(path))
    yield text
    for name in _INCLUDED.findall(text):
        for candidate in (path.parent / name.strip(), path.parent / (name.strip() + ".tex")):
            if candidate.is_file():
                yield from _with_inputs(candidate, seen)
                break


def _read_latex(path: Path, everything: bool) -> Source:
    text = "\n".join(_with_inputs(path, set()))
    notes: list[str] = []
    files: list[Path] = []
    for name in (name.strip() for names in _BIBLIOGRAPHY.findall(text) for name in names.split(",")):
        if not name:
            continue
        # The name as it is written, and then as LaTeX reads it: "biblio" is biblio.bib.
        found = next((c for c in (path.parent / name, path.parent / (name + ".bib")) if c.is_file()), None)
        if found is None:
            tried = f"{name} is not" if name.lower().endswith(".bib") else f"neither {name} nor {name}.bib is"
            notes.append(f"{path.name} names the bibliography {name}, but {tried} in its folder.")
        elif found not in files:
            files.append(found)
    if files:
        entries = [reference for file in files for reference in read_bibtex(_text(file))]
        cited = {key.strip().lower() for keys in _CITE.findall(text) for key in keys.split(",")} - {""}
        where = ", ".join(file.name for file in files)
        if everything or "*" in cited or not cited:
            return Source(entries, where, notes)
        used = [entry for entry in entries if entry.key.lower() in cited]
        absent = sorted(cited - {entry.key.lower() for entry in entries})
        if absent:
            notes.append(f"Cited in {path.name} but not in {where}: {_some(absent)}.")
        return Source(used, f"{where} ({len(used)} of its {len(entries)} entries are cited)", notes)
    items = read_bibitems(text)
    if items:
        return Source(items, f"the reference list of {path.name}", notes)
    compiled = path.with_suffix(".bbl")
    if compiled.is_file():
        return Source(read_bibitems(_text(compiled)), compiled.name, notes)
    return Source([], path.name, notes)


def read(path: Path, *, everything: bool = False) -> Source:
    """The references of a BibTeX file (``.bib``), or of a LaTeX file and the bibliography it names.

    :param everything: use every entry of a LaTeX file's BibTeX files, not only those the text cites.
    """
    if path.suffix.lower() == ".bib":
        return Source(read_bibtex(_text(path)), path.name)
    if path.suffix.lower() == ".bbl":
        return Source(read_bibitems(_text(path)), path.name)
    return _read_latex(path, everything)


def _some(names: Sequence[str], most: int = 6) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


# Asking SciX.


def _quoted(values: Sequence[str]) -> str:
    return " OR ".join('"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"' for value in values)


def _batches(identifiers: Sequence[str]) -> Iterator[list[str]]:
    """``identifiers`` in runs short enough to send in one query."""
    batch: list[str] = []
    for identifier in identifiers:
        if batch and len(quote_plus(_quoted([*batch, identifier]))) > MAX_QUERY:
            yield batch
            batch = []
        batch.append(identifier)
    if batch:
        yield batch


def resolve(references: Sequence[Reference], sender: Sender) -> dict[str, str]:
    """The bibcode of each reference SciX holds, by citation key."""
    wanted: dict[str, list[str]] = {}  # an identifier in lower case, and the keys of the references it is of
    for reference in references:
        for identifier in reference.identifiers:
            wanted.setdefault(identifier.lower(), []).append(reference.key)
    bibcodes: dict[str, str] = {}
    for batch in _batches(sorted({identifier for r in references for identifier in r.identifiers})):
        query = Document.select("bibcode", "identifier", "doi").where(Document.raw(f"identifier:({_quoted(batch)})"))
        for document in query.limit(2000).using(sender).all():
            data = document._data
            known = [data.get("bibcode"), *(data.get("identifier") or ()), *(data.get("doi") or ())]
            for identifier in known:
                for key in wanted.get(str(identifier).lower(), ()):
                    bibcodes.setdefault(key, data["bibcode"])
    return bibcodes


def similar(bibcodes: Sequence[str], sender: Sender, *, limit: int) -> list[Document]:
    """The ``limit`` documents worded most like those of ``bibcodes``, which are none of them."""
    known = set(bibcodes)
    count = max(1, math.ceil(len(bibcodes) / BATCH))
    batches = [list(bibcodes[index::count]) for index in range(count)]
    # A batch's answer leaves out its own documents, but not those of the other batches.
    extra = limit if count == 1 else 3 * limit

    def ask(batch: list[str]) -> list[Document]:
        # An erratum is worded just like its paper, and is never the citation that is missing.
        asked = f"similar(bibcode:({_quoted(batch)})) -doctype:erratum"
        query = Document.select(*FIELDS, "score").where(Document.raw(asked))
        rows = min(2000, extra + len(known) - len(batch))
        return query.order_by(Document.score.desc()).limit(rows).using(sender).all()

    with ThreadPoolExecutor(max_workers=min(count, 4)) as pool:
        answers = list(pool.map(ask, batches))
    scores: dict[str, float] = {}
    documents: dict[str, Document] = {}
    for answer in answers:
        for position, document in enumerate(answer):
            bibcode = document._data.get("bibcode")
            if not bibcode or bibcode in known:
                continue
            documents.setdefault(bibcode, document)
            # Without a score, the order of the answer is all there is to go by.
            scores[bibcode] = scores.get(bibcode, 0.0) + float(document._data.get("score") or 1.0 / (1 + position))
    ranked = sorted(documents, key=lambda bibcode: -scores[bibcode])
    return [documents[bibcode] for bibcode in ranked[:limit]]


# Waiting.


def progress(elapsed: float, expected: float = EXPECTED) -> float:
    """How far along a search is that usually takes ``expected`` seconds: from 0 to 0.99.

    It rises steadily to nine tenths at the expected time, and ever more
    slowly after it, so that a slow answer still shows the bar moving. It is
    never 1: only the answer says that the search is done.
    """
    if elapsed <= expected:
        return 0.9 * max(elapsed, 0.0) / expected
    return min(0.99, 1.0 - 0.1 * math.exp(-(elapsed - expected) / expected))


class _Waiting:
    """Says that a search is under way: on a terminal, with a bar that fills while it runs."""

    def __init__(self, stream: TextIO, message: str, style: Style, *, expected: float = EXPECTED) -> None:
        self.stream, self.message, self.style, self.expected = stream, message, style, expected
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    def line(self, elapsed: float, width: int = 24) -> str:
        done = progress(elapsed, self.expected)
        filled = int(done * width)
        bar = "█" * filled + self.style.dim("░" * (width - filled))
        return f"{self.message} {bar} {int(done * 100):2d}%"

    def _draw(self) -> None:
        started = time.monotonic()
        while not self._done.wait(0.1):
            self.stream.write("\r" + self.line(time.monotonic() - started))
            self.stream.flush()

    def __enter__(self) -> _Waiting:
        try:
            terminal = self.stream.isatty()
        except (AttributeError, ValueError):
            terminal = False
        if terminal:
            self._thread = threading.Thread(target=self._draw, daemon=True)
            self._thread.start()
        else:
            print(f"{self.message} …", file=self.stream, flush=True)
        return self

    def __exit__(self, *error: object) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join()
            self.stream.write("\r\x1b[K")
            self.stream.flush()


# The command.


def _parser() -> argparse.ArgumentParser:
    from . import FORMATS, _limit

    parser = argparse.ArgumentParser(
        prog="scix-missing",
        description="Find papers like the ones a manuscript cites, that it does not cite.",
        epilog=(
            "FILE is a LaTeX file (its BibTeX files are read, or else its \\bibitem entries) or a BibTeX file.\n"
            "References are identified by DOI, arXiv number or bibcode."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("file", type=Path, metavar="FILE", help="a .tex or .bib file")
    parser.add_argument("-n", "--limit", type=_limit, default=25, metavar="N", help="print N documents, or 'all' (default: 25)")
    parser.add_argument("-a", "--all", action="store_true", help="use every entry of the BibTeX files, not only those the LaTeX file cites")
    parser.add_argument("-f", "--format", choices=FORMATS, default=None, metavar="FORMAT", help="print the results as: " + ", ".join(FORMATS))
    parser.add_argument("--bibtex", dest="format", action="store_const", const="bibtex", help="the same as --format bibtex")
    parser.add_argument("--json", dest="format", action="store_const", const="json", help="the same as --format json")
    parser.add_argument("--bibcodes", dest="format", action="store_const", const="bibcodes", help="the same as --format bibcodes")
    parser.add_argument("--version", action="version", version=f"scix-missing {__version__}")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    client: Sender | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the ``scix-missing`` command and return its exit status.

    0 means documents were found, 1 that none were, and 2 that the file gave
    no reference to search with or the search could not be run.

    :param argv: the arguments (default: those of the process).
    :param client: the client to search with (default: the default client).
    """
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    args = _parser().parse_args(argv)
    allowed, page = config.timeout, config.page_size
    config.timeout = max(allowed, TIMEOUT)  # similar() alone takes a quarter of a minute,
    config.page_size = 2000  # so its answer is fetched in one request, not page by page
    try:
        return _run(args, client, stdout, stderr)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except (SciXError, OSError) as error:
        print(f"scix-missing: {error}", file=stderr)
        return 2
    finally:
        config.timeout, config.page_size = allowed, page


def _run(args: argparse.Namespace, client: Sender | None, stdout: TextIO, stderr: TextIO) -> int:
    from . import _style

    output = args.format or "list"
    # The list carries its own heading; any other format keeps standard output for the data alone.
    heading = stdout if output == "list" else stderr
    style = _style(heading)
    path: Path = args.file
    source = read(path, everything=args.all)
    references = source.references
    identified = [reference for reference in references if reference.identifiers]
    # With no reference at all, what could not be read is why: the error, not a remark before it.
    unread = not references and bool(source.notes)
    for note in source.notes:
        print(f"scix-missing: {note}" if unread else style.warn(note), file=stderr)
    if not identified:
        if not unread:
            what = "has no references" if not references else "has no reference with a DOI, an arXiv number or a bibcode"
            print(f"scix-missing: {source.where} {what}.", file=stderr)
        return 2
    noun = "reference" if len(references) == 1 else "references"
    print(style.accent(f"{path.name}: {len(references)} {noun} in {source.where}"), file=heading, flush=True)
    if len(identified) < len(references):
        unknown = [reference.key for reference in references if not reference.identifiers]
        print(style.dim(f"{len(unknown)} with no DOI, arXiv number or bibcode: {_some(unknown)}"), file=heading)

    sender = client if client is not None else get_default_client()
    with _Waiting(stderr, f"Looking up {len(identified)} references on SciX", _style(stderr), expected=2.0):
        bibcodes = resolve(identified, sender)
    absent = [reference.key for reference in identified if reference.key not in bibcodes]
    if absent:
        print(style.dim(f"{len(absent)} not on SciX: {_some(absent)}"), file=heading)
    known = sorted(set(bibcodes.values()))
    if not known:
        print(f"scix-missing: SciX has none of the references of {source.where}.", file=stderr)
        return 2
    limit = args.limit if args.limit is not None else 2000
    with _Waiting(stderr, f"Finding papers like those {len(known)}", _style(stderr)):
        documents = similar(known, sender, limit=limit)
    if not documents:
        print("No documents.", file=heading)
        return 1
    noun = "paper" if len(documents) == 1 else "papers"
    print(style.dim(f"{len(documents)} {noun} most like the {len(known)} on SciX, and not among them"), file=heading)
    if output == "list":
        width = min(shutil.get_terminal_size((88, 24)).columns, 100)
        print("\n" + "\n".join(listing(documents, width=width, style=_style(stdout))), file=stdout)
    elif output == "bibcodes":
        print("\n".join(document.bibcode for document in documents if document.bibcode), file=stdout)
    elif output == "json":
        rows: list[dict[str, Any]] = [document.to_dict() for document in documents]
        print(json.dumps(rows, indent=2, ensure_ascii=False), file=stdout)
    else:
        from ..services import export

        text: str = getattr(export, output)(documents, client=sender)
        print(text.rstrip("\n"), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
