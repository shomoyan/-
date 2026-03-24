"""
Canva Connect API client.

Flow:
  1. OAuth2 PKCE → get access token
  2. Upload image as Canva asset
  3. Create design from template via Autofill
  4. Export design as PNG/JPEG
  5. Return the exported image URL

Docs: https://www.canva.com/developers/docs/connect/
"""

import hashlib
import os
import secrets
import base64
import urllib.parse
from dataclasses import dataclass

import httpx

CANVA_API_BASE = "https://api.canva.com/rest/v1"
CANVA_AUTH_URL = "https://www.canva.com/api/oauth/authorize"
CANVA_TOKEN_URL = "https://www.canva.com/api/oauth/token"

# Scopes needed for design creation and export
SCOPES = [
    "asset:read",
    "asset:write",
    "design:content:read",
    "design:content:write",
    "design:meta:read",
]


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str | None = None
    expires_in: int = 3600


class CanvaClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._token: TokenSet | None = None

    # ------------------------------------------------------------------
    # OAuth2 PKCE helpers
    # ------------------------------------------------------------------

    def build_auth_url(self) -> tuple[str, str, str]:
        """Return (auth_url, code_verifier, state)."""
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(code_verifier.encode()).digest()
            )
            .rstrip(b"=")
            .decode()
        )
        state = secrets.token_urlsafe(16)

        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(SCOPES),
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        url = f"{CANVA_AUTH_URL}?{urllib.parse.urlencode(params)}"
        return url, code_verifier, state

    async def exchange_code(self, code: str, code_verifier: str) -> TokenSet:
        """Exchange authorization code for tokens."""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                CANVA_TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                    "code_verifier": code_verifier,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        resp.raise_for_status()
        data = resp.json()
        self._token = TokenSet(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_in=data.get("expires_in", 3600),
        )
        return self._token

    async def refresh_token(self) -> TokenSet:
        """Refresh access token using the stored refresh token."""
        if not self._token or not self._token.refresh_token:
            raise RuntimeError("No refresh token available")
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                CANVA_TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self._token.refresh_token,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        resp.raise_for_status()
        data = resp.json()
        self._token = TokenSet(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token", self._token.refresh_token),
            expires_in=data.get("expires_in", 3600),
        )
        return self._token

    def set_token(self, access_token: str, refresh_token: str | None = None) -> None:
        self._token = TokenSet(access_token=access_token, refresh_token=refresh_token)

    def _auth_headers(self) -> dict[str, str]:
        if not self._token:
            raise RuntimeError("Not authenticated. Call exchange_code() or set_token() first.")
        return {"Authorization": f"Bearer {self._token.access_token}"}

    # ------------------------------------------------------------------
    # Asset upload
    # ------------------------------------------------------------------

    async def upload_asset(self, image_bytes: bytes, filename: str, mime_type: str) -> str:
        """
        Upload an image to Canva and return the asset ID.
        Uses the multipart upload endpoint.
        """
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"{CANVA_API_BASE}/assets",
                headers={
                    **self._auth_headers(),
                    "Asset-Upload-Metadata": (
                        f'{{"name_base64":"{base64.b64encode(filename.encode()).decode()}"}}'
                    ),
                },
                content=image_bytes,
                # Content-Type must match the image type
                # httpx sets it automatically for bytes when we pass `content=`
            )
        resp.raise_for_status()
        data = resp.json()
        # Poll until asset is ready
        asset_id = data["asset"]["id"]
        await self._wait_for_asset(asset_id)
        return asset_id

    async def _wait_for_asset(self, asset_id: str, max_retries: int = 10) -> None:
        import asyncio
        for _ in range(max_retries):
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{CANVA_API_BASE}/assets/{asset_id}",
                    headers=self._auth_headers(),
                )
            resp.raise_for_status()
            status = resp.json().get("asset", {}).get("import_status", {}).get("state", "")
            if status == "success":
                return
            if status == "failed":
                raise RuntimeError(f"Asset upload failed for {asset_id}")
            await asyncio.sleep(2)
        raise TimeoutError(f"Asset {asset_id} not ready after {max_retries} retries")

    # ------------------------------------------------------------------
    # Design creation via Autofill
    # ------------------------------------------------------------------

    async def create_design_from_template(
        self,
        template_id: str,
        asset_id: str,
        caption: str,
        image_field: str = "image",
        text_field: str = "caption",
    ) -> str:
        """
        Create a new design by autofilling a template.
        Returns the new design ID.

        The template must have:
          - An image placeholder named `image_field`
          - A text placeholder named `text_field`
        """
        payload = {
            "brand_template_id": template_id,
            "data": {
                image_field: {
                    "type": "image",
                    "asset_id": asset_id,
                },
                text_field: {
                    "type": "text",
                    "text": caption,
                },
            },
        }
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"{CANVA_API_BASE}/autofills",
                headers={**self._auth_headers(), "Content-Type": "application/json"},
                json=payload,
            )
        resp.raise_for_status()
        data = resp.json()
        job_id = data["job"]["id"]
        return await self._wait_for_autofill(job_id)

    async def _wait_for_autofill(self, job_id: str, max_retries: int = 20) -> str:
        import asyncio
        for _ in range(max_retries):
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{CANVA_API_BASE}/autofills/{job_id}",
                    headers=self._auth_headers(),
                )
            resp.raise_for_status()
            job = resp.json().get("job", {})
            status = job.get("status", "")
            if status == "success":
                return job["result"]["design"]["id"]
            if status == "failed":
                raise RuntimeError(f"Autofill job {job_id} failed: {job.get('error')}")
            await asyncio.sleep(3)
        raise TimeoutError(f"Autofill job {job_id} not completed after {max_retries} retries")

    # ------------------------------------------------------------------
    # Export design
    # ------------------------------------------------------------------

    async def export_design(self, design_id: str, format: str = "jpg") -> str:
        """
        Start an export job and return the download URL of the exported image.
        format: 'jpg' | 'png' | 'pdf'
        """
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{CANVA_API_BASE}/exports",
                headers={**self._auth_headers(), "Content-Type": "application/json"},
                json={
                    "design_id": design_id,
                    "format": format,
                    "export_quality": "regular",
                },
            )
        resp.raise_for_status()
        job_id = resp.json()["job"]["id"]
        return await self._wait_for_export(job_id)

    async def _wait_for_export(self, job_id: str, max_retries: int = 20) -> str:
        import asyncio
        for _ in range(max_retries):
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{CANVA_API_BASE}/exports/{job_id}",
                    headers=self._auth_headers(),
                )
            resp.raise_for_status()
            job = resp.json().get("job", {})
            status = job.get("status", "")
            if status == "success":
                urls = job.get("urls", [])
                if urls:
                    return urls[0]
                raise RuntimeError("Export succeeded but no URL returned")
            if status == "failed":
                raise RuntimeError(f"Export job {job_id} failed")
            await asyncio.sleep(3)
        raise TimeoutError(f"Export job {job_id} not completed after {max_retries} retries")

    # ------------------------------------------------------------------
    # Download exported image bytes
    # ------------------------------------------------------------------

    async def download_image(self, url: str) -> bytes:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.get(url)
        resp.raise_for_status()
        return resp.content
