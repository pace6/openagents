"""The Workspace's stored file bytes, in the configured file store."""

from app import storage


class StoredFileContent:
    # The store is looked up on each read: configuration chooses it at startup.
    def load(self, file):
        return storage.get_file_store().read(file.storage_key)

    def open(self, file, span):
        return storage.get_file_store().open_stream(file.storage_key, span, file.size)
