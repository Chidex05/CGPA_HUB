import os
import sys
from tempfile import NamedTemporaryFile
import uuid


def main():
    required = (
        "CLOUDFLARE_R2_ACCOUNT_ID",
        "CLOUDFLARE_R2_ACCESS_KEY_ID",
        "CLOUDFLARE_R2_SECRET_ACCESS_KEY",
        "CLOUDFLARE_R2_BUCKET",
    )
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    if missing:
        print("R2 integration test not run; configure: " + ", ".join(missing))
        return 2

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
        import requests
        from ai_studio_storage import R2Storage, R2StorageError
    except ImportError:
        print("R2 integration test not run; install project requirements first.")
        return 2

    storage = None
    object_key = f"ai-studio/{uuid.uuid4().hex}.mp4"
    payload = b"CGPA Hub isolated R2 integration test."
    uploaded = False
    deleted = False
    client = None
    try:
        storage = R2Storage()
        account_id = os.environ["CLOUDFLARE_R2_ACCOUNT_ID"].strip()
        access_key = os.environ["CLOUDFLARE_R2_ACCESS_KEY_ID"].strip()
        secret_key = os.environ["CLOUDFLARE_R2_SECRET_ACCESS_KEY"].strip()
        bucket = os.environ["CLOUDFLARE_R2_BUCKET"].strip()
        client = boto3.client(
            "s3",
            endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="auto",
        )
        with NamedTemporaryFile(prefix="cgpa-r2-check-", suffix=".mp4") as upload:
            upload.write(payload)
            upload.flush()
            storage.put_file(upload.name, object_key, "video/mp4")
        uploaded = True
        url = storage.signed_playback_url(object_key)
        response = requests.get(url, timeout=30)
        try:
            if response.status_code != 200 or response.content != payload:
                print("R2 signed retrieval verification failed.")
                return 1
        finally:
            response.close()
        print("R2 upload and signed retrieval passed.")
    except (
        BotoCoreError,
        ClientError,
        requests.RequestException,
        R2StorageError,
        OSError,
        ValueError,
    ) as error:
        print(f"R2 integration operation failed ({type(error).__name__}).")
        return 1
    finally:
        if uploaded and storage is not None:
            try:
                storage.delete(object_key)
                deleted = True
                client.head_object(
                    Bucket=os.environ["CLOUDFLARE_R2_BUCKET"].strip(),
                    Key=object_key,
                )
                print("R2 cleanup verification failed; temporary object may remain.")
                deleted = False
            except ClientError as error:
                code = error.response.get("Error", {}).get("Code", "")
                deleted = code in {"404", "NoSuchKey", "NotFound"}
                if not deleted:
                    print("R2 cleanup verification failed (permission or service error).")
            except (BotoCoreError, OSError, ValueError) as error:
                print(f"R2 cleanup failed ({type(error).__name__}); inspect the test prefix.")
                deleted = False
    if not uploaded or not deleted:
        return 1
    print("R2 temporary object deletion verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
