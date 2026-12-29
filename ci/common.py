"""Build and verify a runtime image. Callers own the publication policy."""
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
OFFICIAL = 'wordpress:php8.5-apache'
IMAGE = 'ghcr.io/jbeckman1974/lostsurveyor-wordpress'
CANDIDATE = 'lostsurveyor-ci:verified'
REPORT_PATH = '/usr/local/share/lostsurveyor-image/verification.json'
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
REVISION = re.compile(r'[0-9a-f]{40}')
PLATFORM = '--platform=linux/amd64'
BASE_LABEL = 'net.lostsurveyor.image.base'
INPUT_LABEL = 'net.lostsurveyor.image.inputs'
REV_LABEL = 'org.opencontainers.image.revision'


def docker(*args, timeout=900, binary=False):
    # Never stream registry diagnostics, credentials or the Docker environment.
    limit = (2 if binary else 8) * 1024 * 1024
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(['docker', *args], cwd=ROOT, timeout=timeout,
                                stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.DEVNULL if binary else subprocess.STDOUT)
        if output.tell() > limit:
            raise RuntimeError('Unexpectedly large Docker response')
        output.seek(0)
        raw = output.read()
    if result.returncode:
        detail = ''
        if args[0] == 'build':
            detail = ':\n' + raw[-5000:].decode(errors='replace')
        raise RuntimeError('Docker ' + args[0] + ' failed' + detail)
    return raw if binary else raw.decode()


def inspect(ref):
    image, = json.loads(docker('image', 'inspect', ref, timeout=30))
    if (image.get('Architecture') != 'amd64' or image.get('Os') != 'linux'
            or not DIGEST.fullmatch(image['Id'])):
        raise ValueError('Unexpected image identity or platform')
    return image


def validate(data):
    if not isinstance(data, dict) or set(data) != {
        'php', 'apache', 'vips', 'packages', 'codecs', 'q80_tiles', 'http_php'
    }:
        raise ValueError('Invalid verification report fields')
    if (not isinstance(data['php'], str) or
        not re.fullmatch(r'8\.5\.\d+', data['php']) or
        not isinstance(data['vips'], str) or
        not re.fullmatch(r'vips-8\.\d+\.\d+', data['vips']) or
        not isinstance(data['apache'], str) or
        'Apache/2.4.' not in data['apache'] or
        not isinstance(data['packages'], str) or
        not 1 <= len(data['packages']) <= 1024 * 1024 or
        not re.search(r'^libvips-tools\t\S+$', data['packages'], re.M) or
        data['codecs'] != ['PNG', 'JPEG', 'TIFF', 'JPEG2000', 'WebP'] or
        type(data['q80_tiles']) is not int or data['q80_tiles'] != 17 or
        data['http_php'] is not True):
        raise ValueError('Image compatibility/self-test requirements not met')
    return data


def read_report(image_id):
    # Neither the old registry image nor its /bin/cat gets to execute. Read one
    # bounded regular file in memory, never extract a registry archive to disk.
    cid = docker('create', '--pull=never', '--network=none', '--read-only',
                 '--cap-drop=ALL', '--security-opt=no-new-privileges',
                 '--entrypoint=/bin/cat', image_id, REPORT_PATH, timeout=30).strip()
    if not re.fullmatch(r'[0-9a-f]{64}', cid):
        raise ValueError('Invalid stopped container ID')
    try:
        raw = docker('cp', cid + ':' + REPORT_PATH, '-', binary=True, timeout=30)
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
            member, = archive.getmembers()
            if (member.name != 'verification.json' or not member.isfile()
                    or member.size > 2 * 1024 * 1024):
                raise ValueError('Invalid report archive')
            return validate(json.load(archive.extractfile(member)))
    finally:
        docker('rm', '--volumes', cid, timeout=30)


def signature(base, inputs, report):
    if not DIGEST.fullmatch(base) or not re.fullmatch(r'[0-9a-f]{64}', inputs):
        raise ValueError('Invalid source identity')
    validate(report)
    return hashlib.sha256(json.dumps({
        'base': base, 'inputs': inputs, 'report': report
    }, sort_keys=True).encode()).hexdigest()


def inputs_sha():
    return hashlib.sha256(b'\0'.join(
        (ROOT / p).read_bytes() for p in ['Dockerfile', 'verify.sh', '.dockerignore']
    )).hexdigest()


def pull(ref):
    response = docker('pull', PLATFORM, ref)
    digests = set(re.findall(r'^Digest: (sha256:[0-9a-f]{64})\s*$', response, re.M))
    if len(digests) != 1:
        raise ValueError('Missing or ambiguous registry digest')
    digest = digests.pop()
    image = inspect(ref)
    repo = ref.rsplit(':', 1)[0]
    aliases = {repo, 'docker.io/library/wordpress'} if ref == OFFICIAL else {repo}
    recorded = {d for s in image.get('RepoDigests', []) for name, sep, d
                in [s.partition('@')] if sep and name in aliases}
    if digest not in recorded or (ref == OFFICIAL and recorded != {digest}):
        raise ValueError('Pulled digest disagrees with local image')
    return digest, image


def fingerprint(image):
    labels = image['Config']['Labels']
    return signature(labels[BASE_LABEL], labels[INPUT_LABEL], read_report(image['Id']))


def verify_identity(image, data):
    labels = image['Config']['Labels']
    if (image['Id'] != data['candidate_id'] or
            labels[BASE_LABEL] != data['base_digest'] or
            labels[INPUT_LABEL] != data['inputs_sha'] or
            labels[REV_LABEL] != data['revision'] or
            signature(data['base_digest'], data['inputs_sha'], data['verification'])
            != data['fingerprint'] or read_report(image['Id']) != data['verification']):
        raise ValueError('Verified candidate identity changed')


def build(revision):
    if not REVISION.fullmatch(revision):
        raise ValueError('Invalid source revision')
    digest, base = pull(OFFICIAL)
    inputs = inputs_sha()
    built = docker('build', PLATFORM, '--pull', '--no-cache', '--progress=plain',
                   '--build-arg=BASE_DIGEST=' + digest,
                   '--build-arg=INPUTS_SHA=' + inputs,
                   '--build-arg=SOURCE_REVISION=' + revision,
                   '--tag=' + CANDIDATE, '.', timeout=1800)
    # Refuse a tag rotation between pull and BuildKit resolution.
    actual = set(re.findall(r'FROM (?:docker.io/library/)?wordpress:php8\.5-apache@'
                            r'(sha256:[0-9a-f]{64})', built))
    if actual != {digest}:
        raise ValueError('Actual build base differs from recorded official base')
    image = inspect(CANDIDATE)
    labels = image['Config']['Labels']
    if (labels[BASE_LABEL], labels[INPUT_LABEL], labels[REV_LABEL]) != (digest, inputs, revision):
        raise ValueError('Build identity mismatch')
    report = read_report(image['Id'])
    print('Verified PHP/Apache, five codecs and 17 Q80 WebP DZI tiles.', flush=True)
    return {'status': 'verified', 'candidate_id': image['Id'],
            'base_digest': digest, 'base_image_id': base['Id'], 'inputs_sha': inputs,
            'revision': revision, 'verification': report,
            'fingerprint': signature(digest, inputs, report)}


def push_checked(ref, data, expected=None):
    docker('tag', data['candidate_id'], ref)
    response = docker('push', ref)
    digests = set(re.findall(r'digest: (sha256:[0-9a-f]{64})\b', response))
    if len(digests) != 1:
        raise RuntimeError('Uncertain push result; reconcile registry before retrying')
    digest = digests.pop()
    pulled, image = pull(ref)
    if pulled != digest or (expected is not None and digest != expected):
        raise ValueError('Registry digest mismatch')
    verify_identity(image, data)
    return digest


def reconcile(data, repository, save, recovery=None):
    """Never bootstrap a missing baseline. No recovery name means read-only."""
    if data['status'] != 'verified' or data['inputs_sha'] != inputs_sha():
        raise ValueError('Expected verified build of this recipe')
    verify_identity(inspect(CANDIDATE), data)
    latest = repository + ':latest'
    previous, old = pull(latest)
    data.update(image=latest, previous_digest=previous, previous_image_id=old['Id'])
    if fingerprint(old) == data['fingerprint']:
        data['status'] = 'unchanged'
    elif recovery is None:
        data['status'] = 'would-publish'
    else:
        if not re.fullmatch(r'build-[a-zA-Z0-9-]{1,120}', recovery):
            raise ValueError('Invalid recovery tag')
        unique = repository + ':' + recovery
        data.update(status='pushing-recovery', recovery_tag=unique)
        save(data)
        digest = push_checked(unique, data)
        data.update(status='recovery-verified', recovery_digest=digest)
        save(data)
        # Recheck even after the potentially slow layer upload. The registry
        # has no atomic compare-and-swap: operate with exactly one writer.
        if pull(latest)[0] != previous:
            raise RuntimeError('Registry baseline changed during publication')
        data['status'] = 'promoting'
        save(data)
        confirmed = push_checked(latest, data, expected=digest)
        data.update(status='published', registry_digest=confirmed)
    save(data)
    print(data['status'], latest, flush=True)
