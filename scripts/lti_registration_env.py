"""Print tool_conf.json as a one-line LTI_REGISTRATION_JSON value.

Set the output as the LTI_REGISTRATION_JSON environment variable on the
server so deployment ids can be added later without redeploying.

Start from src/vital/tool_conf.example.json: copy it to tool_conf.json
(gitignored) and fill in your platform's client id and deployment ids.

Usage:
    python scripts/lti_registration_env.py
    python scripts/lti_registration_env.py --add-deployment 12345:abcdef
"""

import argparse
import json
import sys
from pathlib import Path

DEFAULT_CONF = Path(__file__).resolve().parent.parent / 'src' / 'vital' / 'tool_conf.json'

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('conf', nargs='?', default=str(DEFAULT_CONF), help='tool_conf.json path')
parser.add_argument('--add-deployment', metavar='ID',
                    help='add this deployment id to every registration block first')
parser.add_argument('--client-id', metavar='ID',
                    help='with --add-deployment: only blocks for this client_id')


def main(conf: str, add_deployment: str | None, client_id: str | None) -> None:
    registrations = json.loads(Path(conf).read_text())
    for blocks in registrations.values():
        for block in blocks if isinstance(blocks, list) else [blocks]:
            # Key files are unused in env-var mode: the tool signs with
            # LTI_PRIVATE_KEY_PEM instead.
            block.pop('private_key_file', None)
            block.pop('public_key_file', None)
            if not add_deployment:
                continue
            if client_id and block.get('client_id') != client_id:
                continue
            ids = block.setdefault('deployment_ids', [])
            if add_deployment not in ids:
                ids.append(add_deployment)

    summary = {
        iss: [b.get('client_id') for b in (blocks if isinstance(blocks, list) else [blocks])]
        for iss, blocks in registrations.items()
    }
    print(f'# issuers -> client_ids: {summary}', file=sys.stderr)
    print(json.dumps(registrations, separators=(',', ':')))


if __name__ == '__main__':
    args = parser.parse_args()
    main(conf=args.conf, add_deployment=args.add_deployment, client_id=args.client_id)
