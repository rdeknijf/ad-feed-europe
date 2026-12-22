"""Command line entry point."""

import logging
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import click

from easa_ad_api import ingest, store
from easa_ad_api.config import get_settings


def _conn() -> sqlite3.Connection:
    """Open the database and close it when the command ends."""
    conn = store.connect(get_settings().database_path)
    click.get_current_context().call_on_close(conn.close)
    return conn


def _fetcher() -> ingest.Fetcher:
    return ingest.Fetcher(delay=get_settings().request_delay_seconds)


def _raw_dir() -> Path:
    return get_settings().private_dir / "raw"


def _file_time(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, UTC).replace(microsecond=0).isoformat()


def _echo(result: ingest.IngestResult) -> None:
    click.echo(
        f"{result.source}: {result.rows} rows, {result.new} new, {result.changed} changed,"
        f" {result.events} events. {result.message}".rstrip()
    )


@click.group()
def main() -> None:
    """Unofficial mirror of EASA's published airworthiness directive list."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


@main.command("ingest-tool")
@click.option("--min-pages", default=1, show_default=True, help="Read at least this many list pages.")
def ingest_tool_cmd(min_pages: int) -> None:
    """Read EASA's tool from the newest page back to the first page without news. Live requests."""
    _echo(ingest.fetch_tool(_conn(), _fetcher(), _raw_dir(), min_pages=min_pages))


@main.command("ingest-archive")
@click.option("--from-file", type=click.Path(exists=True, path_type=Path), required=True)
def ingest_archive_cmd(from_file: Path) -> None:
    """Load a saved copy of the archive page, which EASA withdrew in November 2026."""
    _echo(ingest.ingest_archive(_conn(), from_file.read_text(), f"file:{from_file}", _file_time(from_file)))


@main.command("ingest-interim")
@click.option("--from-file", type=click.Path(exists=True, path_type=Path), required=True)
def ingest_interim_cmd(from_file: Path) -> None:
    """Load a saved copy of the interim page, which EASA withdrew in November 2026."""
    _echo(ingest.ingest_interim(_conn(), from_file.read_text(), f"file:{from_file}", _file_time(from_file)))


@main.command("ingest-csv")
@click.option("--period", type=int, required=True, help="Biweekly period number.")
@click.option("--from-file", type=click.Path(exists=True, path_type=Path), required=True)
def ingest_csv_cmd(period: int, from_file: Path) -> None:
    """Load a saved biweekly CSV zip and report numbers that the interim table lacks."""
    _echo(ingest.ingest_csv(_conn(), from_file.read_bytes(), period, f"file:{from_file}"))


@main.command("fetch-pdfs")
@click.option("--limit", default=20, show_default=True, help="Maximum PDFs to fetch.")
@click.option("--include-archive", is_flag=True, help="Also fetch PDFs of archive-only rows.")
@click.option("--dry-run", is_flag=True, help="List the PDFs that would be fetched.")
def fetch_pdfs_cmd(limit: int, include_archive: bool, dry_run: bool) -> None:
    """Fetch new or changed EASA AD PDFs, keep their text privately, extract header fields."""
    conn = _conn()
    candidates = ingest.pdf_candidates(conn, include_archive=include_archive)[:limit]
    if dry_run:
        for c in candidates:
            click.echo(f"{c.number}\t{c.url}")
        click.echo(f"{len(candidates)} PDFs would be fetched")
        return
    _echo(ingest.fetch_pdfs(conn, _fetcher(), get_settings().private_dir, candidates))


@main.command("reparse-pdfs")
def reparse_pdfs_cmd() -> None:
    """Re-run the PDF header parser over the stored texts. No network."""
    click.echo(f"{ingest.reparse_pdfs(_conn(), get_settings().private_dir)} texts parsed")


@main.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8602, show_default=True)
def serve(host: str, port: int) -> None:
    """Run the API with uvicorn."""
    import uvicorn

    uvicorn.run("easa_ad_api.api:app", host=host, port=port, proxy_headers=True)


def _due(conn: sqlite3.Connection, source: str, every: timedelta) -> bool:
    row = conn.execute("SELECT MAX(started_at) AS t FROM sync_run WHERE source=?", (source,)).fetchone()
    if not row["t"]:
        return True
    return datetime.fromisoformat(row["t"]) + every <= datetime.now(UTC)


def _synced_today(conn: sqlite3.Connection) -> bool:
    today = datetime.now(UTC).date().isoformat()
    row = conn.execute("SELECT 1 FROM sync_run WHERE source='tool' AND ok=1 AND started_at >= ?", (today,))
    return row.fetchone() is not None


@main.command()
@click.option("--pdf-limit", default=10, show_default=True)
def worker(pdf_limit: int) -> None:
    """Scheduled polling of EASA's tool every 30 minutes.

    The first run of a day reads at least 5 pages (100 publications), which picks up
    changes to recent rows below the first page.

    Stops all live calls for 6 hours after HTTP 403 or 429.
    """
    conn = _conn()
    fetcher = _fetcher()
    log = logging.getLogger("worker")
    while True:
        try:
            if _due(conn, "tool", timedelta(minutes=30)):
                min_pages = 1 if _synced_today(conn) else 5
                ingest.fetch_tool(conn, fetcher, _raw_dir(), min_pages=min_pages)
                candidates = ingest.pdf_candidates(conn)[:pdf_limit]
                if candidates:
                    ingest.fetch_pdfs(conn, fetcher, get_settings().private_dir, candidates)
        except ingest.BlockedError:
            log.exception("blocked by source; pausing live calls for 6 hours")
            time.sleep(6 * 3600)
        except Exception:
            log.exception("worker cycle failed")
        time.sleep(60)
