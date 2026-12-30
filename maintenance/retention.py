#!/usr/bin/env python3
"""Preview WordPress runtime cleanup. Deletion needs an explicit activation date."""
import argparse
import base64
import collections
import dataclasses
import datetime as dt
import fcntl
import hashlib
import http.client
import json
from pathlib import Path
import re
import signal
import sys
import time
import urllib.parse

OWNER = 'jbeckman1974'
PACKAGE = 'lostsurveyor-wordpress'
REPO = OWNER + '/' + PACKAGE
API = '/users/' + OWNER + '/packages/container/' + PACKAGE + '/versions'
REGISTRY = '/v2/' + REPO
STATE = Path('/state')
AUTH = Path('/run/registry/config.json')
SHA = re.compile(r'sha256:[0-9a-f]{64}')
BUILD = re.compile(r'build-(?:[0-9]+-[0-9]+|[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32})')
TAG = re.compile(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}')
KEEP = 5
MIN_AGE = dt.timedelta(days=30)
BATCH = 5
INDEX = ('application/vnd.oci.image.index.v1+json',
         'application/vnd.docker.distribution.manifest.list.v2+json')
IMAGE = ('application/vnd.oci.image.manifest.v1+json',
         'application/vnd.docker.distribution.manifest.v2+json')


class Refused(Exception):
    """Only constant messages and nonsecret status codes may be displayed."""


def require(ok, reason):
    if not ok:
        raise Refused(reason)


def timestamp(value):
    t = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(t.tzinfo is not None, 'Missing timestamp timezone')
    return t


@dataclasses.dataclass(frozen=True)
class Version:
    id: int
    digest: str
    tags: tuple
    created: dt.datetime
    updated: dt.datetime

    @classmethod
    def parse(cls, obj):
        vid, digest = obj['id'], obj['name']
        tags = obj['metadata']['container']['tags']
        require(type(vid) is int and vid > 0 and SHA.fullmatch(digest), 'Invalid package version')
        require(obj['metadata']['package_type'] == 'container' and isinstance(tags, list)
                and all(TAG.fullmatch(tag) for tag in tags), 'Invalid package metadata')
        return cls(vid, digest, tuple(sorted(tags)), timestamp(obj['created_at']),
                   timestamp(obj['updated_at']))


def request(host, path, headers, delete=False):
    # HTTPSConnection neither follows redirects nor forwards auth to a proxy.
    conn = http.client.HTTPSConnection(host, timeout=18)
    try:
        conn.request('DELETE' if delete else 'GET', path,
                     headers={'User-Agent': 'LostSurveyor-GHCR-retention', **headers})
        resp = conn.getresponse()
        require(resp.status == (204 if delete else 200),
                f'{host} {"delete" if delete else "read"} returned HTTP {resp.status}')
        body = resp.read(4 * 1024 * 1024 + 1)
        require(len(body) <= 4 * 1024 * 1024, 'Oversized registry response')
        return body, resp.headers
    finally:
        conn.close()


class GitHub:
    """Consume the existing read-only Docker login only at the GitHub API."""

    def __init__(self, config):
        auth = json.loads(config.read_bytes())['auths']['ghcr.io']['auth']
        user, token = base64.b64decode(auth, validate=True).decode().split(':', 1)
        require(user == OWNER and token and not any(c.isspace() for c in token),
                'Expected the runtime package owner')
        self.headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json'}
        body, headers = request('api.github.com', '/user', self.headers)
        scopes = {s.strip() for s in headers.get('X-OAuth-Scopes', '').split(',')}
        require(json.loads(body)['login'] == OWNER and 'delete:packages' in scopes and
                scopes.intersection({'write:packages', 'read:packages'}), 'Missing package permissions')

    def inventory(self):
        versions, ids, tags = {}, set(), set()
        for page in range(1, 21):
            body, headers = request('api.github.com', API + f'?per_page=100&page={page}', self.headers)
            data = json.loads(body)
            require(isinstance(data, list), 'Invalid page')
            for row in data:
                v = Version.parse(row)
                require(v.id not in ids and v.digest not in versions and tags.isdisjoint(v.tags)
                        and len(v.tags) == len(set(v.tags)), 'Duplicate or changing package version')
                versions[v.digest] = v
                ids.add(v.id)
                tags.update(v.tags)
            if 'rel="next"' not in headers.get('Link', '') and len(data) < 100:
                require('latest' in tags, 'Missing latest')
                return versions
        raise Refused('Incomplete package pagination')

    def delete_version(self, version):
        require(type(version.id) is int and version.id > 0, 'Invalid package version ID')
        request('api.github.com', API + '/' + str(version.id), self.headers, delete=True)


class Registry:
    """Use an independent, anonymous pull token for the public runtime."""

    def __init__(self):
        query = urllib.parse.urlencode({'service': 'ghcr.io', 'scope': 'repository:' + REPO + ':pull'})
        raw, _ = request('ghcr.io', '/token?' + query, {})
        self.headers = {'Authorization': 'Bearer ' + json.loads(raw)['token']}

    def tags(self):
        raw, headers = request('ghcr.io', REGISTRY + '/tags/list?n=2000', self.headers)
        obj = json.loads(raw)
        require(obj['name'] == REPO and not headers.get('Link') and
                isinstance(obj['tags'], list), 'Incomplete registry tag inventory')
        return set(obj['tags'])

    def manifest(self, ref):
        require(SHA.fullmatch(ref) or TAG.fullmatch(ref), 'Invalid manifest reference')
        raw, headers = request('ghcr.io', REGISTRY + '/manifests/' + ref,
                               {**self.headers, 'Accept': ', '.join(INDEX + IMAGE)})
        digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
        require(digest == headers.get('Docker-Content-Digest') and
                (not SHA.fullmatch(ref) or ref == digest), 'Registry digest mismatch')
        return digest, json.loads(raw)


def references(manifest):
    kind = manifest.get('mediaType')
    require(manifest.get('schemaVersion') == 2 and kind in INDEX + IMAGE,
            'Unsupported manifest format')
    refs = set()
    if kind in INDEX:
        require(manifest['manifests'], 'Empty image index')
        refs.update(m['digest'] for m in manifest['manifests'])
    else:
        require('manifests' not in manifest and 'config' in manifest and 'layers' in manifest,
                'Malformed image manifest')
    require('subject' not in manifest, 'Review subject-linked artifacts before cleanup')
    require(all(SHA.fullmatch(d) for d in refs), 'Invalid referenced digest')
    return refs


def latest(versions):
    heads = [v.digest for v in versions.values() if 'latest' in v.tags]
    require(len(heads) == 1, 'Missing or ambiguous latest')
    return heads[0]


def cross_check(registry, versions):
    require(registry.tags() == {t for v in versions.values() for t in v.tags},
            'GitHub and GHCR tags disagree')
    require(registry.manifest('latest')[0] == latest(versions), 'Latest moved')


def read_graph(registry, versions):
    cross_check(registry, versions)
    graph = {}
    for v in versions.values():
        for tag in v.tags:
            require(registry.manifest(tag)[0] == v.digest, 'Tag disagrees with package inventory')
        digest, manifest = registry.manifest(v.digest)
        require(digest == v.digest, 'Manifest mismatch')
        graph[digest] = references(manifest)
        require(graph[digest].issubset(versions), 'Referenced manifest absent from inventory')
    return graph


def plan(versions, graph, protected, now):
    """Return groups of eligible release heads and strictly private leaf manifests."""
    current = latest(versions)
    require(set(graph) == set(versions) and all(set(kids) <= graph.keys() for kids in graph.values()),
            'Incomplete reference graph')
    require(protected and protected <= set(versions), 'Missing protected recovery image')
    inbound = collections.defaultdict(set)
    for parent, children in graph.items():
        for child in children:
            inbound[child].add(parent)
    roots = sorted((v for v in versions.values() if v.digest != current
                    and v.digest not in inbound and any(BUILD.fullmatch(t) for t in v.tags)),
                   key=lambda v: (v.created, v.id), reverse=True)
    keep = protected | {current} | {v.digest for v in roots[:KEEP]}
    cutoff = now - MIN_AGE

    def old(v):
        return max(v.created, v.updated) < cutoff and v.digest not in keep

    result = []
    for v in reversed(roots[KEEP:]):
        if not old(v) or len(v.tags) != 1:
            continue
        children = [versions[d] for d in sorted(graph[v.digest])
                    if inbound[d] == {v.digest} and not graph[d]
                    and not versions[d].tags and old(versions[d])]
        result.append([v] + children)
        if len(result) == BATCH:
            break
    return result


def report_state(state, now):
    require(not (state / 'pending.json').exists(), 'Publisher has an unresolved push')
    data = json.loads((state / 'last-run.json').read_bytes())
    require(data['mode'] == 'publish' and data['image'] == 'ghcr.io/' + REPO + ':latest'
            and data['status'] in ('published', 'unchanged'), 'Publisher has no successful baseline')
    finished = dt.datetime.strptime(data['finished'], '%Y%m%dT%H%M%SZ').replace(tzinfo=dt.timezone.utc)
    require(dt.timedelta(0) <= now - finished < dt.timedelta(hours=30), 'Stale build report')
    return data


def validate_state(data, versions):
    previous = data['previous_digest']
    expected = previous
    if data['status'] == 'published':
        expected = data['registry_digest']
        require(expected == data['recovery_digest'], 'Unverified release')
    require(latest(versions) == expected and previous in versions, 'Publication baseline changed')
    return previous


def refresh(client, registry, expected):
    current = client.inventory()
    require(current == expected, 'Package inventory changed during pruning')
    cross_check(registry, current)


def after_delete(client, registry, expected, removed, children):
    # An index removal can also retire some of its private leaves. Allow only
    # that exact subset. Poll for eventual consistency without repeating DELETE.
    for delay in (1, 2, 4, 8):
        time.sleep(delay)
        seen = client.inventory()
        missing = expected.keys() - seen.keys()
        require(missing <= {removed.digest} | children and
                all(expected.get(d) == v for d, v in seen.items()),
                'Unexpected inventory change after deleting version')
        if removed.digest not in missing:
            continue
        if registry.tags() != {t for v in seen.values() for t in v.tags}:
            continue
        cross_check(registry, seen)
        return seen
    raise Refused('Deletion not confirmed. Check the registry before retrying')


def execute(client, registry, versions, groups):
    expected = versions.copy()
    for group in groups:
        children = {c.digest for c in group[1:]}
        for v in group:
            if v.digest not in expected:
                continue
            refresh(client, registry, expected)
            if v.tags:
                require(len(v.tags) == 1 and BUILD.fullmatch(v.tags[0]) and
                        registry.manifest(v.tags[0])[0] == v.digest, 'Recovery tag moved')
            print('Deleting runtime version', v.id, v.digest, ','.join(v.tags) or 'leaf', flush=True)
            client.delete_version(v)
            expected = after_delete(client, registry, expected, v, children)
    read_graph(registry, expected)
    return expected


def clean(client, registry, data, protected, now, apply):
    versions = client.inventory()
    previous = validate_state(data, versions)
    graph = read_graph(registry, versions)
    groups = plan(versions, graph, protected | {previous}, now)
    print('Mode', 'apply' if apply else 'preview', 'versions', len(versions),
          'tagged', sum(bool(v.tags) for v in versions.values()), 'latest', latest(versions))
    print('Prior releases kept at minimum', KEEP, 'minimum age in days', MIN_AGE.days)
    for group in groups:
        v = group[0]
        print('Candidate', v.tags[0], v.digest, v.created.date(),
              'exclusive untagged children', len(group) - 1)
    count = sum(map(len, groups))
    print('Plan', len(groups), 'releases,', count, 'package versions including children', flush=True)
    if apply and groups:
        after = execute(client, registry, versions, groups)
        print('Verified', len(after), 'remaining versions, latest', latest(after))
    else:
        refresh(client, registry, versions)
        print('No deletions made')


def active(when, now):
    return when is not None and now >= timestamp(when)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--protect', action='append', required=True, help='Additional deployed or fallback digest')
    parser.add_argument('--apply-after', help='Enable deletion from this ISO timestamp with UTC offset')
    args = parser.parse_args()
    require(all(SHA.fullmatch(d) for d in args.protect), 'Invalid protection digest')
    signal.alarm(900)
    with (STATE / 'run.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = dt.datetime.now(dt.timezone.utc)
        data = report_state(STATE, now)
        clean(GitHub(AUTH), Registry(), data, set(args.protect), now, active(args.apply_after, now))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('Cleanup stopped:', str(exc) if isinstance(exc, Refused) else type(exc).__name__,
              file=sys.stderr)
        sys.exit(1)
