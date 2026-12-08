"""Opt-in AWS custody for enterprise audit evidence."""

from __future__ import annotations

import base64
import re
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_der_public_key

from .audit_archive import ARCHIVE_ID, MAX_ARCHIVE_BYTES

_KEY_ARN = re.compile(
    r"arn:aws(?:-[a-z0-9-]+)?:kms:(?P<region>[a-z0-9-]+):[0-9]{12}:key/"
    r"(?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|mrk-[0-9a-f]{32})"
)
_KEY_SPEC = "ECC_NIST_EDWARDS25519"
_ALGORITHM = "ED25519_SHA_512"


@contextmanager
def _provider_errors():
    try:
        yield
    except (BotoCoreError, ClientError):
        raise OSError("AWS audit custody operation unavailable") from None


def _client(service: str, region: str):
    with _provider_errors():
        return boto3.Session().client(
            service, region_name=region,
            config=Config(
                connect_timeout=3, read_timeout=6, retries={"mode": "standard", "total_max_attempts": 2},
                ignore_configured_endpoint_urls=True,
            ),
        )


class KmsAuditSigningKey:
    """An AWS-generated, pinned Ed25519 key with locally verified signatures."""

    def __init__(self, key_arn: str, *, client=None):
        match = _KEY_ARN.fullmatch(key_arn)
        if match is None:
            raise ValueError("Audit signing requires an immutable KMS key ARN")
        self.key_arn = key_arn
        self._kms = _client("kms", match["region"]) if client is None else client
        with _provider_errors():
            metadata = self._kms.describe_key(KeyId=key_arn).get("KeyMetadata", {})
            if (
                metadata.get("Arn") != key_arn or metadata.get("Origin") != "AWS_KMS"
                or metadata.get("KeyManager") != "CUSTOMER"
                or metadata.get("Enabled") is not True or metadata.get("KeyState") != "Enabled"
                or metadata.get("KeySpec") != _KEY_SPEC or metadata.get("KeyUsage") != "SIGN_VERIFY"
                or _ALGORITHM not in metadata.get("SigningAlgorithms", ())
            ):
                raise ValueError("KMS key metadata does not meet audit signing requirements")
            public = self._kms.get_public_key(KeyId=key_arn)
        if (
            public.get("KeyId") != key_arn or public.get("KeySpec") != _KEY_SPEC
            or public.get("KeyUsage") != "SIGN_VERIFY" or _ALGORITHM not in public.get("SigningAlgorithms", ())
        ):
            raise ValueError("KMS did not confirm the pinned audit signing key")
        try:
            der = public["PublicKey"]
            key = load_der_public_key(der)
        except (KeyError, TypeError, ValueError, UnsupportedAlgorithm):
            raise ValueError("KMS audit public key is invalid") from None
        if not isinstance(key, Ed25519PublicKey) or key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo) != der:
            raise ValueError("KMS audit public key must be canonical Ed25519")
        self._public_key = key

    def public_key(self) -> Ed25519PublicKey:
        return self._public_key

    def sign(self, data: bytes) -> bytes:
        if not 1 <= len(data) <= 4096:
            raise ValueError("KMS audit signing message must contain 1 to 4096 bytes")
        with _provider_errors():
            response = self._kms.sign(KeyId=self.key_arn, Message=data, MessageType="RAW", SigningAlgorithm=_ALGORITHM)
        signature = response.get("Signature")
        if (
            response.get("KeyId") != self.key_arn or response.get("SigningAlgorithm") != _ALGORITHM
            or not isinstance(signature, bytes) or len(signature) != 64
        ):
            raise OSError("KMS did not return the pinned audit signature")
        try:
            self._public_key.verify(signature, data)
        except InvalidSignature:
            raise OSError("KMS audit signature failed independent verification") from None
        return signature


class S3ObjectLockAuditArchive:
    """An owner-pinned S3 archive whose successful reads verify locked versions."""

    def __init__(
        self, *, bucket: str, owner: str, region: str, prefix: str, retain_until: datetime, client=None,
    ):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) or not re.fullmatch(r"[0-9]{12}", owner):
            raise ValueError("Audit archive requires an S3 bucket and its expected account ID")
        if not re.fullmatch(r"[a-z0-9-]+", region) or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", prefix):
            raise ValueError("Audit archive requires an S3 region and a dedicated object prefix")
        if retain_until.utcoffset() is None or retain_until.microsecond:
            raise ValueError("S3 audit retention requires a timezone-aware timestamp with whole seconds")
        self.retain_until = retain_until.astimezone(timezone.utc)
        self._check_deadline()
        self._s3 = _client("s3", region) if client is None else client
        self._bucket = {"Bucket": bucket, "ExpectedBucketOwner": owner}
        self._prefix = prefix
        with _provider_errors():
            if self._s3.get_bucket_versioning(**self._bucket).get("Status") != "Enabled":
                raise ValueError("S3 audit archive requires enabled bucket versioning")
            configuration = self._s3.get_object_lock_configuration(**self._bucket)
            if configuration.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled") != "Enabled":
                raise ValueError("S3 audit archive requires enabled Object Lock")

    def _check_deadline(self) -> None:
        if self.retain_until <= datetime.now(timezone.utc):
            raise ValueError("S3 audit archive retention deadline has passed")

    def _object(self, digest: str) -> dict:
        if ARCHIVE_ID.fullmatch(digest) is None:
            raise ValueError("Malformed audit archive content address")
        return {**self._bucket, "Key": f"{self._prefix}/{digest}.json"}

    @staticmethod
    def _version(response: dict) -> str:
        version = response.get("VersionId")
        if response.get("DeleteMarker") is True or not isinstance(version, str) or not version or version == "null":
            raise ValueError("S3 audit archive requires a concrete object version")
        return version

    def _read_version(self, digest: str, address: dict, version: str) -> bytes:
        self._check_deadline()
        checksum = base64.b64encode(bytes.fromhex(digest)).decode("ascii")
        with _provider_errors():
            retention = self._s3.get_object_retention(**address, VersionId=version).get("Retention", {})
            deadline = retention.get("RetainUntilDate")
            if (
                retention.get("Mode") != "COMPLIANCE" or not isinstance(deadline, datetime)
                or deadline.utcoffset() is None or deadline < self.retain_until
            ):
                raise ValueError("S3 audit version lacks the required compliance retention")
            result = self._s3.get_object(**address, VersionId=version, ChecksumMode="ENABLED")
            body = result.get("Body")
            if body is None:
                raise ValueError("S3 audit archive response omitted the version body")
            with closing(body) as stream:
                size = result.get("ContentLength")
                if (
                    self._version(result) != version or result.get("ChecksumSHA256") != checksum
                    or type(size) is not int or not 0 <= size <= MAX_ARCHIVE_BYTES
                ):
                    raise ValueError("S3 audit archive version, checksum or length verification failed")
                data = stream.read(size + 1)
        if len(data) != size or sha256(data).hexdigest() != digest:
            raise ValueError("S3 audit archive content failed digest verification")
        return data

    def read(self, digest: str) -> bytes:
        self._check_deadline()
        address = self._object(digest)
        with _provider_errors():
            latest = self._s3.head_object(**address)
        return self._read_version(digest, address, self._version(latest))

    def write(self, data: bytes) -> str:
        self._check_deadline()
        if len(data) > MAX_ARCHIVE_BYTES:
            raise ValueError("Audit archive segment exceeds its byte limit")
        digest = sha256(data).hexdigest()
        checksum = base64.b64encode(bytes.fromhex(digest)).decode("ascii")
        address = self._object(digest)
        with _provider_errors():
            try:
                result = self._s3.put_object(
                    **address, Body=data, ContentType="application/json", IfNoneMatch="*",
                    ChecksumAlgorithm="SHA256", ChecksumSHA256=checksum,
                    ObjectLockMode="COMPLIANCE", ObjectLockRetainUntilDate=self.retain_until,
                )
            except ClientError as error:
                if (
                    error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412
                    or error.response.get("Error", {}).get("Code") != "PreconditionFailed"
                ):
                    raise
                result = None
        if result is None:
            observed = self.read(digest)
        else:
            if result.get("ChecksumSHA256") != checksum:
                raise ValueError("S3 audit archive upload did not confirm the content checksum")
            observed = self._read_version(digest, address, self._version(result))
        if observed != data:
            raise ValueError("S3 audit archive content conflicts with publication")
        return digest
