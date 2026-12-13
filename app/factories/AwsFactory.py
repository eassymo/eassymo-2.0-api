import functools
import os

import boto3
from dotenv import load_dotenv

load_dotenv()

def create_aws_session():
    return boto3.Session(aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
                        aws_secret_access_key=os.getenv(
                            "AWS_SECRET_ACCESS_KEY"),
                        region_name=os.getenv("AWS_REGION"))


@functools.lru_cache(maxsize=1)
def get_s3_client():
    """One shared, thread-safe S3 client (boto3 clients are safe across threads)."""
    return boto3.client("s3",
                        region_name=os.getenv("AWS_REGION"),
                        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
                        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"))
