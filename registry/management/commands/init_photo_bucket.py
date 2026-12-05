from botocore.exceptions import ClientError
from django.conf import settings
from django.core.management.base import BaseCommand

from registry.photos import client


class Command(BaseCommand):
    requires_system_checks = []
    help = "Ensure the private demo bucket exists."

    def handle(self, *args, **options):
        s3 = client()
        bucket = settings.PATCH_S3_BUCKET
        try:
            s3.head_bucket(Bucket=bucket)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            options = {}
            if settings.PATCH_S3_REGION != "us-east-1":
                options["CreateBucketConfiguration"] = {"LocationConstraint": settings.PATCH_S3_REGION}
            s3.create_bucket(Bucket=bucket, **options)
