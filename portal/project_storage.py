"""Private storage for project documents and departmental guidelines."""

from django.conf import settings
from django.core.files.storage import FileSystemStorage, default_storage


class PrivateFileSystemStorage(FileSystemStorage):
    """Local development storage outside MEDIA_ROOT and without public URLs."""

    def url(self, name):
        raise ValueError("Project documents can only be streamed through authorized views.")


def project_private_storage():
    """Use private R2 in deployments and a separate private directory locally."""
    backend = settings.STORAGES.get("default", {}).get("BACKEND", "")
    if "S3Storage" in backend:
        return default_storage
    return PrivateFileSystemStorage(location=settings.BASE_DIR / "private_media")
