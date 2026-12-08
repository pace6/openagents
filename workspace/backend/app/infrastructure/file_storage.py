"""The Workspace's stored file bytes, in the configured file store."""

import asyncio

from app import storage


class StoredFileContent:
    # The store is looked up on each call: configuration chooses it at startup.
    def load(self, file):
        return storage.get_file_store().read(file.storage_key)

    def open(self, file, span):
        return storage.get_file_store().open_stream(file.storage_key, span, file.size)

    async def store(self, workspace_id, file_id, name, data):
        store = storage.get_file_store()
        return await asyncio.get_running_loop().run_in_executor(None, store.save, str(workspace_id), file_id, name, data)

    def store_now(self, workspace_id, file_id, name, data):
        # On the calling thread: called on the event loop (a Files write), the loop waits for the
        # save; called on a worker thread (a publication), that thread waits.
        return storage.get_file_store().save(str(workspace_id), file_id, name, data)

    async def read_key(self, storage_key):
        store = storage.get_file_store()
        return await asyncio.get_running_loop().run_in_executor(None, store.read, storage_key)

    async def drop(self, storage_key):
        store = storage.get_file_store()
        await asyncio.get_running_loop().run_in_executor(None, store.delete, storage_key)

    def drop_now(self, storage_key):
        # On the calling thread: a publication runs on a worker thread and waits there.
        storage.get_file_store().delete(storage_key)

    def poster(self, file_id, storage_key, size, requester):
        """A video file's poster image (services/video_poster), made in the slot of `requester`."""
        from app.services.video_poster import poster
        return poster(storage.get_file_store(), file_id, storage_key, size, requester)
