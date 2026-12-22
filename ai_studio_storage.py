import os
import re
from pathlib import Path


class R2StorageError(RuntimeError):
    """Raised when private R2 storage is not configured or unavailable."""


_OBJECT_KEY_PATTERN = re.compile(
    r"^ai-studio/[0-9a-f]{32}\.(?:mp4|webm)$"
)


def _validated_object_key(object_key):
    if not isinstance(object_key, str) or not _OBJECT_KEY_PATTERN.fullmatch(object_key):
        raise ValueError("The private video object key is invalid.")
    return object_key


def _r2_settings():
    account_id = os.environ.get("CLOUDFLARE_R2_ACCOUNT_ID", "").strip()
    access_key = os.environ.get("CLOUDFLARE_R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("CLOUDFLARE_R2_SECRET_ACCESS_KEY", "").strip()
    bucket = os.environ.get("CLOUDFLARE_R2_BUCKET", "").strip()
    missing = [
        name
        for name, value in (
            ("CLOUDFLARE_R2_ACCOUNT_ID", account_id),
            ("CLOUDFLARE_R2_ACCESS_KEY_ID", access_key),
            ("CLOUDFLARE_R2_SECRET_ACCESS_KEY", secret_key),
            ("CLOUDFLARE_R2_BUCKET", bucket),
        )
        if not value
    ]
    if missing:
        raise R2StorageError(
            "Private R2 storage is not configured. Missing environment "
            f"variables: {', '.join(missing)}."
        )
    if not re.fullmatch(r"[a-z0-9]+", account_id):
        raise R2StorageError("The configured R2 account identifier is invalid.")
    return account_id, access_key, secret_key, bucket


class R2Storage:
    def __init__(self, client=None):
        account_id, access_key, secret_key, self.bucket = _r2_settings()
        if client is not None:
            try:
                from botocore.exceptions import BotoCoreError, ClientError
            except ImportError:
                self._storage_errors = ()
            else:
                self._storage_errors = (BotoCoreError, ClientError)
            self.client = client
            return
        try:
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError as error:
            raise R2StorageError(
                "The boto3 package is required for private R2 storage."
            ) from error
        self._storage_errors = (BotoCoreError, ClientError)
        try:
            import boto3
            from botocore.config import Config
        except ImportError as error:
            raise R2StorageError(
                "The boto3 package is required for private R2 storage."
            ) from error
        try:
            self.client = boto3.client(
                "s3",
                endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name="auto",
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    retries={"max_attempts": 2, "mode": "standard"},
                ),
            )
        except (BotoCoreError, ClientError, ValueError) as error:
            raise R2StorageError("Private R2 storage is unavailable.") from error

    def put_file(self, file_path, object_key, content_type):
        object_key = _validated_object_key(object_key)
        try:
            with Path(file_path).open("rb") as media_file:
                self.client.put_object(
                    Bucket=self.bucket,
                    Key=object_key,
                    Body=media_file,
                    ContentType=content_type,
                )
        except OSError as error:
            raise R2StorageError("The video could not be stored in private R2.") from error
        except self._storage_errors as error:
            raise R2StorageError("The video could not be stored in private R2.") from error

    def signed_playback_url(self, object_key, expires_in=300):
        if not 1 <= expires_in <= 900:
            raise ValueError("Signed playback URLs must expire within 15 minutes.")
        object_key = _validated_object_key(object_key)
        try:
            return self.client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": object_key},
                ExpiresIn=expires_in,
            )
        except self._storage_errors as error:
            raise R2StorageError("Private video playback is unavailable.") from error

    def delete(self, object_key):
        object_key = _validated_object_key(object_key)
        try:
            self.client.delete_object(Bucket=self.bucket, Key=object_key)
        except self._storage_errors as error:
            raise R2StorageError("The private video could not be deleted.") from error
