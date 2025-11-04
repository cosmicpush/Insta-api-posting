import logging
import os
import sys
import time
from typing import Optional

import requests

from .oci_storage import (
    OCIStorageClient,
    OCIStorageError,
    ObjectRef,
    PreauthenticatedRequest,
    choose_random_object,
)
from .claude_caption import (
    ClaudeCaptionError,
    generate_caption_with_type,
)
from .config import load_settings
from .image_utils import ImageProcessingError, convert_png_to_jpeg, derive_jpeg_key
from .instagram_api import (
    InstagramApiError,
    check_instagram_container,
    create_instagram_media,
    get_instagram_user_details,
    publish_instagram_media,
)


def _format_instagram_label(details: Optional[dict], user_id: Optional[str]) -> Optional[str]:
    if not details and not user_id:
        return None

    name = details.get("name") if details else None
    username = details.get("username") if details else None
    handle = f"@{username}" if username else None
    identifier = handle or user_id

    if name and identifier and name != identifier:
        return f"{name} ({identifier})"
    return name or identifier


def _send_telegram_message(
    bot_token: Optional[str],
    chat_id: Optional[str],
    message: str,
    logger: logging.Logger,
) -> None:
    if not bot_token or not chat_id:
        return

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        response = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": message,
            },
            timeout=10,
        )
        response.raise_for_status()
    except requests.RequestException as exc:  # pragma: no cover - network failure
        logger.warning("Failed to send Telegram notification: %s", exc)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logger = logging.getLogger("insta_poster")

    telegram_bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    try:
        settings = load_settings()
    except (RuntimeError, ValueError) as exc:
        logger.error("Configuration error: %s", exc)
        _send_telegram_message(
            telegram_bot_token,
            telegram_chat_id,
            "\n".join(
                [
                    "❌ Instagram poster failed",
                    f"Error: {exc}",
                ]
            ),
            logger,
        )
        return 1

    telegram_bot_token = settings.telegram_bot_token or telegram_bot_token
    telegram_chat_id = settings.telegram_chat_id or telegram_chat_id

    instagram_details: Optional[dict] = None

    if settings.instagram_access_token and settings.instagram_user_id:
        try:
            instagram_details = get_instagram_user_details(
                settings.instagram_access_token,
                settings.instagram_user_id,
            )
        except InstagramApiError as exc:
            logger.warning("Failed to fetch Instagram account details: %s", exc)

    instagram_label = _format_instagram_label(instagram_details, settings.instagram_user_id)

    caption: Optional[str] = None
    storage: Optional[OCIStorageClient] = None
    selected_object: Optional[ObjectRef] = None
    jpeg_object: Optional[ObjectRef] = None
    par_request: Optional[PreauthenticatedRequest] = None
    instagram_success = False
    instagram_error: Optional[str] = None
    instagram_media_id: Optional[str] = None

    def finish(result_code: int, *, error: Optional[str] = None) -> int:
        nonlocal par_request

        if par_request and storage:
            try:
                storage.revoke_preauthenticated_request(par_request)
            except OCIStorageError as exc:
                logger.warning("Failed to revoke pre-authenticated request: %s", exc)
            finally:
                par_request = None

        if telegram_bot_token and telegram_chat_id:
            if instagram_success:
                heading = "✅ Instagram post published"
            else:
                heading = "❌ Instagram poster failed"

            lines = [heading]

            if selected_object:
                lines.append(f"Object Key: {selected_object.key}")

            if settings.instagram_user_id and settings.instagram_access_token:
                descriptor = instagram_label or settings.instagram_user_id
                if instagram_success:
                    lines.append(f"Instagram: Posted to {descriptor}")
                    if instagram_media_id:
                        lines.append(f"Instagram Media ID: {instagram_media_id}")
                else:
                    lines.append(f"Instagram: Failed for {descriptor}")
                    if instagram_error:
                        lines.append(f"Instagram Error: {instagram_error}")
            else:
                lines.append("Instagram: Skipped (not configured)")

            if error:
                lines.append(f"Error: {error}")

            message = "\n".join(lines)
            _send_telegram_message(telegram_bot_token, telegram_chat_id, message, logger)

        return result_code

    try:
        storage = OCIStorageClient(
            settings.oci_namespace,
            region=settings.oci_region,
            profile=settings.oci_profile,
        )
    except OCIStorageError as exc:
        logger.error("Failed to initialize OCI storage client: %s", exc)
        return finish(1, error=str(exc))

    logger.info("Selecting random PNG from bucket %s", settings.bucket)

    try:
        objects = storage.list_png_objects(settings.bucket, settings.object_prefix)
        selected_object = choose_random_object(objects)
        logger.info("Selected %s", selected_object.key)
        png_bytes = storage.download_object(selected_object)
        logger.info("Downloaded %s bytes", len(png_bytes))
    except OCIStorageError as exc:
        logger.error("OCI operation failed: %s", exc)
        return finish(1, error=str(exc))

    try:
        jpeg_bytes = convert_png_to_jpeg(png_bytes)
    except ImageProcessingError as exc:
        logger.error("Failed to convert PNG to JPEG: %s", exc)
        return finish(1, error=str(exc))

    jpeg_key = derive_jpeg_key(selected_object.key, settings.jpeg_prefix)
    jpeg_object = ObjectRef(bucket=settings.bucket, key=jpeg_key)

    try:
        storage.upload_bytes(jpeg_object, jpeg_bytes, "image/jpeg")
        logger.info("Uploaded converted JPEG to %s", jpeg_object.key)
        par_request = storage.generate_presigned_url(
            jpeg_object, settings.presign_expiration_seconds
        )
        presigned_url = par_request.url
        logger.info(
            "Generated pre-authenticated URL valid for %s seconds",
            settings.presign_expiration_seconds,
        )
    except OCIStorageError as exc:
        logger.error("OCI operation failed during JPEG upload: %s", exc)
        return finish(1, error=str(exc))

    if settings.enable_captioning:
        try:
            caption = generate_caption_with_type(settings, presigned_url, "image/jpeg")
            logger.info("Generated caption for %s", selected_object.key)
        except ClaudeCaptionError as exc:
            logger.error("Failed to generate caption via Claude: %s", exc)
            caption = ""
            logger.info("Caption generation failed; posting without caption")
    else:
        caption = ""
        logger.info("Caption generation disabled; posting without caption")

    instagram_success = False
    instagram_caption = caption or ""

    if settings.instagram_user_id and settings.instagram_access_token:
        try:
            container_id = create_instagram_media(
                settings.instagram_access_token,
                settings.instagram_user_id,
                presigned_url,
                instagram_caption,
            )
            logger.info("Created Instagram media container %s", container_id)
            wait_seconds = max(settings.media_wait_seconds, 0)
            if wait_seconds:
                logger.info(
                    "Waiting %s seconds for Instagram media processing", wait_seconds
                )
                time.sleep(wait_seconds)

            try:
                status_payload = check_instagram_container(
                    settings.instagram_access_token,
                    container_id,
                )
            except InstagramApiError as exc:
                logger.warning(
                    "Could not confirm Instagram container status: %s", exc
                )
                status_payload = None

            if status_payload:
                status = status_payload.get("status")
                status_code = status_payload.get("status_code")
                if status:
                    logger.info("Instagram container status: %s", status)
                if status_code and status_code.upper() == "ERROR":
                    logger.warning(
                        "Instagram container returned error payload: %s",
                        status_payload,
                    )
                    raise InstagramApiError(
                        "Instagram reported media error during processing"
                    )

            media_id = publish_instagram_media(
                settings.instagram_access_token,
                settings.instagram_user_id,
                container_id,
            )
            logger.info("Published Instagram media %s", media_id)
            instagram_media_id = media_id
            instagram_success = True
        except InstagramApiError as exc:
            instagram_error = str(exc)
            logger.error("Instagram posting failed: %s", exc)
    else:
        logger.warning("Instagram credentials not configured; skipping Instagram post")

    try:
        storage.delete_object(jpeg_object)
        logger.info("Deleted converted JPEG %s", jpeg_object.key)
    except OCIStorageError as exc:
        logger.warning("Failed to delete JPEG %s: %s", jpeg_object.uri, exc)

    if instagram_success:
        try:
            storage.delete_object(selected_object)
            logger.info(
                "Deleted original PNG %s from bucket %s",
                selected_object.key,
                settings.bucket,
            )
        except OCIStorageError as exc:
            logger.warning(
                "Post succeeded but failed to delete %s: %s",
                selected_object.uri,
                exc,
            )
        return finish(0)

    logger.error("Failed to publish to Instagram")
    return finish(1)


if __name__ == "__main__":
    sys.exit(main())
