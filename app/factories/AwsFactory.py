import functools
import os
import threading

import boto3
from dotenv import load_dotenv

load_dotenv()

def create_aws_session():
    return boto3.Session(aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
                        aws_secret_access_key=os.getenv(
                            "AWS_SECRET_ACCESS_KEY"),
                        region_name=os.getenv("AWS_REGION"))


_s3_lock = threading.Lock()


@functools.lru_cache(maxsize=1)
def _build_s3_client():
    return boto3.client("s3",
                        region_name=os.getenv("AWS_REGION"),
                        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
                        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"))


def get_s3_client():
    """One shared S3 client (boto3 clients are safe across threads). Creation is serialized:
    boto3's default-session client creation is not thread-safe."""
    with _s3_lock:
        return _build_s3_client()
