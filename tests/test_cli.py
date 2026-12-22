from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from easa_ad_api import cli, ingest, store

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def test_ingest_from_files(
    runner: CliRunner, env: Path, tmp_path: Path, csv_text: str, zip_csv: Callable[[str], bytes]
) -> None:
    result = runner.invoke(
        cli.main, ["ingest-archive", "--from-file", str(FIXTURES / "archive_trimmed.html")]
    )
    assert result.exit_code == 0, result.output
    assert "archive: 44 rows" in result.output
    result = runner.invoke(cli.main, ["ingest-interim", "--from-file", str(FIXTURES / "interim.html")])
    assert "interim: 67 rows" in result.output
    zipped = tmp_path / "p22.zip"
    zipped.write_bytes(zip_csv(csv_text))
    result = runner.invoke(cli.main, ["ingest-csv", "--from-file", str(zipped)])
    assert result.exit_code != 0
    result = runner.invoke(cli.main, ["ingest-csv", "--period", "22", "--from-file", str(zipped)])
    assert "csv: 20 rows" in result.output
    result = runner.invoke(cli.main, ["fetch-pdfs", "--dry-run", "--limit", "3"])
    assert "3 PDFs would be fetched" in result.output
    result = runner.invoke(cli.main, ["reparse-pdfs"])
    assert "0 texts parsed" in result.output


def test_live_commands_use_fetcher(runner: CliRunner, env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    ok = ingest.IngestResult("x", 1, 1, 0, 0)
    monkeypatch.setattr(
        ingest, "fetch_tool", lambda conn, f, raw, *, min_pages: calls.append(f"tool{min_pages}") or ok
    )
    monkeypatch.setattr(ingest, "fetch_pdfs", lambda conn, f, d, c: calls.append("pdfs") or ok)
    assert runner.invoke(cli.main, ["ingest-tool", "--min-pages", "3"]).exit_code == 0
    assert runner.invoke(cli.main, ["fetch-pdfs"]).exit_code == 0
    assert calls == ["tool3", "pdfs"]


@pytest.mark.parametrize("command", ["ingest-archive", "ingest-interim", "ingest-csv"])
def test_withdrawn_sources_need_a_file(runner: CliRunner, env: Path, command: str) -> None:
    result = runner.invoke(cli.main, [command, "--period", "22"] if command == "ingest-csv" else [command])
    assert "--from-file" in result.output
    assert result.exit_code == 2


def test_synced_today(env: Path) -> None:
    conn = store.connect(env)
    assert not cli._synced_today(conn)
    now = datetime.now(UTC)
    for started, ok, expected in ((now - timedelta(days=1), 1, False), (now, 0, False), (now, 1, True)):
        conn.execute(
            "INSERT INTO sync_run (source, started_at, ok) VALUES ('tool', ?, ?)", (started.isoformat(), ok)
        )
        assert cli._synced_today(conn) is expected
    conn.close()


def test_due(env: Path) -> None:
    conn = store.connect(env)
    assert cli._due(conn, "tool", timedelta(minutes=30))
    recent = datetime.now(UTC).isoformat()
    conn.execute("INSERT INTO sync_run (source, started_at) VALUES ('tool', ?)", (recent,))
    assert not cli._due(conn, "tool", timedelta(minutes=30))
    assert cli._due(conn, "tool", timedelta(0))
    conn.close()


def test_serve_passes_port(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw, app=app))
    assert runner.invoke(cli.main, ["serve", "--port", "8700"]).exit_code == 0
    assert seen["port"] == 8700
    assert seen["app"] == "easa_ad_api.api:app"
