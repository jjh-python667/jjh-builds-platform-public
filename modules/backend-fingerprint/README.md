# Backend fingerprint

Compute the Studio backend identity from a checkout. The identity combines its short Git commit with a SHA-256 digest prefix over the ordered relative paths and raw bytes selected by the platform's backend source rules. LF and CRLF bytes contribute different identities.

Use Python 3.11 or later and pass a trusted checkout root explicitly. Git supplies the commit prefix when available.

```sh
python backend_fingerprint.py /path/to/checkout
python -B -m unittest -v
```

The digest identifies the selected source bytes. The caller verifies the scheduled process root and Git cleanliness separately. A sanitized GitHub export has different bytes from the host deployment and yields its own fingerprint.
