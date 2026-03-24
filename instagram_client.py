"""
Instagram Graph API client for posting images.

Prerequisites:
  - Facebook App with Instagram Graph API enabled
  - Instagram Business or Creator account linked to a Facebook Page
  - Long-lived access token with instagram_basic, instagram_content_publish scopes

Posting flow:
  1. Upload image to a publicly accessible URL (we host it temporarily via /media endpoint)
  2. POST /v21.0/{ig-user-id}/media        → create media container → returns creation_id
  3. POST /v21.0/{ig-user-id}/media_publish → publish container     → returns media_id

Docs: https://developers.facebook.com/docs/instagram-api/guides/content-publishing
"""

import httpx

GRAPH_API_BASE = "https://graph.facebook.com/v21.0"


class InstagramClient:
    def __init__(self, access_token: str, business_account_id: str) -> None:
        self.access_token = access_token
        self.account_id = business_account_id

    # ------------------------------------------------------------------
    # Single image post
    # ------------------------------------------------------------------

    async def post_image(
        self,
        image_url: str,
        caption: str,
    ) -> str:
        """
        Post a single image to Instagram.

        Args:
            image_url: Publicly accessible URL of the image.
            caption:   Caption text for the post.

        Returns:
            Instagram media ID of the published post.
        """
        container_id = await self._create_media_container(image_url, caption)
        return await self._publish_media(container_id)

    async def _create_media_container(self, image_url: str, caption: str) -> str:
        """Step 1: Create a media container."""
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{GRAPH_API_BASE}/{self.account_id}/media",
                data={
                    "image_url": image_url,
                    "caption": caption,
                    "access_token": self.access_token,
                },
            )
        resp.raise_for_status()
        data = resp.json()
        if "id" not in data:
            raise RuntimeError(f"Failed to create media container: {data}")
        container_id = data["id"]
        # Wait until container is ready
        await self._wait_for_container(container_id)
        return container_id

    async def _wait_for_container(
        self, container_id: str, max_retries: int = 10
    ) -> None:
        import asyncio
        for _ in range(max_retries):
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(
                    f"{GRAPH_API_BASE}/{container_id}",
                    params={
                        "fields": "status_code",
                        "access_token": self.access_token,
                    },
                )
            resp.raise_for_status()
            status = resp.json().get("status_code", "")
            if status == "FINISHED":
                return
            if status == "ERROR":
                raise RuntimeError(f"Media container {container_id} processing failed")
            await asyncio.sleep(3)
        raise TimeoutError(f"Media container {container_id} not ready after {max_retries} retries")

    async def _publish_media(self, container_id: str) -> str:
        """Step 2: Publish the media container."""
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{GRAPH_API_BASE}/{self.account_id}/media_publish",
                data={
                    "creation_id": container_id,
                    "access_token": self.access_token,
                },
            )
        resp.raise_for_status()
        data = resp.json()
        if "id" not in data:
            raise RuntimeError(f"Failed to publish media: {data}")
        return data["id"]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def get_account_info(self) -> dict:
        """Fetch basic info about the linked Instagram account."""
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{GRAPH_API_BASE}/{self.account_id}",
                params={
                    "fields": "id,name,username,profile_picture_url",
                    "access_token": self.access_token,
                },
            )
        resp.raise_for_status()
        return resp.json()

    async def check_publishing_limit(self) -> dict:
        """
        Check how many posts remain in the 24-hour rolling window (limit: 25/day).
        """
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{GRAPH_API_BASE}/{self.account_id}/content_publishing_limit",
                params={
                    "fields": "config,quota_usage",
                    "access_token": self.access_token,
                },
            )
        resp.raise_for_status()
        return resp.json()
