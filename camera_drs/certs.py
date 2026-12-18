"""Local self-signed TLS certificate helper for Android HTTPS testing."""

import datetime
import ipaddress
import os
import socket
import ssl
from typing import List, Tuple

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

CERTS_DIR = os.path.join(os.path.dirname(__file__), "certs")
DEFAULT_CERT_PATH = os.path.join(CERTS_DIR, "cert.pem")
DEFAULT_KEY_PATH = os.path.join(CERTS_DIR, "key.pem")


def get_local_ipv4_addresses() -> List[str]:
    """Discover local IPv4 addresses for SAN entries."""
    ips = {"127.0.0.1"}
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("169.254."):
                ips.add(ip)
    except Exception:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
    except Exception:
        pass
    return sorted(ips)


def ensure_local_tls_cert(
    cert_path: str = DEFAULT_CERT_PATH, key_path: str = DEFAULT_KEY_PATH
) -> Tuple[str, str]:
    """Generate a local SAN certificate inside camera_drs/certs if missing."""
    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        return cert_path, key_path

    os.makedirs(os.path.dirname(cert_path), exist_ok=True)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "IN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CricScorer Camera DRS"),
            x509.NameAttribute(NameOID.COMMON_NAME, "CricScorer Local HTTPS"),
        ]
    )

    san_entries = [x509.DNSName("localhost")]
    for ip_str in get_local_ipv4_addresses():
        san_entries.append(x509.IPAddress(ipaddress.ip_address(ip_str)))

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(private_key, hashes.SHA256())
    )

    with open(key_path, "wb") as kf:
        kf.write(
            private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
    with open(cert_path, "wb") as cf:
        cf.write(cert.public_bytes(serialization.Encoding.PEM))

    return cert_path, key_path


def serve_local_https(wsgi_app, host: str, port: int, cert_path: str, key_path: str) -> None:
    """Serve WSGI over HTTPS with per-thread TLS handshake so stalled browser sockets never freeze accept()."""
    from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler

    tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)

    class NonBlockingHandshakeHTTPHandler(WSGIRequestHandler):
        protocol_version = "HTTP/1.1"

    class PerThreadTLSWSGIServer(ThreadedWSGIServer):
        daemon_threads = True

        def finish_request(self, request, client_address):
            try:
                request.settimeout(10.0)
                tls_sock = tls_ctx.wrap_socket(request, server_side=True)
                tls_sock.settimeout(None)
            except (ssl.SSLError, TimeoutError, OSError):
                try:
                    request.close()
                except OSError:
                    pass
                return
            try:
                super().finish_request(tls_sock, client_address)
            finally:
                try:
                    tls_sock.close()
                except OSError:
                    pass

    server = PerThreadTLSWSGIServer(host, port, wsgi_app, handler=NonBlockingHandshakeHTTPHandler)
    ips = get_local_ipv4_addresses()
    print(f" * Running on https://127.0.0.1:{port}")
    for ip in ips:
        if ip != "127.0.0.1":
            print(f" * Running on https://{ip}:{port}")
    server.serve_forever()
