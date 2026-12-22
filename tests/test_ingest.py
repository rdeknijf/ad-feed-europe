import sqlite3
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from easa_ad_api import ingest, parsers, store
from easa_ad_api.config import USER_AGENT

ToolFetcher = Callable[..., ingest.Fetcher]

FIXTURES = Path(__file__).parent / "fixtures"


def make_fetcher(handler: Callable[[httpx.Request], httpx.Response], sleeps: list[float]) -> ingest.Fetcher:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return ingest.Fetcher(client=client, delay=2.5, sleep=sleeps.append)


def test_fetcher_sends_user_agent_and_spaces_requests() -> None:
    seen: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, text="ok")

    fetcher = make_fetcher(handler, sleeps)
    fetcher.get("https://www.easa.europa.eu/a")
    fetcher.get("https://www.easa.europa.eu/b")
    assert seen == [USER_AGENT, USER_AGENT]
    assert "@" not in USER_AGENT
    assert USER_AGENT == "ADFeedEurope/1.0 (+https://adfeed.deknijf.com/terms)"
    assert len(sleeps) == 1
    assert 0 < sleeps[0] <= 2.5
    assert fetcher.requests == 2


@pytest.mark.parametrize("status", [403, 429])
def test_fetcher_stops_on_blocking(status: int) -> None:
    fetcher = make_fetcher(lambda r: httpx.Response(status), [])
    with pytest.raises(ingest.BlockedError):
        fetcher.get("https://www.easa.europa.eu/x")


def test_fetcher_raises_on_server_error() -> None:
    fetcher = make_fetcher(lambda r: httpx.Response(500), [])
    with pytest.raises(httpx.HTTPStatusError):
        fetcher.get("https://www.easa.europa.eu/x")


def _known(conn: sqlite3.Connection, page: str) -> None:
    """Store the rows of one list page as rows that an earlier poll saw."""
    records = parsers.parse_tool(page)
    store.upsert_source_records(conn, "tool", records, "2026-12-15T00:00:00+00:00", full_snapshot=False)


def test_fetch_tool_stops_at_the_first_page_without_news(
    conn: sqlite3.Connection, tmp_path: Path, tool_pages: list[str], tool_fetcher: ToolFetcher
) -> None:
    _known(conn, tool_pages[1])
    seen: list[str] = []
    result = ingest.fetch_tool(conn, tool_fetcher([*tool_pages, tool_pages[1]], seen), tmp_path / "raw")
    assert seen == ["/", "/page-2"]
    assert (result.rows, result.new) == (7, 4)
    assert sorted(p.name for p in (tmp_path / "raw").iterdir()) == ["tool-1.html", "tool-2.html"]
    # Nothing new: one request, unless the caller asks for more pages.
    for min_pages, paths in ((1, ["/"]), (3, ["/", "/page-2", "/page-3"])):
        seen.clear()
        again = ingest.fetch_tool(conn, tool_fetcher([*tool_pages, tool_pages[1]], seen), min_pages=min_pages)
        assert seen == paths
        assert (again.new, again.changed) == (0, 0)


def test_fetch_tool_follows_a_changed_row(
    conn: sqlite3.Connection, tool_pages: list[str], tool_fetcher: ToolFetcher
) -> None:
    for page in tool_pages:
        _known(conn, page)
    changed = tool_pages[0].replace("2027-01-05", "2027-01-19")
    assert changed != tool_pages[0]
    seen: list[str] = []
    assert ingest.fetch_tool(conn, tool_fetcher([changed, tool_pages[1]], seen)).changed == 1
    assert seen == ["/", "/page-2"]


def test_fetch_tool_failure_stores_nothing_and_is_recorded(
    conn: sqlite3.Connection, tool_pages: list[str], tool_fetcher: ToolFetcher
) -> None:
    """A stored first page would hide the rows of the failed page from every later run."""
    with pytest.raises(httpx.HTTPStatusError):
        ingest.fetch_tool(conn, tool_fetcher(tool_pages[:1]))
    assert conn.execute("SELECT count(*) FROM source_record").fetchone()[0] == 0
    run = conn.execute("SELECT ok, message FROM sync_run WHERE source='tool'").fetchone()
    assert run["ok"] == 0
    assert "500" in run["message"]


def test_fetch_tool_reports_the_page_limit(
    conn: sqlite3.Connection,
    tool_pages: list[str],
    tool_fetcher: ToolFetcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ingest, "TOOL_MAX_PAGES", 2)
    assert "page limit reached" in ingest.fetch_tool(conn, tool_fetcher(tool_pages)).message


def test_pdf_candidates_and_fetch(
    loaded: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded.execute("DELETE FROM extract")
    loaded.commit()
    candidates = ingest.pdf_candidates(loaded)
    numbers = [c.number for c in candidates]
    assert "2026-0213" in numbers
    assert all(not n.startswith(("US-", "CF-", "BR-", "26-")) for n in numbers)
    assert "2026-0203" in numbers
    assert "2026-0245" in numbers
    assert len(ingest.pdf_candidates(loaded, include_archive=True)) > len(candidates)

    text = (FIXTURES / "pdf-text" / "2026-0199.txt").read_text()
    monkeypatch.setattr(ingest, "pdf_to_text", lambda path: text)

    def handler(request: httpx.Request) -> httpx.Response:
        if "144412" in str(request.url):
            return httpx.Response(
                200, content=b"<html>not a pdf</html>", headers={"content-type": "text/html"}
            )
        return httpx.Response(200, content=b"%PDF-1.7 fake")

    picked = [c for c in candidates if c.number in ("2026-0213", "2026-0199")]
    result = ingest.fetch_pdfs(loaded, make_fetcher(handler, []), tmp_path, picked)
    assert result.new == 1
    assert "2026-0213" in result.message
    stored = list((tmp_path / "pdf-text").glob("*.txt"))
    assert len(stored) == 1
    assert not list(tmp_path.rglob("*.pdf"))
    ex = loaded.execute("SELECT * FROM extract WHERE number='2026-0199'").fetchone()
    assert ex["supersedes"] == '["2026-0086"]'
    err = loaded.execute(
        "SELECT fetch_error FROM document WHERE number='2026-0213' AND fetch_error IS NOT NULL"
    )
    assert "not a PDF" in err.fetchone()[0]

    loaded.execute("DELETE FROM extract")
    loaded.commit()
    assert ingest.reparse_pdfs(loaded, tmp_path) == 1
    assert loaded.execute("SELECT COUNT(*) FROM extract").fetchone()[0] == 1


def test_pdf_to_text_requires_poppler(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ingest.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="pdftotext"):
        ingest.pdf_to_text(tmp_path / "x.pdf")
