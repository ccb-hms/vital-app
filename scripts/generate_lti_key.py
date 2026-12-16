"""Generate the tool's LTI signing key as a paste-ready env var value.

Many hosting panels (Posit Connect's Vars tab among them) take one-line
values, so the PEM is printed with escaped newlines - lti_routes.private_key_pem() restores them.

Usage:
    python scripts/generate_lti_key.py            # print LTI_PRIVATE_KEY_PEM value
    python scripts/generate_lti_key.py --save-pem tool_private_key.pem
"""

import argparse
import sys
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--save-pem', metavar='PATH',
                    help='also write the real multi-line PEM here (keep it out of git)')


def main(save_pem: str | None) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode('utf-8')

    if save_pem:
        with open(save_pem, 'w', encoding='utf-8') as f:
            f.write(pem)
        print(f'# wrote {save_pem} (do not commit)', file=sys.stderr)

    print(f'# LTI_KID suggestion: vital-{uuid.uuid4().hex[:8]}', file=sys.stderr)
    print('# Paste the line below as LTI_PRIVATE_KEY_PEM:', file=sys.stderr)
    print(pem.strip().replace('\n', '\\n'))


if __name__ == '__main__':
    main(save_pem=parser.parse_args().save_pem)
