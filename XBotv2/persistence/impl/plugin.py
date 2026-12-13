"""Mount the storage service for the lifetime of the runtime process."""

from XBotv2.persistence.api.contracts import PERSISTENCE
from XBotv2.persistence.api.log import ORDERED_LOG
from XBotv2.persistence.impl.jsonl import Jsonl
from XBotv2.persistence.impl.store import Store
from XBotv2.loader.api.facets import facet


@facet(inject=('runtime_paths',), provide=(PERSISTENCE, ORDERED_LOG))
def mount_process(ctx, config):
    store = Store.open(ctx.runtime_paths.data_dir)
    ctx.provide(PERSISTENCE, store)
    ctx.provide(ORDERED_LOG, Jsonl)
    ctx.dispose(store.close)
