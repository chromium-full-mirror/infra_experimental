#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""Tests for archive_refs.py using local git repositories.

Run with: python3 archive_refs_test.py
"""

import contextlib
import io
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import archive_refs as ar

IDENTITY = ('-c', 'user.name=Test', '-c', 'user.email=test@example.com')
ARCHIVE_REF = ar.DEFAULT_ARCHIVE_REF


def setUpModule():
  # Make tests hermetic and fast, e.g. no global hooks.
  os.environ['GIT_CONFIG_GLOBAL'] = os.devnull
  os.environ['GIT_CONFIG_NOSYSTEM'] = '1'


def git(cwd, *args, stdin=None):
  return subprocess.run(
      ('git',) + IDENTITY + args, cwd=cwd, input=stdin, check=True,
      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
      universal_newlines=True).stdout.strip()


def sha(i):
  return '%040x' % i


class ParseTest(unittest.TestCase):

  def test_parse_refs(self):
    refs = ar.parse_refs(
        '# comment\n\n'
        '%s HEAD\n'
        '%s\trefs/heads/1.2.3\n'
        '%s refs/tags/1.2.3.4\n'
        '%s refs/tags/1.2.3.4^{}\n' % (sha(1), sha(1), sha(2), sha(1)))
    self.assertEqual(
        {'HEAD': sha(1), 'refs/heads/1.2.3': sha(1),
         'refs/tags/1.2.3.4': sha(2)}, refs)

  def test_parse_refs_malformed(self):
    with self.assertRaises(ar.Error):
      ar.parse_refs('nosha refs/heads/main\n')
    with self.assertRaises(ar.Error):
      ar.parse_refs('%s\n' % sha(1))

  def test_archivable_ref(self):
    for ref in ['refs/heads/1.2', 'refs/heads/1.2.3.4', 'refs/heads/1.2-lkgr',
                'refs/heads/1..3', 'refs/branch-heads/1.2.3',
                'refs/tags/1.2.3.4', 'refs/tags/1.2.3.4-pgo',
                'refs/tags/lkgr/1.2', 'refs/tags/1.2.3-foo']:
      self.assertIsNone(ar.ArchivableRef.from_ref(ref), ref)
    self.assertEqual('roll-branches',
                     ar.ArchivableRef.from_ref('refs/heads/1.2.3').kind)
    self.assertEqual('roll-tags',
                     ar.ArchivableRef.from_ref('refs/tags/1.2.3').kind)
    pgo = ar.ArchivableRef.from_ref('refs/tags/1.2.3-pgo')
    self.assertEqual(('pgo-tags', '1.2.3', (1, 2)),
                     (pgo.kind, pgo.version_str, pgo.milestone))
    # Numeric, not lexicographic, order; kinds ordered within a version.
    refs = ['refs/tags/10.5.10', 'refs/heads/10.5.9', 'refs/heads/9.9.100',
            'refs/heads/10.10.1', 'refs/tags/10.5.9-pgo', 'refs/tags/10.5.9']
    self.assertEqual(
        ['heads/9.9.100', 'heads/10.5.9', 'tags/10.5.9', 'tags/10.5.9-pgo',
         'tags/10.5.10', 'heads/10.10.1'],
        [r.short_name for r in sorted(map(ar.ArchivableRef.from_ref, refs))])

  def test_parse_kinds(self):
    self.assertEqual(ar.KIND_NAMES, ar.parse_kinds('all'))
    self.assertEqual(('roll-branches', 'pgo-tags'),
                     ar.parse_kinds('pgo-tags, roll-branches'))
    with self.assertRaises(Exception):
      ar.parse_kinds('release-tags')
    with self.assertRaises(Exception):
      ar.parse_kinds('')


class PlanTest(unittest.TestCase):

  def refs(self):
    refs = {}
    for i, minor in enumerate(range(1, 10)):
      refs['refs/heads/1.%d.1' % minor] = sha(100 + i)
      refs['refs/tags/1.%d.1' % minor] = sha(100 + i)
      refs['refs/tags/1.%d.1-pgo' % minor] = sha(100 + i)
      refs['refs/heads/1.%d.2' % minor] = sha(200 + i)
    refs['refs/tags/1.1.1.1'] = sha(300)  # Release tags are never archived.
    refs['refs/heads/beta'] = sha(1)
    refs['refs/branch-heads/1.8'] = sha(1)
    refs['refs/heads/stable'] = sha(2)
    refs['refs/tags/1.6.3.4'] = sha(2)
    refs['refs/heads/extended'] = sha(3)
    refs['refs/heads/canary'] = sha(100)  # Ignored, stale on V8.
    return refs

  def test_plan(self):
    refs = self.refs()
    plan = ar.compute_plan(refs, keep=2, active={(1, 8): 'M18'})
    self.assertEqual((1, 6), plan.cutoff)
    self.assertEqual({(1, 6): ['stable'],
                      (1, 8): ['newest 2', 'active M18', 'beta'],
                      (1, 9): ['newest 2']}, plan.protected)
    self.assertEqual({'refs/heads/beta': (1, 8), 'refs/heads/stable': (1, 6),
                      'refs/heads/extended': None}, plan.channels)
    self.assertEqual(20, len(plan.archivable(ar.KIND_NAMES)))
    self.assertEqual(10, len(plan.archivable(['roll-branches'])))
    self.assertEqual((1, 5), plan.archivable(ar.KIND_NAMES)[-1].milestone)

    with contextlib.redirect_stdout(io.StringIO()) as out:
      ar.print_plan(plan, 'test', ARCHIVE_REF, refs, ['roll-tags'])
    self.assertIn('--kind roll-tags --before 1.6', out.getvalue())
    self.assertIn('UNKNOWN MILESTONE', out.getvalue())
    self.assertIn('1.8 (M18)', out.getvalue())

  def test_lts_milestone_lowers_cutoff(self):
    plan = ar.compute_plan(self.refs(), keep=2,
                           active={(1, 8): 'M18', (1, 3): 'M13'})
    self.assertEqual((1, 3), plan.cutoff)
    self.assertEqual(['active M13'], plan.protected[(1, 3)])
    self.assertTrue(plan.is_kept((1, 4)))
    self.assertEqual({(1, 1), (1, 2)},
                     {r.milestone for r in plan.archivable(ar.KIND_NAMES)})

  def test_fetch_active_milestones(self):
    def fake_urlopen(data):
      response = mock.MagicMock()
      response.__enter__.return_value = io.StringIO(data)
      return mock.patch('urllib.request.urlopen', return_value=response)

    with fake_urlopen('[{"milestone": 159, "v8_branch": "15.9"},'
                      ' {"milestone": 150, "v8_branch": "15.0"}]'):
      self.assertEqual({(15, 9): 'M159', (15, 0): 'M150'},
                       ar.fetch_active_milestones('url'))
    for bad in ['[]', '[{"milestone": 1}]', 'not json']:
      with fake_urlopen(bad), self.assertRaises(ar.Error):
        ar.fetch_active_milestones('url')
    with mock.patch('urllib.request.urlopen', side_effect=OSError('offline')):
      with self.assertRaisesRegex(ar.Error, '--active-milestone'):
        ar.fetch_active_milestones('url')


class EndToEndTest(unittest.TestCase):
  """Simulates the V8 remote with a local bare repository."""

  def setUp(self):
    self.tmp = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.tmp)
    redirect = contextlib.redirect_stdout(io.StringIO())
    redirect.__enter__()
    self.addCleanup(redirect.__exit__, None, None, None)

    self.remote = os.path.join(self.tmp, 'remote.git')
    self.checkout = os.path.join(self.tmp, 'checkout')
    self.push_log = os.path.join(self.tmp, 'push_options.log')
    # If this file exists, the remote rejects all deletions, like Gerrit does
    # without delete permission.
    self.reject_deletions = os.path.join(self.tmp, 'reject_deletions')
    seed = os.path.join(self.tmp, 'seed')
    git(self.tmp, 'init', '-q', '--bare', self.remote)
    git(self.remote, 'config', 'receive.advertisePushOptions', 'true')
    # Records the push options of every push, like a server would see them.
    hook = os.path.join(self.remote, 'hooks', 'pre-receive')
    with open(hook, 'w') as f:
      f.write('#!/bin/sh\n'
              'echo "${GIT_PUSH_OPTION_0:-none}" >> "%s"\n'
              'if [ -e "%s" ]; then\n'
              '  while read old new ref; do\n'
              '    case "$new" in %s)\n'
              '      echo "prohibited: $ref" >&2; exit 1;;\n'
              '    esac\n'
              '  done\n'
              'fi\n'
              'cat > /dev/null\n' % (self.push_log, self.reject_deletions,
                                     '0' * 40))
    os.chmod(hook, os.stat(hook).st_mode | stat.S_IEXEC)
    git(self.tmp, 'init', '-q', seed)

    # Archive ref with a README, unrelated to the main history.
    with open(os.path.join(seed, 'README'), 'w') as f:
      f.write('Archive\n')
    git(seed, 'add', 'README')
    git(seed, 'commit', '-q', '-m', 'Archive root')
    self.archive_root = git(seed, 'rev-parse', 'HEAD')
    self.archive_tree = git(seed, 'rev-parse', 'HEAD^{tree}')

    git(seed, 'checkout', '-q', '--orphan', 'history')
    git(seed, 'commit', '-q', '--allow-empty', '-m', 'Initial')
    pushes = ['%s:%s' % (self.archive_root, ARCHIVE_REF)]

    def side_commit(message):
      """Creates a commit on top of the history without advancing it."""
      git(seed, 'commit', '-q', '--allow-empty', '-m', message)
      commit = git(seed, 'rev-parse', 'HEAD')
      git(seed, 'reset', '-q', '--hard', 'HEAD~')
      return commit

    self.commits = commits = {}
    for milestone in ['1.0', '1.1', '1.2', '2.0']:
      for build in range(1, 4):
        git(seed, 'commit', '-q', '--allow-empty', '-m', 'Change')
        version = '%s.%d' % (milestone, build)
        commit = side_commit('Version ' + version)
        commits[version] = commit
        pushes.append('%s:refs/heads/%s' % (commit, version))
        pushes.append('%s:refs/tags/%s' % (commit, version))
        pushes.append('%s:refs/tags/%s-pgo' % (commit, version))
    pushes.append('HEAD:refs/heads/main')
    # Release tags, never archived.
    pushes.append('%s:refs/tags/1.0.1.1' % side_commit('Version 1.0.1.1'))
    pushes.append('%s:refs/tags/1.0.1.2-pgo' % side_commit('Version 1.0.1.2'))
    # A PGO tag that doesn't share the commit with a roll branch.
    pushes.append('%s:refs/tags/1.0.5-pgo' % side_commit('Version 1.0.5'))
    # Two branches pointing to the same commit.
    pushes.append('%s:refs/heads/1.0.4' % commits['1.0.3'])
    # Channel refs.
    pushes.append('%s:refs/heads/stable' % commits['1.2.1'])
    pushes.append('%s:refs/heads/beta' % commits['2.0.1'])
    git(seed, 'push', '-q', self.remote, *pushes)
    os.remove(self.push_log)
    git(self.tmp, 'clone', '-q', self.remote, self.checkout)
    git(self.checkout, 'config', 'user.name', 'Archiver')
    git(self.checkout, 'config', 'user.email', 'archiver@example.com')

  def remote_refs(self):
    return ar.parse_refs(git(self.remote, 'for-each-ref',
                             '--format=%(objectname) %(refname)'))

  def push_options_seen(self):
    if not os.path.exists(self.push_log):
      return []
    with open(self.push_log) as f:
      return f.read().splitlines()

  def is_ancestor(self, commit, of):
    return subprocess.run(
        ['git', 'merge-base', '--is-ancestor', commit, of],
        cwd=self.remote).returncode == 0

  def run_main(self, *args):
    with contextlib.redirect_stdout(io.StringIO()) as out, \
         contextlib.redirect_stderr(io.StringIO()) as err:
      code = ar.main(list(args))
    return code, out.getvalue() + err.getvalue()

  def run_archive(self, *args):
    return self.run_main('archive', '--checkout', self.checkout, '--keep', '1',
                         '--active-milestone', '2.0', *args)

  def archiver(self, **kwargs):
    return ar.Archiver(ar.Git(self.checkout), 'origin', ARCHIVE_REF, **kwargs)

  def refs(self, *names):
    return [ar.ArchivableRef.from_ref(n) for n in names]

  def assert_archived(self, refs_before, archived_refs):
    refs = self.remote_refs()
    archive_tip = refs[ARCHIVE_REF]
    log = git(self.remote, 'log', '--first-parent', '--format=%B',
              archive_tip).splitlines()
    for ref in archived_refs:
      self.assertNotIn(ref, refs)
      self.assertTrue(self.is_ancestor(refs_before[ref], archive_tip), ref)
      self.assertIn('%s %s' % (refs_before[ref], ref), log)
    self.assertTrue(self.is_ancestor(refs_before[ARCHIVE_REF], archive_tip))
    self.assertEqual(self.archive_tree,
                     git(self.remote, 'rev-parse', archive_tip + '^{tree}'))
    # The private namespace is cleaned up.
    self.assertEqual('', git(self.checkout, 'for-each-ref', ar.TMP_NAMESPACE))

  def test_archive_branches(self):
    before = self.remote_refs()
    code, output = self.run_archive('--before', '1.2', '--yes',
                                    '--parents-per-commit', '2',
                                    '--delete-batch-size', '3')
    self.assertEqual(0, code, output)
    archived = ['refs/heads/1.0.%d' % i for i in range(1, 5)] + [
        'refs/heads/1.1.%d' % i for i in range(1, 4)]
    self.assert_archived(before, archived)
    refs = self.remote_refs()
    for ref in ['refs/heads/1.2.1', 'refs/heads/2.0.3', 'refs/heads/main',
                'refs/tags/1.0.1', 'refs/tags/1.0.1-pgo', 'refs/heads/stable']:
      self.assertEqual(before[ref], refs[ref])
    # 6 distinct tips, 2 per commit.
    tip = refs[ARCHIVE_REF]
    self.assertEqual('3', git(self.remote, 'rev-list', '--count',
                              '--first-parent',
                              '%s..%s' % (self.archive_root, tip)))
    log = git(self.remote, 'log', '--format=%B', tip)
    self.assertIn('%s refs/heads/1.0.4' % before['refs/heads/1.0.4'], log)
    self.assertIn('%s refs/heads/1.1.3' % before['refs/heads/1.1.3'], log)
    # One archive push and 3 delete batches, all with the default option.
    self.assertEqual(['push-justification=b/42203715'] * 4,
                     self.push_options_seen())

  def test_archive_all_kinds(self):
    # Remote-tracking refs and FETCH_HEAD of the checkout stay untouched.
    git(self.checkout, 'update-ref', '-d', 'refs/remotes/origin/HEAD')
    tracking = git(self.checkout, 'for-each-ref', '--format=%(refname)',
                   'refs/remotes')
    git(self.checkout, 'update-ref', '--stdin', stdin=''.join(
        'delete %s\n' % ref for ref in tracking.splitlines()))
    fetch_head = os.path.join(self.checkout, '.git', 'FETCH_HEAD')
    if os.path.exists(fetch_head):
      os.remove(fetch_head)

    before = self.remote_refs()
    code, output = self.run_archive('--kind', 'all', '--milestone', '1.0',
                                    '--yes')
    self.assertEqual(0, code, output)
    archived = [r.ref for r in ar.archivable_refs(before)
                if r.milestone == (1, 0)]
    self.assertEqual(4 + 3 + 4, len(archived))
    self.assert_archived(before, archived)
    refs = self.remote_refs()
    for ref in ['refs/tags/1.0.1.1', 'refs/tags/1.0.1.2-pgo']:
      self.assertEqual(before[ref], refs[ref])
    self.assertIn('refs/heads/1.1.1', refs)
    # Refs sharing a commit share a parent: 3 roll commits + 1 extra PGO tag.
    tip = refs[ARCHIVE_REF]
    self.assertEqual(4, len(git(self.remote, 'rev-parse',
                                tip + '^@').splitlines()) - 1)
    # Fetching doesn't create any remote-tracking refs. Only `git push` updates
    # the one of the pushed archive ref, as usual.
    self.assertEqual('%s refs/remotes/origin/ignore/foo' % tip,
                     git(self.checkout, 'for-each-ref',
                         '--format=%(objectname) %(refname)', 'refs/remotes'))
    self.assertFalse(os.path.exists(fetch_head))

  def test_tags_of_archived_branches_are_recorded(self):
    before = self.remote_refs()
    code, output = self.run_archive('--milestone', '1.0', '--yes')
    self.assertEqual(0, code, output)
    tip1 = self.remote_refs()[ARCHIVE_REF]
    # The targets of the roll tags are now reachable, but the tags still need
    # to be recorded.
    code, output = self.run_archive('--kind', 'roll-tags,pgo-tags',
                                    '--milestone', '1.0', '--yes')
    self.assertEqual(0, code, output)
    archived = [r.ref for r in ar.archivable_refs(before)
                if r.milestone == (1, 0) and r.kind != 'roll-branches']
    self.assertEqual(7, len(archived))
    self.assert_archived(before, archived)
    # Only the PGO tag without a roll branch needed a new parent.
    tip2 = self.remote_refs()[ARCHIVE_REF]
    self.assertEqual([tip1, before['refs/tags/1.0.5-pgo']],
                     git(self.remote, 'rev-parse', tip2 + '^@').splitlines())

  def test_reachable_but_unrecorded_ref_is_recorded(self):
    # E.g. archived by the old script, which didn't record SHAs.
    git(self.remote, 'update-ref', 'refs/tags/1.0.7', self.archive_root)
    before = self.remote_refs()
    code, output = self.run_archive('--kind', 'roll-tags', '--yes', '1.0.7')
    self.assertEqual(0, code, output)
    self.assert_archived(before, ['refs/tags/1.0.7'])
    tip = self.remote_refs()[ARCHIVE_REF]
    self.assertEqual([self.archive_root],
                     git(self.remote, 'rev-parse', tip + '^@').splitlines())

  def test_refs_per_commit_limit(self):
    before = self.remote_refs()
    with mock.patch.object(ar, 'MAX_REFS_PER_COMMIT', 4):
      code, output = self.run_archive('--kind', 'all', '--milestone', '1.0',
                                      '--yes')
    self.assertEqual(0, code, output)
    archived = [r.ref for r in ar.archivable_refs(before)
                if r.milestone == (1, 0)]
    self.assert_archived(before, archived)
    # 11 refs in groups of at most 4, keeping refs of the same commit together:
    # [1.0.1 x3], [1.0.2 x3], [1.0.3 x3, 1.0.4 heads], [1.0.5-pgo].
    tip = self.remote_refs()[ARCHIVE_REF]
    self.assertEqual('4', git(self.remote, 'rev-list', '--count',
                              '--first-parent',
                              '%s..%s' % (self.archive_root, tip)))

  def test_archive_ref_outside_listed_namespaces(self):
    archive_ref = 'refs/archive/v8-refs'
    git(self.remote, 'update-ref', archive_ref, self.archive_root)
    before = self.remote_refs()
    code, output = self.run_archive('--archive-ref', archive_ref, '--yes',
                                    '1.0.1')
    self.assertEqual(0, code, output)
    refs = self.remote_refs()
    self.assertNotIn('refs/heads/1.0.1', refs)
    self.assertTrue(self.is_ancestor(before['refs/heads/1.0.1'],
                                     refs[archive_ref]))
    self.assertEqual(before[ARCHIVE_REF], refs[ARCHIVE_REF])

  def test_rejected_deletions_abort_early(self):
    open(self.reject_deletions, 'w').close()
    before = self.remote_refs()
    code, output = self.run_archive('--milestone', '1.0', '--yes',
                                    '--delete-batch-size', '1')
    self.assertEqual(1, code, output)
    self.assertIn('Failed to delete 1 refs and skipped 3', output)
    self.assertIn('remote rejected', output)
    refs = self.remote_refs()
    for ref in ['refs/heads/1.0.%d' % i for i in range(1, 5)]:
      self.assertEqual(before[ref], refs[ref])
      self.assertTrue(self.is_ancestor(before[ref], refs[ARCHIVE_REF]))
    # The archive push and a single deletion attempt.
    self.assertEqual(2, len(self.push_options_seen()))

  def test_unknown_channel_milestone(self):
    git(self.remote, 'update-ref', 'refs/heads/extended', 'refs/heads/main')
    before = self.remote_refs()
    code, output = self.run_archive('--yes', '1.0.1')
    self.assertEqual(2, code)
    self.assertIn('Could not determine the milestone of refs/heads/extended',
                  output)
    self.assertEqual(before, self.remote_refs())
    code, output = self.run_archive('--yes', '--skip-safety-check', '1.0.1')
    self.assertEqual(0, code, output)
    self.assertIn('WARNING: Could not determine', output)
    self.assertNotIn('refs/heads/1.0.1', self.remote_refs())

  def test_push_justification_options(self):
    code, output = self.run_archive('--yes', '--push-justification', 'b/1',
                                    'refs/heads/1.0.1')
    self.assertEqual(0, code, output)
    self.assertEqual(['push-justification=b/1'] * 2, self.push_options_seen())

    git(self.checkout, 'config', 'push.pushOption',
        'push-justification=b/configured')
    code, output = self.run_archive('--yes', 'refs/heads/1.0.2')
    self.assertEqual(0, code, output)
    self.assertEqual(['push-justification=b/configured'] * 2,
                     self.push_options_seen()[2:])

    git(self.checkout, 'config', '--unset', 'push.pushOption')
    code, output = self.run_archive('--yes', '--push-justification', '',
                                    'refs/heads/1.0.3')
    self.assertEqual(0, code, output)
    self.assertEqual(['none'] * 2, self.push_options_seen()[4:])

  def test_dry_run(self):
    before = self.remote_refs()
    code, output = self.run_archive('--kind', 'all', '--before', '1.2',
                                    '--dry-run')
    self.assertEqual(0, code, output)
    self.assertIn('Dry run', output)
    self.assertIn('7 roll-branches, 6 roll-tags, 7 pgo-tags', output)
    self.assertEqual(before, self.remote_refs())
    self.assertEqual('', git(self.checkout, 'for-each-ref', ar.TMP_NAMESPACE))
    self.assertEqual([], self.push_options_seen())

  def test_safety_check(self):
    before = self.remote_refs()
    # 1.2 is protected by refs/heads/stable.
    code, output = self.run_archive('--milestone', '1.2', '--yes')
    self.assertEqual(2, code)
    self.assertIn('Refusing', output)
    # 1.1 is protected as an active (e.g. LTS) milestone.
    code, output = self.run_archive('--milestone', '1.1', '--yes',
                                    '--active-milestone', '1.1')
    self.assertEqual(2, code)
    self.assertIn('Refusing', output)
    self.assertEqual(before, self.remote_refs())

  def test_selection(self):
    before = self.remote_refs()
    code, output = self.run_archive('--kind', 'roll-tags,pgo-tags', '--yes',
                                    '1.0.2', 'refs/tags/1.1.1-pgo')
    self.assertEqual(0, code, output)
    self.assert_archived(before, ['refs/tags/1.0.2', 'refs/tags/1.0.2-pgo',
                                  'refs/tags/1.1.1-pgo'])
    self.assertIn('refs/heads/1.0.2', self.remote_refs())

    code, output = self.run_archive('--yes', '--limit', '1', '1.1.2', '1.0.1')
    self.assertEqual(0, code, output)
    self.assert_archived(before, ['refs/heads/1.0.1'])
    self.assertIn('refs/heads/1.1.2', self.remote_refs())

    for args, error in [(['1.0.9'], 'No roll-branches ref'),
                        (['refs/tags/1.0.1'], 'not selected via --kind'),
                        (['--kind', 'all', 'refs/tags/1.0.1.1'],
                         'Not an archivable ref'),
                        (['--kind', 'all', 'refs/tags/1.0.2'],
                         'does not exist')]:
      code, output = self.run_archive('--yes', *args)
      self.assertEqual(2, code, args)
      self.assertIn(error, output)

  def test_annotated_tag_is_refused(self):
    git(self.checkout, 'tag', '-a', '-m', 'Annotated', '1.0.9',
        'origin/main')
    git(self.checkout, 'push', '-q', 'origin', 'refs/tags/1.0.9')
    before = self.remote_refs()
    code, output = self.run_archive('--kind', 'roll-tags', '--yes', '1.0.9')
    self.assertEqual(2, code)
    self.assertIn('points to a tag, not a commit', output)
    self.assertEqual(before, self.remote_refs())

  def test_rerun_skips_archived_tips(self):
    refs = self.refs('refs/heads/1.0.1', 'refs/tags/1.0.1', 'refs/heads/1.0.2')
    archiver = self.archiver()
    archive_tip, tips = archiver.fetch(refs)
    new_tip, created = archiver.build_commits(archive_tip, tips, refs)
    self.assertEqual(1, created)
    archiver.push_archive(new_tip)
    # Simulate a failure before deletion and re-run.
    archive_tip2, tips2 = archiver.fetch(refs)
    self.assertEqual(new_tip, archive_tip2)
    newer_tip, created = archiver.build_commits(archive_tip2, tips2, refs)
    self.assertEqual(0, created)
    self.assertEqual(new_tip, newer_tip)
    archiver.cleanup()

  def test_moved_ref_is_not_deleted(self):
    before = self.remote_refs()
    refs = self.refs('refs/heads/1.0.1', 'refs/tags/1.0.2')
    archiver = self.archiver()
    archive_tip, tips = archiver.fetch(refs)
    new_tip, _ = archiver.build_commits(archive_tip, tips, refs)
    archiver.verify(archive_tip, new_tip, tips)
    archiver.push_archive(new_tip)
    # Somebody moves a ref after it was fetched.
    git(self.remote, 'update-ref', 'refs/tags/1.0.2',
        before['refs/heads/1.1.1'])
    result = archiver.delete(tips, refs)
    archiver.cleanup()
    self.assertEqual(['refs/heads/1.0.1'], result.deleted)
    self.assertIn('stale info', result.failed['refs/tags/1.0.2'])
    self.assertEqual(before['refs/heads/1.1.1'],
                     self.remote_refs()['refs/tags/1.0.2'])

  def test_concurrent_archive_update_aborts(self):
    before = self.remote_refs()
    refs = self.refs('refs/heads/1.0.1')
    archiver = self.archiver()
    archive_tip, tips = archiver.fetch(refs)
    new_tip, _ = archiver.build_commits(archive_tip, tips, refs)
    # Somebody else updates the archive ref in the meantime.
    other = git(self.checkout, 'commit-tree', self.archive_tree, '-p',
                archive_tip, '-m', 'Other')
    git(self.checkout, 'push', '-q', 'origin', '%s:%s' % (other, ARCHIVE_REF))
    with self.assertRaises(ar.GitError):
      archiver.push_archive(new_tip)
    archiver.cleanup()
    self.assertEqual(other, self.remote_refs()[ARCHIVE_REF])
    self.assertEqual(before['refs/heads/1.0.1'],
                     self.remote_refs()['refs/heads/1.0.1'])


if __name__ == '__main__':
  unittest.main()
