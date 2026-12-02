"""Relocate the frozen Kimi Store to Decode brick3 before the v7 B1 campaign."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat


SOURCE = Path('@@VOLUME_1@@@@ACCOUNT_SUFFIX@@/kimi-new/store-conversion-20261105-once/vllm/kimi-k2.6-sf-reference')
TARGET = Path('@@VOLUME_3@@@@ACCOUNT_SUFFIX@@/pd-1p1d-baselines/kimi-k2.6-sf-reference')
RECEIPT = TARGET.with_name(f'{TARGET.name}.v7-copy-receipt.json')
SCHEMA = 'v7-kimi-decode-store-copy'
PATH_SIZE_MTIME_SHA = '444abd063035bf3dcdf92844e716d7fac07a4e9550fc9c6ca1b49edfca36b2a8'
INDEX_SHA = '859fcbe7d013c533213a59737b9e837d59dc9980ce406f305ec89615b2bd88a5'
INDEXES = {f'rank_{rank}/tensor_index.json' for rank in range(8)}
SHARDS = {f'rank_{rank}/tensor.data_{part}' for rank in range(8) for part in range(8)}


def file_sha(path):
    with path.open('rb') as stream:
        return sha256_stream(stream).hexdigest()


def sha256_stream(stream, output=None):
    digest = sha256()
    while chunk := stream.read(4 << 20):
        digest.update(chunk)
        if output is not None:
            output.write(chunk)
    return digest


def inventory(root):
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError(f'linked or missing Kimi Store directory: {root}')
    device = root.stat().st_dev
    files = {}
    for child in root.rglob('*'):
        info = child.lstat()
        if info.st_dev != device or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError(f'unsupported Kimi Store entry: {child}')
        if stat.S_ISREG(info.st_mode):
            files[child.relative_to(root).as_posix()] = signature(info)
    return device, files


def signature(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def check_layout(root, files):
    rows = [(name, info[2], info[3]) for name, info in sorted(files.items())]
    digest = sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()
    if digest != PATH_SIZE_MTIME_SHA or not (INDEXES | SHARDS).issubset(files):
        raise ValueError(f'Kimi Store file names, sizes or mtimes differ: {root}')
    if any(file_sha(root / name) != INDEX_SHA for name in INDEXES):
        raise ValueError(f'Kimi Store rank index differs: {root}')


def fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, data):
    pending = path.with_suffix('.pending')
    with pending.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, sort_keys=True, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)
    fsync_dir(path.parent)


def verify_record(record):
    device, files = inventory(TARGET)
    check_layout(TARGET, files)
    entries = record['files']
    if (record['protocol'] != SCHEMA or record['source'] != str(SOURCE) or record['target'] != str(TARGET)
            or record['source_device'] == device or record['target_device'] != device
            or record['layout_sha256'] != PATH_SIZE_MTIME_SHA or record['rank_index_sha256'] != INDEX_SHA
            or record['total_bytes'] != sum(info[2] for info in files.values()) or set(entries) != set(files)
            or any(row['signature'] != files[name] or row['source_signature'][0] != record['source_device']
                   or row['source_signature'][2:4] != files[name][2:4]
                   or not re.fullmatch('[0-9a-f]{64}', row['sha256'])
                   for name, row in entries.items())):
        raise ValueError(f'Kimi Store receipt does not match the published artifact: {TARGET}')


def verify_receipt(expected_sha256=None):
    """Recheck every entry and eight rank indexes without reading the weight shards."""
    if RECEIPT.resolve(strict=True) != RECEIPT or not RECEIPT.is_file():
        raise ValueError(f'missing or linked Kimi Store receipt: {RECEIPT}')
    raw = RECEIPT.read_bytes()
    pin = sha256(raw).hexdigest()
    if expected_sha256 is not None and pin != expected_sha256:
        raise ValueError(f'Kimi Store receipt SHA-256 differs: {RECEIPT}')
    record = json.loads(raw)
    verify_record(record)
    return dict(path=str(TARGET), receipt=str(RECEIPT), sha256=pin, total_bytes=record['total_bytes'])


def copy_file(source, target, original, pending):
    target.parent.mkdir(parents=True, exist_ok=True)
    pending.unlink(missing_ok=True)
    with source.open('rb') as reader, pending.open('wb') as writer:
        if signature(os.fstat(reader.fileno())) != original:
            raise ValueError(f'Kimi Store source changed: {source}')
        checksum = sha256_stream(reader, writer).hexdigest()
        writer.flush()
        shutil.copystat(source, pending, follow_symlinks=False)
        os.fsync(writer.fileno())
        if signature(os.fstat(reader.fileno())) != original:
            raise ValueError(f'Kimi Store source changed while copying: {source}')
    if file_sha(pending) != checksum or signature(source.lstat()) != original:
        raise ValueError(f'Kimi Store copy verification failed: {source}')
    pending.replace(target)
    fsync_dir(target.parent)
    return dict(signature=signature(target.lstat()), source_signature=original, sha256=checksum)


def relocate():
    import fcntl

    if TARGET.parent.resolve(strict=True) != TARGET.parent or TARGET.is_symlink() or RECEIPT.is_symlink():
        raise ValueError(f'linked Kimi Store destination parent: {TARGET.parent}')
    stage = TARGET.with_name(f'.{TARGET.name}.v7-copy')
    stage.mkdir(mode=0o700, exist_ok=True)
    info = stage.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
        raise ValueError(f'Kimi Store staging directory is not private: {stage}')
    with (stage / 'lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # 两步发布遇中断时，从预先落盘的回执继续，已经验真的权重文件不重拷。
        ready = stage / 'receipt.json'
        if RECEIPT.exists():
            return verify_receipt()
        if TARGET.exists():
            record = json.loads(ready.read_bytes())
        else:
            source_device, files = inventory(SOURCE)
            check_layout(SOURCE, files)
            if source_device == TARGET.parent.stat().st_dev:
                raise ValueError('Kimi Store source and destination resolve to the same device')
            artifact, journal = stage / 'artifact', stage / 'verified-files.json'
            artifact.mkdir(exist_ok=True)
            _, copied = inventory(artifact)
            records = json.loads(journal.read_bytes()) if journal.exists() else {}
            if set(copied) - set(files) or set(records) - set(files):
                raise ValueError(f'unexpected files in Kimi Store staging: {artifact}')
            keep = {name: row for name, row in records.items() if copied.get(name) == row['signature']
                    and files[name] == row['source_signature']}
            remaining = sum(info[2] for name, info in files.items() if name not in keep)
            if shutil.disk_usage(stage).free < remaining:
                raise ValueError(f'not enough space at {TARGET.parent} for {remaining} Kimi Store bytes')
            for name in sorted(files.keys() - keep.keys()):
                keep[name] = copy_file(SOURCE / name, artifact / name, files[name], stage / 'fragment.pending')
                write_json(journal, keep)
            device, staged = inventory(artifact)
            check_layout(artifact, staged)
            if inventory(SOURCE) != (source_device, files) or staged != {n: row['signature'] for n, row in keep.items()}:
                raise ValueError('Kimi Store source or staging changed before publication')
            record = dict(protocol=SCHEMA, source=str(SOURCE), target=str(TARGET), source_device=source_device,
                          target_device=device, layout_sha256=PATH_SIZE_MTIME_SHA, rank_index_sha256=INDEX_SHA,
                          total_bytes=sum(info[2] for info in files.values()), files=keep)
            write_json(ready, record)
            artifact.rename(TARGET)
            fsync_dir(stage)
            fsync_dir(TARGET.parent)
        verify_record(record)
        write_json(RECEIPT, record)
        return verify_receipt()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--start', action='store_true', help='explicitly start or resume the local copy')
    mode.add_argument('--verify', action='store_true', help='only verify the published receipt')
    parser.add_argument('--receipt-sha256')
    args = parser.parse_args()
    if socket.gethostname().split('.')[0] not in {'@@D_HOST@@', '@@D_HOST@@'}:
        parser.error('run this helper locally on Decode @@D_HOST@@')
    if args.start and args.receipt_sha256:
        parser.error('--receipt-sha256 requires --verify')
    print(json.dumps(relocate() if args.start else verify_receipt(args.receipt_sha256)))


if __name__ == '__main__':
    main()
