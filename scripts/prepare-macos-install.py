#!/usr/bin/env python3
"""Prepare a fresh macOS Data seed and signed root windows for sheng packaging."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

DEVICE = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get('UNIXNU_ROOT') or
            (DEVICE / tomllib.loads((DEVICE / 'board.toml').read_text())['package']['unixnu'])).resolve()
sys.path.insert(0, str(ROOT / 'scripts'))
from unixnu.cli import parser as cli_parser, prepare
from unixnu.config import Context
from unixnu.ipsw import Ipsw
from unixnu.userdata import disk_blocks, image_size
import re


def explicit_data_gib():
    """Return an explicit fresh-container size, or None to use board.toml."""
    raw = os.environ.get('UNIXNU_DATA_GIB', '').strip()
    if not raw:
        return None
    if not raw.isdigit() or not 3 <= int(raw) <= 1024:
        raise SystemExit(f'UNIXNU_DATA_GIB must be an integer in 3..1024 GiB, got {raw!r}')
    return int(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reuse-policies', action='store_true', help='use the selected profile\'s signed root headers and public key')
    args = parser.parse_args()
    subprocess.run([sys.executable, str(DEVICE / 'scripts/extract-files.py'),
                    '--device', str(DEVICE)], check=True)
    subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] /
                                      'drivers/Ath12kWifi/tools/fetch-sources.py')], check=True)
    ctx = Context(cli_parser().parse_args(['build', 'kernel', '-D', str(Path(__file__).resolve().parents[1]),
                                      '--os', 'macos-27']))
    prepare(ctx, ['kernel'])
    source = Ipsw(ctx)
    runtime = ctx.work / 'runtime'
    runtime.mkdir(parents=True, exist_ok=True)
    seed = Path(ctx.args.data_ramdisk).expanduser().resolve() if ctx.args.data_ramdisk else runtime / 'data.dbr'
    if ctx.args.data_ramdisk and not seed.is_file():
        raise SystemExit(f'Preserved Data seed not found: {seed}')
    requested_gib = explicit_data_gib()
    if requested_gib is not None and seed.exists():
        raise SystemExit(f'Fresh Data size {requested_gib} GiB was explicitly requested, '
                         f'but a seed already exists at {seed}; refusing to reuse or resize it')
    if not seed.exists():
        data_gib = requested_gib if requested_gib is not None else int(ctx.board['payload']['runtime']['data_gib'])
        password = os.environ.get('UNIXNU_LAB_PASSWORD', '')
        if not password or '\0' in password:
            raise SystemExit('Set UNIXNU_LAB_PASSWORD to create the macOS administrator account')
        generated = subprocess.run(['sudo', sys.executable, str(ROOT / 'scripts/make-macos-data-seed.py'),
                                    str(source.disk_image('OS')), str(seed), '--gib', str(data_gib),
                                    '--skip-setup', '--user-stdin', '--auto-login'],
                                   input=json.dumps({'name': 'unixnu', 'password': password}).encode(),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True)
        report_text = generated.stdout.decode('utf-8', errors='replace')
        print(report_text, end='' if report_text.endswith('\n') else '\n', flush=True)
        sizes = re.findall(r'"gib"\s*:\s*(\d+)', report_text)
        if not sizes or str(data_gib) not in sizes:
            raise SystemExit(f'Data seed generation did not report the requested {data_gib} GiB; saw {sizes!r}')
        print(f'Verified seed generator report: gib={data_gib}', flush=True)
        subprocess.run(['sudo', 'chown', str(os.getuid()), str(seed)], check=True)
    policies = ctx.work / 'policies'
    shipped_policies = ctx.device / 'scripts/policies' / ctx.work.parent.name
    if args.reuse_policies:
        def has_policy_files(base):
            return all((base / window['name'] / name).is_file()
                       for window in ctx.board['userdata']['windows']
                       for name in ('manifest.header.bin', 'trusted-key.bin', 'verification.json'))
        if not has_policy_files(policies) and not has_policy_files(shipped_policies):
            raise SystemExit('Import the selected boot image policies with scripts/import-root-policies.py before reusing them')
        print('Reusing the selected profile signed root policy inputs.')
        return
    policies.mkdir(parents=True, exist_ok=True)
    for window in ctx.board['userdata']['windows']:
        name = window['name']
        image = source.disk_image(window['component'])
        raw = runtime / f'{name}.raw'
        size = image_size(image)
        try:
            with raw.open('wb') as output:
                for block in disk_blocks(image, size):
                    output.write(block)
            volume = ctx.board['root'][name.lower() + '_volume_uuid']
            subprocess.run([sys.executable, str(ROOT / 'scripts/make-root-policies.py'),
                            '--tree', str(ctx.tree), '--output', str(policies),
                            '--window', f'{name}={raw}:{volume}'], check=True)
        finally:
            raw.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
