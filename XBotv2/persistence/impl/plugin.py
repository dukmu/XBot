"""Mount the storage service for the lifetime of the runtime process."""

from XBotv2.persistence.api.contracts import PERSISTENCE, open_store


def mount_process(ctx, config):
    store = open_store(ctx.runtime_paths.data_dir)
    ctx.provide(PERSISTENCE, store)
    ctx.dispose(store.close)


mount_process.inject = ('runtime_paths',)
mount_process.provide = (PERSISTENCE,)
