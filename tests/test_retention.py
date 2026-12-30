import contextlib
import dataclasses
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from maintenance import retention as r


NOW = dt.datetime(2026, 6, 1, 12, tzinfo=dt.timezone.utc)


def sha(i):
    return f'sha256:{i:064x}'


def version(i, *tags, age=60):
    created = NOW - dt.timedelta(days=age)
    return r.Version(i, sha(i), tuple(sorted(tags)), created, created)


def fixtures():
    history = [version(i, f'build-{i}-1', age=100-i) for i in range(1, 9)]
    history.append(version(9, 'build-9-1', 'latest', age=1))
    return {v.digest: v for v in history}


def report():
    return dict(status='unchanged', mode='publish', image='ghcr.io/' + r.REPO + ':latest',
                previous_digest=sha(9), finished='20260601T040000Z')


class Rules(unittest.TestCase):
    def setUp(self):
        self.versions = fixtures()
        self.edges = {digest: set() for digest in self.versions}

    def add(self, v):
        self.versions[v.digest] = v
        self.edges[v.digest] = set()

    def groups(self, protect=None):
        groups = r.plan(self.versions, self.edges, protect or {sha(9)}, NOW)
        return [[v.id for v in group] for group in groups]

    def test_five_previous_in_addition_to_latest(self):
        self.assertEqual(self.groups(), [[1],[2],[3]])
        for i in [1, 2, 3]:
            del self.versions[sha(i)], self.edges[sha(i)]
        self.assertEqual(self.groups(), [])

    def test_rolling_tag_and_additional_protected_release(self):
        self.add(version(9, 'latest', age=120))
        self.assertEqual(self.groups({sha(1), sha(3)}), [[2]])
        with self.assertRaises(r.Refused):
            self.groups({sha(300)})

    def test_young_and_recently_changed_are_preserved(self):
        self.add(version(1, 'build-1-1', age=30))
        self.add(dataclasses.replace(self.versions[sha(2)], updated=NOW))
        # The new date moves 1 into the newest five and 4 out of them.
        self.assertEqual(self.groups(), [[3], [4]])

    def test_manual_tags_and_unrelated_untagged_versions(self):
        self.add(version(1, 'manual'))
        self.add(version(2, 'build-2-1', 'keep-incident', age=98))
        self.add(version(3, 'build-not-a-job'))
        self.add(version(99))
        self.assertEqual(self.groups(), [])

    def test_both_release_naming_schemes_and_batch_limit(self):
        for i in range(20, 39):
            self.add(version(i, 'build-20260101T020304Z-' + f'{i:032x}', age=60))
        self.assertEqual(self.groups(), [[1], [2], [3], [4], [5]])
        self.assertEqual(r.BATCH, 5)

    def test_children_and_attestations_only_when_exclusive(self):
        for i in range(20, 24):
            self.add(version(i))
        self.add(version(24, 'manual'))
        self.add(version(25, age=1))
        self.edges[sha(1)] = {sha(i) for i in range(20,26)}
        self.edges[sha(9)] = {sha(22)}
        self.edges[sha(2)] = {sha(23)}
        self.assertEqual(self.groups(), [[1,20,21],[2],[3]])
        self.assertEqual(self.groups({sha(20)}), [[1,21],[2],[3]])
        self.assertEqual(self.groups({sha(1)}), [[2],[3]])

    def test_orphan_index_and_nested_manifest_never_swept(self):
        self.add(version(51))
        self.add(version(52))
        self.edges[sha(51)] = {sha(1)}
        self.edges[sha(2)] = {sha(52)}
        self.edges[sha(52)] = {sha(3)}
        self.assertEqual(self.groups(), [[2]])

    def test_missing_latest_or_partial_graph_stops(self):
        self.edges[sha(9)] = {sha(55)}
        with self.assertRaises(r.Refused):
            self.groups()
        self.edges[sha(9)] = set()
        self.add(version(9, 'manual'))
        with self.assertRaises(r.Refused):
            self.groups()

    def test_incomplete_or_unknown_registry_metadata(self):
        for obj in [{}, dict(schemaVersion=2, mediaType='other'),
                    dict(schemaVersion=2, mediaType=r.INDEX[0], manifests=[]),
                    dict(schemaVersion=2, mediaType=r.IMAGE[0], layers=[], config={}, subject={})]:
            with self.assertRaises(r.Refused):
                r.references(obj)

    def test_preview_and_activation_boundary(self):
        self.assertFalse(r.active(None, NOW))
        self.assertFalse(r.active('2026-06-01T08:01:00-04:00', NOW))
        self.assertTrue(r.active('2026-06-01T08:00:00-04:00', NOW))
        with self.assertRaises(r.Refused):
            r.active('2026-06-01T08:00:00', NOW)

    def test_pending_failed_or_stale_publisher(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Path(tmp)
            for change in [dict(status='failed'), dict(mode='check'), dict(image='other'),
                           dict(finished='20260530T000000Z'), dict(finished='20260701T000000Z')]:
                (s/'last-run.json').write_text(json.dumps({**report(), **change}))
                with self.assertRaises(r.Refused):
                    r.report_state(s, NOW)
            (s/'last-run.json').write_text(json.dumps(report()))
            self.assertEqual(r.report_state(s, NOW), report())
            (s/'pending.json').touch()
            with self.assertRaises(r.Refused):
                r.report_state(s, NOW)

    def test_recovery_latest_and_previous_must_agree(self):
        d = dict(status='published', registry_digest=sha(9), recovery_digest=sha(9),
                 previous_digest=sha(1))
        self.assertEqual(r.validate_state(d, self.versions), sha(1))
        for change in [dict(registry_digest=sha(3)), dict(previous_digest=sha(23)),
                       dict(recovery_digest=sha(3))]:
            with self.assertRaises(r.Refused):
                r.validate_state({**d, **change}, self.versions)


class FakeRegistry:
    def __init__(self):
        self.versions = fixtures()
        self.versions[sha(21)] = version(21)
        self.versions[sha(22)] = version(22)
        self.versions[sha(23)] = version(23)
        self.indexes = {sha(1):[sha(21),sha(22)],sha(9):[sha(22)]}
        self.deleted = []

    def tags(self):
        return {t for v in self.versions.values() for t in v.tags}

    def inventory(self):
        return dict(self.versions)

    def manifest(self, ref):
        if ref.startswith('sha256:'):
            d = ref
        else:
            d, = [v.digest for v in self.versions.values() if ref in v.tags]
        if d in self.indexes:
            return d, dict(schemaVersion=2, mediaType=r.INDEX[0],
                           manifests=[{'digest': c} for c in self.indexes[d]])
        return d, dict(schemaVersion=2, mediaType=r.IMAGE[0], config={}, layers=[])

    def delete_version(self, version):
        self.deleted.append(version.id)
        del self.versions[version.digest]


class Execution(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRegistry()
        pause = patch.object(r.time, 'sleep')
        pause.start()
        self.addCleanup(pause.stop)

    def clean(self, apply=True):
        with contextlib.redirect_stdout(io.StringIO()):
            r.clean(self.fake, self.fake, report(), {sha(3)}, NOW, apply)

    def test_preview_to_cleanup_and_idempotent_repeat(self):
        self.clean(False)
        self.assertEqual(self.fake.deleted, [])
        self.clean()
        self.assertEqual(self.fake.deleted, [1,21,2])
        self.assertTrue(all(sha(i) in self.fake.versions for i in [3,9,22,23]))
        self.clean()
        self.assertEqual(self.fake.deleted, [1,21,2])

    def test_server_removed_private_child(self):
        real = self.fake.delete_version
        def remove(v):
            real(v)
            self.fake.versions.pop(sha(21),None)
        self.fake.delete_version = remove
        self.clean()
        self.assertEqual(self.fake.deleted, [1,2])

    def test_timeout_does_not_repeat_a_delete(self):
        def interrupt(v):
            self.fake.deleted.append(v.id)
            raise TimeoutError
        self.fake.delete_version = interrupt
        with self.assertRaises(TimeoutError):
            self.clean()
        self.assertEqual(self.fake.deleted, [1])

    def test_stale_reply_is_rechecked_without_repeating_delete(self):
        self.fake.delete_version = lambda v: self.fake.deleted.append(v.id)
        with self.assertRaises(r.Refused):
            self.clean()
        self.assertEqual(self.fake.deleted, [1])

    def test_retag_race_stops_before_any_write(self):
        first = self.fake.inventory()
        retagged = self.fake.inventory()
        retagged[sha(1)] = version(1, 'manual')
        with patch.object(self.fake,'inventory',side_effect=[first,retagged]):
            with self.assertRaises(r.Refused):
                self.clean()
        self.assertEqual(self.fake.deleted, [])

    def test_changed_tag_mapping_stops(self):
        real = self.fake.manifest
        self.fake.manifest = lambda ref: real('build-3-1' if ref=='build-1-1' else ref)
        with self.assertRaises(r.Refused):
            self.clean()
        self.assertEqual(self.fake.deleted, [])

    def test_missing_registry_tag_stops(self):
        self.fake.tags = lambda: {'latest'}
        with self.assertRaises(r.Refused):
            self.clean()
        self.assertFalse(self.fake.deleted)

    def test_api_targets_only_numeric_runtime_version(self):
        github = object.__new__(r.GitHub)
        github.headers = {}
        with patch.object(r,'request') as req:
            github.delete_version(version(123))
            req.assert_called_once_with('api.github.com',
                '/users/jbeckman1974/packages/container/lostsurveyor-wordpress/versions/123',
                {}, delete=True)
            with self.assertRaises(r.Refused):
                github.delete_version(dataclasses.replace(version(1), id='../other'))
            self.assertEqual(req.call_count, 1)

    def test_page_boundaries_and_duplicates(self):
        github = object.__new__(r.GitHub)
        github.headers = {}
        def page(i, tags):
            row = dict(name=sha(i),id=i,created_at=NOW.isoformat(),updated_at=NOW.isoformat(),
                       metadata=dict(package_type='container',container=dict(tags=tags)))
            return json.dumps([row]).encode()
        first = (page(1, ['latest']), {'Link':'<https://example.invalid>; rel="next"'})
        with patch.object(r,'request',side_effect=[first,(page(2, []),{})]) as req:
            self.assertEqual(set(github.inventory()), {sha(1), sha(2)})
            self.assertEqual(req.call_args.args[1], r.API+'?per_page=100&page=2')
        with patch.object(r,'request',side_effect=[first,first]):
            with self.assertRaises(r.Refused):
                github.inventory()


if __name__ == '__main__':
    unittest.main()
