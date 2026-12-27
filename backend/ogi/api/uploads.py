"""Reading uploaded files without trusting their size."""
from fastapi import HTTPException, UploadFile


async def read_upload(file: UploadFile, max_bytes: int, too_large_detail: str) -> bytes:
    """The content of an upload, or a 400 if it is larger than `max_bytes`.

    Reads at most one byte past the limit, so an oversized file never ends up in memory.
    """
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(status_code=400, detail=too_large_detail)
    return content
