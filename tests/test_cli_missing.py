"""The ``scix-missing`` command: reading a manuscript's references, and asking a fake SciX for papers like them."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from scixplorer import config
from scixplorer.cli import missing
from scixplorer.cli.missing import Reference, main, progress, read, read_bibitems, read_bibtex
from scixplorer.cli.output import Style

from cli_fakes import FakeAPI, documents

BIBTEX = r"""
@string{apj = "ApJ"}
@comment{An old entry: @article{gone, doi = {10.1000/gone}} }
@ARTICLE{braces,
  author = {{Casey}, A. and {Ji}, A.},
  title = "{A title with = and, a {Brace}}",
  doi = {10.3847/1538-4357/0},
  year = 2019,
}
@article{quotes, doi = "https://doi.org/10.3847/1538-4357/1", journal = apj}
@article{escaped,
  doi = {10.1000/a\_b{\_}c.},
}
@misc{preprint, eprint = {1902.00003v2}, archivePrefix = {arXiv}}
@misc{old-preprint, eprint = {arXiv:astro-ph/0606698}}
@article{ads, adsurl = {https://ui.adsabs.harvard.edu/abs/2019A%26A...880.0005C}}
@article{2019ApJ...880.0006C, title = {Its key is a bibcode}}
@article(parenthesised, doi = {10.3847/1538-4357/7})
@book{nothing, title = {A book}, note = {No identifier at all}}
@online{link, url = {https://arxiv.org/abs/1902.00008}}
"""


def test_bibtex_entries_give_dois_arxiv_numbers_and_bibcodes() -> None:
    assert read_bibtex(BIBTEX) == [
        Reference("braces", ("10.3847/1538-4357/0",)),
        Reference("quotes", ("10.3847/1538-4357/1",)),
        Reference("escaped", ("10.1000/a_b_c",)),
        Reference("preprint", ("arXiv:1902.00003",)),
        Reference("old-preprint", ("arXiv:astro-ph/0606698",)),
        Reference("ads", ("2019A&A...880.0005C",)),
        Reference("2019ApJ...880.0006C", ("2019ApJ...880.0006C",)),
        Reference("parenthesised", ("10.3847/1538-4357/7",)),
        Reference("nothing", ()),
        Reference("link", ("arXiv:1902.00008",)),
    ]
    assert read_bibtex("") == [] and read_bibtex("@article{unfinished, doi = {10.1000/x") == [
        Reference("unfinished", ("10.1000/x",))
    ]


BIBITEMS = r"""
\begin{thebibliography}{99}
\bibitem[Casey et al.(2019)]{casey} Casey, A.~R., et al.\ 2019, \apj, 880, 100. doi:10.3847/1538-4357/0.
% \bibitem{commented} doi:10.1000/commented
\bibitem[{Ji {et~al.}(2019)}]{ji} Ji, A.\ 2019, \href{https://doi.org/10.3847/1538-4357/1}{ApJ, 880, 101}
\bibitem{hogg} Hogg, D.~W.\ 2019, \doi{10.1002/(SICI)1521-3994(199908)320:4}, also (see 10.1000/second).
\bibitem{preprint} Someone 2019, arXiv:1902.00003v1
\bibitem{2019ApJ...880.0004C} Its key is a bibcode
\bibitem{record} \url{https://scixplorer.org/abs/2019ApJ...880.0005C/abstract}
\bibitem{nothing} A book, 1999
\end{thebibliography}
Afterwards, doi:10.1000/not-a-reference
"""


def test_bibitems_give_what_their_text_says() -> None:
    assert read_bibitems(BIBITEMS) == [
        Reference("casey", ("10.3847/1538-4357/0",)),
        Reference("ji", ("10.3847/1538-4357/1",)),
        Reference("hogg", ("10.1002/(SICI)1521-3994(199908)320:4",)),
        Reference("preprint", ("arXiv:1902.00003",)),
        Reference("2019ApJ...880.0004C", ("2019ApJ...880.0004C",)),
        Reference("record", ("2019ApJ...880.0005C",)),
        Reference("nothing", ()),
    ]


# A manuscript on disk.


def bib(*keys: str) -> str:
    return "\n".join(f"@article{{{key}, doi = {{10.3847/1538-4357/{n}}}}}" for n, key in enumerate(keys))


def test_a_latex_file_gives_the_entries_of_its_bibtex_file_that_it_cites(tmp_path: Path) -> None:
    (tmp_path / "refs.bib").write_text(bib("one", "two", "three", "Four"))
    (tmp_path / "methods.tex").write_text(r"As in \citet[see][]{four}.")
    paper = tmp_path / "paper.tex"
    paper.write_text(
        r"""\documentclass{aastex631}  % \cite{three}
        \begin{document} Shown by \citep[e.g.,][]{one, ghost} at 5\% \cite{three} more.
        \input{methods} \includegraphics{figure} \bibliographystyle{aasjournal}
        \bibliography{refs} \end{document}"""
    )
    source = read(paper)
    assert [reference.key for reference in source.references] == ["one", "three", "Four"]
    assert source.where == "refs.bib (3 of its 4 entries are cited)"
    assert source.notes == ["Cited in paper.tex but not in refs.bib: ghost."]
    assert [reference.key for reference in read(paper, everything=True).references] == ["one", "two", "three", "Four"]


@pytest.mark.parametrize("text", [r"\nocite{*} \bibliography{refs}", r"Nothing cited. \addbibresource[label=a]{refs.bib}"])
def test_every_entry_is_used_when_the_text_cites_none_or_all(tmp_path: Path, text: str) -> None:
    (tmp_path / "refs.bib").write_text(bib("one", "two"))
    paper = tmp_path / "paper.tex"
    paper.write_text(text)
    source = read(paper)
    assert len(source.references) == 2 and source.where == "refs.bib" and source.notes == []


def test_a_bibliography_is_the_file_named_or_else_that_name_with_bib_after_it(tmp_path: Path) -> None:
    paper = tmp_path / "manuscript.tex"
    paper.write_text(r"\cite{one} \bibliography{biblio}{}")
    # LaTeX reads "biblio" as biblio.bib.
    (tmp_path / "biblio.bib").write_text(bib("one"))
    assert read(paper).where == "biblio.bib (1 of its 1 entries are cited)"
    # A file of exactly the name given comes first.
    (tmp_path / "biblio").write_text(bib("one", "two"))
    assert read(paper).where == "biblio (1 of its 2 entries are cited)"
    # With neither, that is the error, and it says where it looked.
    (tmp_path / "biblio").unlink()
    (tmp_path / "biblio.bib").unlink()
    status, out, err, api = run(str(paper))
    assert (status, out, api.requests) == (2, "", [])
    assert err == "scix-missing: manuscript.tex names the bibliography biblio, but neither biblio nor biblio.bib is in its folder.\n"
    paper.write_text(r"\cite{one} \addbibresource{biblio.bib}")
    _, _, err, _ = run(str(paper))
    assert err == "scix-missing: manuscript.tex names the bibliography biblio.bib, but biblio.bib is not in its folder.\n"


def test_without_a_bibtex_file_the_reference_list_is_read(tmp_path: Path) -> None:
    paper = tmp_path / "paper.tex"
    paper.write_text(r"\cite{casey} \bibliography{lost,}" + BIBITEMS)
    source = read(paper)
    assert len(source.references) == 7 and source.where == "the reference list of paper.tex"
    assert source.notes == ["paper.tex names the bibliography lost, but neither lost nor lost.bib is in its folder."]
    # The list BibTeX wrote, when the manuscript has neither.
    paper.write_text(r"\cite{casey} \input{paper} \input{absent}")
    (tmp_path / "paper.bbl").write_text(BIBITEMS)
    source = read(paper)
    assert len(source.references) == 7 and source.where == "paper.bbl"
    assert read(tmp_path / "paper.bbl").where == "paper.bbl"
    (tmp_path / "paper.bbl").unlink()
    assert read(paper).references == []


# The command, against a fake SciX.


class SciX(FakeAPI):
    """Answers ``identifier:(...)`` with the documents named, and ``similar(bibcode:(...))`` with the others."""

    def __init__(self, docs: list[dict[str, Any]] | None = None) -> None:
        super().__init__(docs if docs is not None else documents(12))
        #: The score ``similar()`` gives a document, from it and the bibcodes asked about (in lower case).
        self.score: Callable[[dict[str, Any], set[str]], float] = lambda doc, named: float(doc["citation_count"])

    def _search(self, request: httpx.Request, path: str) -> httpx.Response:
        params = request.url.params
        q = params["q"]
        named = {name.lower() for name in re.findall(r'"([^"]*)"', q)}
        if q.startswith("identifier:("):
            docs = [d for d in self.docs if named & {x.lower() for x in [d["bibcode"], *d["doi"], *d["identifier"]]}]
        else:
            assert q.startswith("similar(bibcode:(") and params["sort"].startswith("score desc"), q
            docs = [
                dict(d, score=self.score(d, named))
                for d in self.docs
                if d["bibcode"].lower() not in named
            ]
            docs.sort(key=lambda d: -d["score"])
        start, rows = int(params["start"]), int(params["rows"])
        fields = params["fl"].split(",")
        page = [{k: v for k, v in d.items() if k in fields} for d in docs[start : start + rows]]
        return httpx.Response(200, json={"response": {"numFound": len(docs), "start": start, "docs": page}})


def run(*argv: str, api: SciX | None = None) -> tuple[int, str, str, SciX]:
    api = api or SciX()
    out, err = io.StringIO(), io.StringIO()
    status = main(list(argv), client=api.client(), stdout=out, stderr=err)
    return status, out.getvalue(), err.getvalue(), api


def code(n: int) -> str:
    return f"2019ApJ...880.{n:04d}C"


@pytest.fixture
def paper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A manuscript citing documents 0 to 3 of the fake SciX, a paper SciX lacks, and a book."""
    monkeypatch.setenv("COLUMNS", "80")
    (tmp_path / "refs.bib").write_text(
        r"""@article{a, doi = {10.3847/1538-4357/0}}
        @article{b, doi = {10.3847/1538-4357/1}}  @misc{c, eprint = {1902.00002}}
        @article{2019ApJ...880.0003C, title = {By bibcode}}
        @article{elsewhere, doi = {10.1000/not-on-scix}}  @book{book, title = {A book}}
        @article{uncited, doi = {10.3847/1538-4357/9}}"""
    )
    path = tmp_path / "paper.tex"
    path.write_text(r"\cite{a,b,c} \citep{2019ApJ...880.0003C,elsewhere,book} \bibliography{refs}")
    return path


def test_the_papers_like_the_references_are_listed_without_them(paper: Path) -> None:
    status, out, err, api = run(str(paper), "-n", "3")
    assert status == 0
    assert err.splitlines() == ["Looking up 5 references on SciX …", "Finding papers like those 4 …"]
    lines = out.splitlines()
    assert lines[:5] == [
        "paper.tex: 6 references in refs.bib (6 of its 7 entries are cited)",
        "1 with no DOI, arXiv number or bibcode: book",
        "1 not on SciX: elsewhere",
        "3 papers most like the 4 on SciX, and not among them",
        "",
    ]
    assert lines[5].startswith("1  Paper 4 about") and lines[7] == f"   {code(4)}"
    assert [line.strip() for line in lines if line.startswith("   2019ApJ")] == [code(4), code(5), code(6)]
    looked_up, alike = api.queries
    assert looked_up == (
        'identifier:("10.1000/not-on-scix" OR "10.3847/1538-4357/0" OR "10.3847/1538-4357/1" '
        f'OR "{code(3)}" OR "arXiv:1902.00002")'
    )
    assert alike == f'similar(bibcode:("{code(0)}" OR "{code(1)}" OR "{code(2)}" OR "{code(3)}")) -doctype:erratum'
    assert api.params()["rows"] == "3"


def test_other_formats_keep_standard_output_for_the_data(paper: Path) -> None:
    status, out, err, api = run(str(paper), "-n", "2", "--bibcodes")
    assert status == 0 and out.splitlines() == [code(4), code(5)]
    assert "paper.tex: 6 references" in err and "2 papers most like" in err
    _, out, _, api = run(str(paper), "-n", "2", "--bibtex")
    assert out.startswith(f"@ARTICLE{{{code(4)},") and api.exported == [[code(4), code(5)]]
    _, out, _, _ = run(str(paper), "-n", "1", "--json")
    [row] = json.loads(out)
    assert row["bibcode"] == code(4) and row["score"] == 96.0


def test_twenty_five_papers_are_listed_unless_another_number_is_asked_for(paper: Path) -> None:
    _, out, _, api = run(str(paper), "--bibcodes", api=SciX(documents(40)))
    assert len(out.split()) == 25 and api.params()["rows"] == "25"


def test_every_entry_of_a_bibtex_file_is_used(paper: Path) -> None:
    _, out, _, _ = run(str(paper.with_name("refs.bib")), "-n", "all")
    assert out.splitlines()[0] == "refs.bib: 7 references in refs.bib"
    assert [line.strip() for line in out.splitlines() if line.startswith("   2019ApJ")] == [
        code(n) for n in (4, 5, 6, 7, 8, 10, 11)
    ]
    _, out, _, _ = run(str(paper), "--all", "--bibcodes", "-n", "20")
    assert code(9) not in out.split()


def test_many_references_are_asked_about_in_batches_and_the_scores_added(
    paper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(missing, "BATCH", 2)
    monkeypatch.setattr(missing, "MAX_QUERY", 30)
    api = SciX()
    # Document 11 is like both halves of the references; document 4 is more like one of them, and unlike the other.
    marks = {code(11): (60.0, 60.0), code(4): (100.0, 1.0)}
    api.score = lambda doc, named: marks.get(doc["bibcode"], (10.0, 10.0))[code(0).lower() not in named]
    status, out, _, _ = run(str(paper), "-n", "2", "--bibcodes", api=api)
    assert status == 0 and out.split() == [code(11), code(4)]
    looked_up = [q for q in api.queries if q.startswith("identifier:")]
    alike = sorted(q for q in api.queries if q.startswith("similar("))
    assert len(looked_up) == 5 and all(q.count('"') == 2 for q in looked_up)
    assert alike == [
        f'similar(bibcode:("{code(0)}" OR "{code(2)}")) -doctype:erratum',
        f'similar(bibcode:("{code(1)}" OR "{code(3)}")) -doctype:erratum',
    ]
    # Each batch may answer with the documents of the other, so more is asked for than is shown.
    assert {request.url.params["rows"] for request in api.searches if "similar" in request.url.params["q"]} == {"8"}


def test_what_cannot_be_searched_is_said(tmp_path: Path, paper: Path) -> None:
    empty = tmp_path / "empty.tex"
    empty.write_text("No references here.")
    status, out, err, api = run(str(empty))
    assert (status, out, api.requests) == (2, "", []) and err == "scix-missing: empty.tex has no references.\n"
    book = tmp_path / "book.bib"
    book.write_text("@book{book, title = {A book}}")
    status, _, err, _ = run(str(book))
    assert status == 2 and err == "scix-missing: book.bib has no reference with a DOI, an arXiv number or a bibcode.\n"
    status, _, err, _ = run(str(paper), api=SciX([]))
    assert status == 2 and err.endswith("scix-missing: SciX has none of the references of refs.bib (6 of its 7 entries are cited).\n")
    status, out, _, _ = run(str(paper), api=SciX(documents(4)))
    assert status == 1 and out.splitlines()[-1] == "No documents."
    status, _, err, _ = run(str(tmp_path / "absent.tex"))
    assert status == 2 and err.startswith("scix-missing: ") and "absent.tex" in err


def test_an_error_from_scix_is_reported_and_the_configuration_put_back(paper: Path) -> None:
    api = SciX()
    api.reply = lambda request: httpx.Response(500, json={"error": "boom"})
    before = (config.timeout, config.page_size)
    status, _, err, _ = run(str(paper), api=api)
    assert status == 2 and "500" in err.splitlines()[-1]
    assert (config.timeout, config.page_size) == before


# Waiting.


def test_progress_reaches_nine_tenths_when_the_answer_is_due_and_never_one() -> None:
    assert progress(0) == 0 and progress(-1) == 0
    assert progress(7.5) == pytest.approx(0.45) and progress(15) == pytest.approx(0.9)
    late = [progress(seconds) for seconds in (15, 16, 30, 60, 600)]
    assert late == sorted(late) and late[1] > late[0] and late[-1] < 1
    assert progress(1, expected=2) == pytest.approx(0.45)


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_a_bar_fills_on_a_terminal_and_is_wiped_when_the_answer_comes() -> None:
    waiting = missing._Waiting(io.StringIO(), "Finding", Style(False))
    assert waiting.line(0) == "Finding " + "░" * 24 + "  0%"
    assert waiting.line(7.5) == "Finding " + "█" * 10 + "░" * 14 + " 45%"
    assert waiting.line(1e6) == "Finding " + "█" * 23 + "░" + " 99%"
    terminal = Terminal()
    with missing._Waiting(terminal, "Finding", Style(False), expected=0.2) as shown:
        shown._done.wait(0.35)
    written = terminal.getvalue()
    assert written.startswith("\rFinding ") and written.endswith("\r\x1b[K") and written.count("\r") >= 3
    elsewhere = io.StringIO()
    with missing._Waiting(elsewhere, "Finding", Style(False)):
        pass
    assert elsewhere.getvalue() == "Finding …\n"
