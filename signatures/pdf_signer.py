import io
from asn1crypto import keys as asn1_keys, pem, x509 as asn1_x509
from cryptography.hazmat.primitives import serialization
from django.core.files.uploadedfile import SimpleUploadedFile
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign import fields, signers, validation
from pyhanko_certvalidator import ValidationContext
from pyhanko_certvalidator.registry import SimpleCertificateStore
from .cert_utils import ensure_root_ca, ensure_user_signing_key, generate_keypair_and_cert


def _build_pyhanko_signer(priv_pem: str, cert_pem: str, passphrase: bytes,
                          chain_certs_pem: list[str] | None = None) -> signers.SimpleSigner:
    """Memuat Private Key & Certificate PEM dari memori ke objek SimpleSigner pyhanko.
    chain_certs_pem (mis. Root CA) ikut tertanam di rantai sertifikat PDF."""
    priv_obj = serialization.load_pem_private_key(
        priv_pem.encode('utf-8'),
        password=passphrase,
    )
    priv_der = priv_obj.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    signing_key = asn1_keys.PrivateKeyInfo.load(priv_der)

    _, _, cert_der = pem.unarmor(cert_pem.encode('utf-8'))
    signing_cert = asn1_x509.Certificate.load(cert_der)

    cert_registry = None
    if chain_certs_pem:
        chain = []
        for c in chain_certs_pem:
            if not c:
                continue
            _, _, der = pem.unarmor(c.encode('utf-8'))
            chain.append(asn1_x509.Certificate.load(der))
        if chain:
            cert_registry = SimpleCertificateStore.from_certs(chain)

    return signers.SimpleSigner(
        signing_cert=signing_cert,
        signing_key=signing_key,
        cert_registry=cert_registry,
    )


def embed_signature_to_pdf_bytes(pdf_bytes: bytes, priv_pem: str, cert_pem: str,
                                 passphrase: bytes, chain_certs_pem: list[str] | None = None) -> bytes:
    signer = _build_pyhanko_signer(priv_pem, cert_pem, passphrase, chain_certs_pem)
    writer = IncrementalPdfFileWriter(io.BytesIO(pdf_bytes), strict=False)
    fields.append_signature_field(writer, sig_field_spec=fields.SigFieldSpec('SynkOwnerSignature'))

    meta = signers.PdfSignatureMetadata(
        field_name='SynkOwnerSignature',
        reason='Digitally signed by file owner via SYNK',
    )
    out_buf = io.BytesIO()
    signers.sign_pdf(writer, meta, signer=signer, output=out_buf)
    return out_buf.getvalue()


def sign_uploaded_pdf_if_needed(user, passphrase: bytes, uploaded_file):
    """Helper 1-baris untuk dipanggil di vault/views.py saat user mengunggah file."""
    if not uploaded_file.name.lower().endswith('.pdf'):
        return uploaded_file

    key_obj = ensure_user_signing_key(user, passphrase)
    root = ensure_root_ca()
    raw_pdf = uploaded_file.read()
    try:
        signed_pdf = embed_signature_to_pdf_bytes(
            raw_pdf,
            key_obj.encrypted_private_key_pem,
            key_obj.certificate_pem,
            passphrase,
            chain_certs_pem=[root.certificate_pem],
        )
    except ValueError:
        # Key lama terenkripsi dengan passphrase berbeda (mis. dibuat saat
        # data_key belum tersedia). Buat ulang dengan passphrase saat ini.
        from .models import UserSigningKey
        UserSigningKey.objects.filter(user=user).delete()
        pub, enc_priv, cert = generate_keypair_and_cert(user.username, passphrase, root)
        key_obj = UserSigningKey.objects.create(
            user=user, public_key_pem=pub,
            encrypted_private_key_pem=enc_priv, certificate_pem=cert)
        signed_pdf = embed_signature_to_pdf_bytes(
            raw_pdf,
            key_obj.encrypted_private_key_pem,
            key_obj.certificate_pem,
            passphrase,
            chain_certs_pem=[root.certificate_pem],
        )
    return SimpleUploadedFile(
        uploaded_file.name,
        signed_pdf,
        content_type='application/pdf',
    )


def verify_pdf_signature(pdf_bytes: bytes, trusted_certs_pem: list[str]) -> dict:
    try:
        reader = PdfFileReader(io.BytesIO(pdf_bytes), strict=False)
    except Exception:
        return {
            'signed': False,
            'valid': False,
            'signer': None,
            'message': 'File tidak terbaca sebagai PDF valid.',
        }

    if not reader.embedded_signatures:
        return {
            'signed': False,
            'valid': False,
            'signer': None,
            'message': 'File PDF ini tidak memiliki tanda tangan digital tertanam.',
        }

    try:
        sig = reader.embedded_signatures[0]
        trust_roots = []
        for c in trusted_certs_pem:
            if c:
                _, _, cert_der = pem.unarmor(c.encode('utf-8'))
                trust_roots.append(asn1_x509.Certificate.load(cert_der))

        vc = ValidationContext(
            trust_roots=trust_roots,
            allow_fetching=False,
            revocation_mode='soft-fail',
        ) if trust_roots else None

        status = validation.validate_pdf_signature(sig, signer_validation_context=vc)
        is_valid = bool(status.intact and status.valid)

        return {
            'signed': True,
            'valid': is_valid,
            'signer': sig.signer_cert.subject.human_friendly,
            'message': (
                'Valid: Tanda tangan digital asli & isi dokumen PDF masih utuh.'
                if is_valid
                else 'Invalid / Tampered: Tanda tangan tidak terpercaya atau isi PDF telah diubah!'
            ),
        }
    except Exception as exc:
        return {
            'signed': True,
            'valid': False,
            'signer': None,
            'message': f'Gagal memverifikasi tanda tangan: {exc}',
        }