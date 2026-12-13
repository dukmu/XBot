"""Copy declared owner records between already authorized storage scopes."""

from collections.abc import Iterable

from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import PageRequest
from XBotv2.persistence.api.orm import Record, Repository

_PAGE_BYTES = 32 * 1024 * 1024


async def copy_models(source: Repository, target: Repository, models: Iterable[type[Record]]) -> None:
    """Copy owner rows in reference order with bounded read buffers."""
    for model in models:
        cursor = None
        while True:
            page = await run_file_io(
                source.read, lambda tx: tx.page_records(model, PageRequest(128, _PAGE_BYTES, cursor)),
            )
            if page.rows:
                def write(tx):
                    for row in page.rows:
                        tx.insert(model, row)

                await run_file_io(target.write, write)
            cursor = page.next
            if cursor is None:
                break
