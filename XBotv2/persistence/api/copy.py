"""Copy declared owner records between already authorized storage scopes."""

from collections.abc import Iterable

from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import Model, PageRequest, Query, ScopedStore

_PAGE_BYTES = 32 * 1024 * 1024


def select_records(model: Model) -> Query:
    names = ", ".join(field.name for field in model.fields)
    return Query(
        f"copy_{model.name}",
        model.level,
        f"SELECT {names} FROM {model.name}",
        model.fields,
        order=model.primary_key,
    )


async def copy_records(
    source: ScopedStore, target: ScopedStore, records: Iterable[tuple[Model, Query]]
) -> None:
    """Copy owner-declared rows in reference order with bounded read buffers."""
    for model, query in records:
        cursor = None
        while True:

            def read(tx):
                return tx.page(query, {}, PageRequest(128, _PAGE_BYTES, cursor))

            page = await run_file_io(source.read, read)
            if page.rows:

                def write(tx):
                    for row in page.rows:
                        tx.insert(model, row)

                await run_file_io(target.write, write)
            if page.next is None:
                break
            cursor = page.next
