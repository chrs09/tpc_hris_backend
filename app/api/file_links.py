"""A fresh signed link for an uploaded file whose link expired while the
page was open (app/core/signed_files.py). Logged-in users only, and only
for links this server signed before."""

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.dependencies import get_current_user
from app.core.signed_files import refresh_link
from app.models.user import User

router = APIRouter(prefix="/files", tags=["File links"])


@router.get("/refresh-link")
def refresh_file_link(
    url: str = Query(..., max_length=2048),
    current_user: User = Depends(get_current_user),
):
    fresh = refresh_link(url)
    if fresh is None:
        raise HTTPException(status_code=400, detail="Not a file link from this app.")
    return {"url": fresh}
