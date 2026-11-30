"""Encryption at rest for the template store (AES-256-GCM).

Every file the template store writes is encrypted; nothing is ever written in
plain text. The key comes from one of:

  * SIGCARE_TEMPLATE_ENCRYPTION_KEY   - 32-byte key, base64 (generate with
                                         `sigcare-templates generate-key`), kept in .env
                                         or a secrets manager, never in git; or
  * SIGCARE_TEMPLATE_KMS_KEY_ID       - an AWS KMS key: a data key is generated once,
                                         stored only in KMS-encrypted form in the store
                                         itself (datakey.kms, in S3 or locally) and
                                         decrypted by KMS at start.

Old keys listed in SIGCARE_TEMPLATE_ENCRYPTION_KEY_PREVIOUS (comma separated) can
still decrypt; files are re-encrypted with the current key when next written, or
all at once with `sigcare-templates rekey`.

File format: b'SGT1' | key id (4 bytes) | nonce (12 bytes) | ciphertext+tag.
The file's name inside the store is bound as associated data, so a file cannot be
swapped for another one undetected.
"""
from __future__ import annotations

import base64
import hashlib
import os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b'SGT1'


class EncryptionConfigError(RuntimeError):
    """The template store has no usable key: it refuses to run rather than store plain text."""


def _key_id(key: bytes) -> bytes:
    return hashlib.sha256(b'sigcare-template-key' + key).digest()[:4]


def decode_key(value: str, name: str) -> bytes:
    try:
        key = base64.urlsafe_b64decode(value.strip() + '=' * (-len(value.strip()) % 4))
    except Exception as exc:
        raise EncryptionConfigError(f'{name} is not valid base64') from exc
    if len(key) != 32:
        raise EncryptionConfigError(f'{name} must decode to 32 bytes (AES-256); got {len(key)}')
    return key


def generate_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


class Cipher:
    def __init__(self, key: bytes, previous: list[bytes] | tuple[bytes, ...] = ()):
        if len(key) != 32:
            raise EncryptionConfigError('encryption key must be 32 bytes')
        self._current = (_key_id(key), AESGCM(key))
        self._keys = {_key_id(k): AESGCM(k) for k in (*previous, key)}

    def encrypt(self, data: bytes, aad: str) -> bytes:
        kid, aead = self._current
        nonce = os.urandom(12)
        return MAGIC + kid + nonce + aead.encrypt(nonce, data, aad.encode())

    def decrypt(self, blob: bytes, aad: str) -> bytes:
        if blob[:4] != MAGIC:
            raise ValueError('not an encrypted SigCare template file')
        kid, nonce, body = blob[4:8], blob[8:20], blob[20:]
        aead = self._keys.get(kid)
        if aead is None:
            raise ValueError('file was encrypted with a key that is not configured')
        return aead.decrypt(nonce, body, aad.encode())

    def is_current(self, blob: bytes) -> bool:
        return blob[4:8] == self._current[0]


def cipher_from_env(backend, kms_client=None) -> Cipher:
    """Build the cipher from the environment; raises EncryptionConfigError if none is configured.

    backend: the store's object back end (store.S3Backend or store.LocalBackend); with KMS
    the wrapped data key is kept there as datakey.kms."""
    previous = [decode_key(k, 'SIGCARE_TEMPLATE_ENCRYPTION_KEY_PREVIOUS')
                for k in os.getenv('SIGCARE_TEMPLATE_ENCRYPTION_KEY_PREVIOUS', '').split(',') if k.strip()]
    raw = os.getenv('SIGCARE_TEMPLATE_ENCRYPTION_KEY', '').strip()
    kms_key_id = os.getenv('SIGCARE_TEMPLATE_KMS_KEY_ID', '').strip()
    if raw and kms_key_id:
        raise EncryptionConfigError('set SIGCARE_TEMPLATE_ENCRYPTION_KEY or SIGCARE_TEMPLATE_KMS_KEY_ID, not both')
    if raw:
        return Cipher(decode_key(raw, 'SIGCARE_TEMPLATE_ENCRYPTION_KEY'), previous)
    if kms_key_id:
        return Cipher(_kms_data_key(backend, kms_key_id, kms_client), previous)
    raise EncryptionConfigError(
        'The template store must be encrypted: set SIGCARE_TEMPLATE_ENCRYPTION_KEY '
        '(sigcare-templates generate-key) or SIGCARE_TEMPLATE_KMS_KEY_ID.')


def _kms_data_key(backend, kms_key_id: str, kms_client=None) -> bytes:
    import boto3
    from .store import PreconditionFailed
    kms = kms_client or boto3.client('kms', region_name=os.getenv('AWS_REGION', 'eu-west-2'))
    existing = backend.read('datakey.kms')
    if existing is not None:
        return kms.decrypt(CiphertextBlob=existing[0], KeyId=kms_key_id)['Plaintext']
    generated = kms.generate_data_key(KeyId=kms_key_id, KeySpec='AES_256')
    try:
        # Create-if-absent: if the api or worker container created the data key first,
        # that key is used, so only one data key ever exists.
        backend.write('datakey.kms', generated['CiphertextBlob'], if_absent=True)
        return generated['Plaintext']
    except PreconditionFailed:
        return kms.decrypt(CiphertextBlob=backend.read('datakey.kms')[0], KeyId=kms_key_id)['Plaintext']
