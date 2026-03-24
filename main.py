"""
Instagram Auto Poster
======================
Web app that:
  1. Accepts an image upload + caption text
  2. Creates a captioned design via Canva Connect API (Autofill)
  3. Exports the design as JPEG
  4. Posts the image + caption to Instagram via Graph API

Run:
    uvicorn main:app --reload
"""

import os
import uuid
import base64
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from canva_client import CanvaClient
from instagram_client import InstagramClient

load_dotenv()

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

CANVA_CLIENT_ID = os.getenv("CANVA_CLIENT_ID", "")
CANVA_CLIENT_SECRET = os.getenv("CANVA_CLIENT_SECRET", "")
CANVA_TEMPLATE_ID = os.getenv("CANVA_TEMPLATE_ID", "")

INSTAGRAM_ACCESS_TOKEN = os.getenv("INSTAGRAM_ACCESS_TOKEN", "")
INSTAGRAM_BUSINESS_ACCOUNT_ID = os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "")

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")
CANVA_REDIRECT_URI = f"{BASE_URL}/auth/canva/callback"

# Temp storage for uploaded / exported images (served as static files)
UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = FastAPI(title="Instagram Auto Poster")
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")
templates = Jinja2Templates(directory="templates")

# In-memory OAuth state store (use Redis / DB in production)
_oauth_sessions: dict[str, dict] = {}

canva = CanvaClient(
    client_id=CANVA_CLIENT_ID,
    client_secret=CANVA_CLIENT_SECRET,
    redirect_uri=CANVA_REDIRECT_URI,
)
instagram = InstagramClient(
    access_token=INSTAGRAM_ACCESS_TOKEN,
    business_account_id=INSTAGRAM_BUSINESS_ACCOUNT_ID,
)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


# ---------------------------------------------------------------------------
# Canva OAuth2
# ---------------------------------------------------------------------------

@app.get("/auth/canva")
async def canva_auth():
    """Redirect user to Canva's OAuth consent page."""
    auth_url, code_verifier, state = canva.build_auth_url()
    _oauth_sessions[state] = {"code_verifier": code_verifier}
    return JSONResponse({"auth_url": auth_url})


@app.get("/auth/canva/callback")
async def canva_callback(code: str, state: str):
    """Handle Canva OAuth callback and store the access token."""
    session = _oauth_sessions.pop(state, None)
    if not session:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")
    await canva.exchange_code(code, session["code_verifier"])
    return HTMLResponse(
        "<html><body><h2>Canva connected! "
        '<a href="/">Go back</a></h2></body></html>'
    )


# ---------------------------------------------------------------------------
# Main pipeline: upload → Canva → Instagram
# ---------------------------------------------------------------------------

@app.post("/api/post")
async def create_and_post(
    image: UploadFile = File(..., description="Image to post"),
    caption: str = Form(..., description="Caption / telop text"),
    image_field: str = Form("image", description="Canva template image field name"),
    text_field: str = Form("caption", description="Canva template text field name"),
):
    """
    Full pipeline:
      1. Upload image to Canva as an asset
      2. Autofill template with image + caption
      3. Export designed image
      4. Serve exported image, then post to Instagram
    """
    if not canva._token:
        raise HTTPException(
            status_code=401,
            detail="Canva not authenticated. Visit /auth/canva first.",
        )

    # -- 1. Read uploaded image -----------------------------------------------
    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"
    filename = image.filename or "upload.jpg"

    # -- 2. Upload to Canva ----------------------------------------------------
    try:
        asset_id = await canva.upload_asset(image_bytes, filename, mime_type)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Canva asset upload failed: {exc}")

    # -- 3. Create design via Autofill -----------------------------------------
    if not CANVA_TEMPLATE_ID:
        raise HTTPException(
            status_code=500,
            detail="CANVA_TEMPLATE_ID is not configured. Set it in .env.",
        )
    try:
        design_id = await canva.create_design_from_template(
            template_id=CANVA_TEMPLATE_ID,
            asset_id=asset_id,
            caption=caption,
            image_field=image_field,
            text_field=text_field,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Canva autofill failed: {exc}")

    # -- 4. Export design ------------------------------------------------------
    try:
        export_url = await canva.export_design(design_id, format="jpg")
        export_bytes = await canva.download_image(export_url)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Canva export failed: {exc}")

    # -- 5. Save exported image locally so Instagram can fetch it --------------
    local_filename = f"{uuid.uuid4().hex}.jpg"
    local_path = UPLOAD_DIR / local_filename
    local_path.write_bytes(export_bytes)
    public_image_url = f"{BASE_URL}/uploads/{local_filename}"

    # -- 6. Post to Instagram --------------------------------------------------
    if not INSTAGRAM_ACCESS_TOKEN or not INSTAGRAM_BUSINESS_ACCOUNT_ID:
        # Return the image URL without posting if Instagram is not configured
        return JSONResponse(
            {
                "success": True,
                "instagram_posted": False,
                "message": "Instagram credentials not configured. Image ready but not posted.",
                "canva_design_id": design_id,
                "image_url": public_image_url,
            }
        )

    try:
        media_id = await instagram.post_image(
            image_url=public_image_url,
            caption=caption,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Instagram posting failed: {exc}",
        )

    return JSONResponse(
        {
            "success": True,
            "instagram_posted": True,
            "instagram_media_id": media_id,
            "canva_design_id": design_id,
            "image_url": public_image_url,
        }
    )


# ---------------------------------------------------------------------------
# Convenience: check status
# ---------------------------------------------------------------------------

@app.get("/api/status")
async def status():
    """Check authentication status and account info."""
    result = {
        "canva_authenticated": canva._token is not None,
        "instagram_configured": bool(
            INSTAGRAM_ACCESS_TOKEN and INSTAGRAM_BUSINESS_ACCOUNT_ID
        ),
    }
    if result["instagram_configured"]:
        try:
            info = await instagram.get_account_info()
            result["instagram_account"] = info
        except Exception as exc:
            result["instagram_error"] = str(exc)
    return JSONResponse(result)
