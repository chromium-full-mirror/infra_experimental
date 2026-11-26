#!/usr/bin/env python3
# Copyright 2026 The Chromium Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.
"""Archives old V8 roll branches and tags without losing any objects.

V8's auto-roller creates a branch refs/heads/X.Y.Z and a tag refs/tags/X.Y.Z
per roll, and the PGO builder a tag refs/tags/X.Y.Z-pgo. Over time this
accumulates tens of thousands of refs, which slows down the git server. This
script deletes old ones while keeping every commit reachable: the ref targets
are first added as parents of new commits on top of an archive ref (default:
refs/heads/ignore/foo), and the refs are only deleted after the archive ref was
updated.

Subcommands:
  plan     Analyze the remote refs (live or from a refs file) and suggest which
           milestones to archive. Read-only, no checkout needed.
  archive  Archive and delete refs. Use --dry-run first.

Typical usage:
  ./archive_refs.py plan
  ./archive_refs.py archive --checkout ~/v8/v8 --kind all --before 15.0 \\
      --dry-run
  ./archive_refs.py archive --checkout ~/v8/v8 --kind all --before 15.0

See README.md for the required access rights and details.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import json
import os
import re
import subprocess
import sys
import urllib.request
from typing import (Dict, Iterator, List, Optional, Pattern, Sequence, Set,
                    Tuple)

DEFAULT_URL = 'https://chromium.googlesource.com/v8/v8'
DEFAULT_MILESTONES_URL = (
    'https://chromiumdash.appspot.com/fetch_milestones?only_active=true')
DEFAULT_REMOTE = 'origin'
DEFAULT_ARCHIVE_REF = 'refs/heads/ignore/foo'
DEFAULT_PUSH_JUSTIFICATION = 'b/42203715'
DEFAULT_KEEP = 6
DEFAULT_PARENTS_PER_COMMIT = 50
DEFAULT_FETCH_BATCH_SIZE = 500
DEFAULT_DELETE_BATCH_SIZE = 100

# Private local namespace used for fetched refs. Cleaned up after each run.
TMP_NAMESPACE = 'refs/archive-refs'

Milestone = Tuple[int, int]
Version = Tuple[int, int, int]


@dataclasses.dataclass(frozen=True)
class RefKind:
  name: str
  # Must have exactly three groups: major, minor, build.
  regexp: Pattern
  description: str


# The only kinds of refs this script ever deletes. Release tags
# (refs/tags/X.Y.Z.W[-pgo]) are deliberately not included: embedders depend on
# them.
KINDS = (
    RefKind('roll-branches', re.compile(r'^refs/heads/(\d+)\.(\d+)\.(\d+)$'),
            'refs/heads/X.Y.Z'),
    RefKind('roll-tags', re.compile(r'^refs/tags/(\d+)\.(\d+)\.(\d+)$'),
            'refs/tags/X.Y.Z'),
    RefKind('pgo-tags', re.compile(r'^refs/tags/(\d+)\.(\d+)\.(\d+)-pgo$'),
            'refs/tags/X.Y.Z-pgo'),
)
KIND_NAMES = tuple(k.name for k in KINDS)

# Refs pointing to commits that are live in a Chrome release channel. Used as an
# additional protection besides chromiumdash. refs/heads/canary is stale on the
# V8 repo and therefore not included.
CHANNEL_REFS = ('refs/heads/beta', 'refs/heads/stable', 'refs/heads/extended')

# Refs from which the milestone of a commit can be derived.
MILESTONE_REF_RES = (
    re.compile(r'^refs/tags/(\d+)\.(\d+)\.\d+(?:\.\d+)?(?:-pgo)?$'),
    re.compile(r'^refs/branch-heads/(\d+)\.(\d+)$'),
    re.compile(r'^refs/heads/(\d+)\.(\d+)-lkgr$'),
    re.compile(r'^refs/heads/(\d+)\.(\d+)\.\d+$'),
)

SHA_RE = re.compile(r'^[0-9a-f]{40}([0-9a-f]{24})?$')


class Error(Exception):
  """Errors reported to the user without a stack trace."""


def format_milestone(milestone: Milestone) -> str:
  return '%d.%d' % milestone


def parse_milestone(text: str) -> Milestone:
  match = re.match(r'^(\d+)\.(\d+)$', text)
  if not match:
    raise argparse.ArgumentTypeError(
        'Expected a milestone like 15.6, got "%s"' % text)
  return int(match.group(1)), int(match.group(2))


def parse_kinds(text: str) -> Tuple[str, ...]:
  names = [n.strip() for n in text.split(',') if n.strip()]
  if names == ['all']:
    return KIND_NAMES
  unknown = [n for n in names if n not in KIND_NAMES]
  if unknown or not names:
    raise argparse.ArgumentTypeError(
        'Unknown kind(s) "%s", expected "all" or a comma-separated list of: %s'
        % (','.join(unknown), ', '.join(KIND_NAMES)))
  # Canonical order.
  return tuple(n for n in KIND_NAMES if n in names)


def positive_int(text: str) -> int:
  value = int(text)
  if value < 1:
    raise argparse.ArgumentTypeError('Expected a positive number')
  return value


@dataclasses.dataclass(frozen=True, order=True)
class ArchivableRef:
  version: Version
  kind_index: int
  ref: str

  @staticmethod
  def from_ref(ref: str) -> Optional['ArchivableRef']:
    for index, kind in enumerate(KINDS):
      match = kind.regexp.match(ref)
      if match:
        return ArchivableRef(tuple(int(g) for g in match.groups()), index, ref)
    return None

  @property
  def kind(self) -> str:
    return KINDS[self.kind_index].name

  @property
  def milestone(self) -> Milestone:
    return self.version[:2]

  @property
  def version_str(self) -> str:
    return '%d.%d.%d' % self.version

  @property
  def short_name(self) -> str:
    return self.ref[len('refs/'):]


def parse_refs(text: str) -> Dict[str, str]:
  """Parses a refs listing into a dict ref -> sha.

  Accepts the output of `git ls-remote` (tab separated) as well as
  https://chromium.googlesource.com/v8/v8/+refs?format=text (space separated).
  Peeled tag entries (^{}), blank lines and #-comments are ignored.
  """
  refs = {}
  for lineno, line in enumerate(text.splitlines(), 1):
    line = line.strip()
    if not line or line.startswith('#'):
      continue
    parts = line.split()
    if len(parts) != 2 or not SHA_RE.match(parts[0]):
      raise Error('Malformed refs line %d: "%s"' % (lineno, line))
    sha, ref = parts
    if ref.endswith('^{}'):
      continue
    refs[ref] = sha
  return refs


def archivable_refs(refs: Dict[str, str],
                    kinds: Sequence[str] = KIND_NAMES) -> List[ArchivableRef]:
  result = []
  for ref in refs:
    archivable = ArchivableRef.from_ref(ref)
    if archivable and archivable.kind in kinds:
      result.append(archivable)
  return sorted(result)


def milestone_of_sha(refs: Dict[str, str], sha: str) -> Optional[Milestone]:
  """Derives the milestone of a commit from other refs pointing to it."""
  milestones = set()
  for ref, ref_sha in refs.items():
    if ref_sha != sha:
      continue
    for regexp in MILESTONE_REF_RES:
      match = regexp.match(ref)
      if match:
        milestones.add((int(match.group(1)), int(match.group(2))))
  # Ambiguities are resolved conservatively by picking the oldest milestone.
  return min(milestones) if milestones else None


def fetch_active_milestones(url: str) -> Dict[Milestone, str]:
  """Returns the V8 milestones of active Chrome milestones from chromiumdash.

  The result maps V8 milestone -> label, e.g. {(15, 0): 'M150'}. This includes
  LTS milestones, which are older than what the channel refs point to.
  """
  try:
    with urllib.request.urlopen(url, timeout=60) as response:
      data = json.load(response)
  except (OSError, ValueError) as e:
    raise Error('Failed to fetch active milestones from %s: %s\nUse '
                '--active-milestone to provide them manually.' % (url, e))
  result = {}
  for entry in data:
    match = re.match(r'^(\d+)\.(\d+)$', str(entry.get('v8_branch')))
    if not match:
      raise Error('Unexpected entry from %s: v8_branch=%r for milestone %r' %
                  (url, entry.get('v8_branch'), entry.get('milestone')))
    milestone = (int(match.group(1)), int(match.group(2)))
    result[milestone] = 'M%s' % entry.get('milestone')
  if not result:
    raise Error('No active milestones returned by %s' % url)
  return result


def active_milestones(args: argparse.Namespace) -> Dict[Milestone, str]:
  if args.active_milestone:
    return {m: 'manual' for m in args.active_milestone}
  return fetch_active_milestones(args.milestones_url)


@dataclasses.dataclass
class Plan:
  # All archivable refs of all kinds.
  refs: List[ArchivableRef]
  # V8 milestone -> label, from chromiumdash.
  active: Dict[Milestone, str]
  # Channel ref -> milestone (None if it couldn't be determined).
  channels: Dict[str, Optional[Milestone]]
  # Milestones that must be kept, with reasons.
  protected: Dict[Milestone, List[str]]
  # Oldest milestone that is kept. All newer milestones are kept as well.
  cutoff: Optional[Milestone]

  def is_kept(self, milestone: Milestone) -> bool:
    return self.cutoff is None or milestone >= self.cutoff

  def archivable(self, kinds: Sequence[str]) -> List[ArchivableRef]:
    return [r for r in self.refs
            if r.kind in kinds and not self.is_kept(r.milestone)]


def compute_plan(refs: Dict[str, str], keep: int,
                 active: Dict[Milestone, str]) -> Plan:
  """Determines which milestones are safe to archive.

  Kept are the newest `keep` milestones having archivable refs, all milestones
  active according to chromiumdash (including LTS), the milestones the channel
  refs point to, and every milestone newer than any of those.
  """
  archivable = archivable_refs(refs)
  milestones = sorted({r.milestone for r in archivable})
  protected = collections.defaultdict(list)
  for milestone in milestones[-keep:]:
    protected[milestone].append('newest %d' % keep)
  for milestone, label in sorted(active.items()):
    protected[milestone].append('active %s' % label)
  channels = {}
  for channel_ref in CHANNEL_REFS:
    if channel_ref not in refs:
      continue
    milestone = milestone_of_sha(refs, refs[channel_ref])
    channels[channel_ref] = milestone
    if milestone:
      protected[milestone].append(channel_ref.split('/')[-1])
  cutoff = min(protected) if protected else None
  return Plan(archivable, active, channels, dict(protected), cutoff)


def print_plan(plan: Plan, source: str, archive_ref: str,
               refs: Dict[str, str], kinds: Sequence[str]) -> None:
  print('Source: %s' % source)
  print('Archive ref %s: %s' % (archive_ref, refs.get(archive_ref, 'MISSING')))
  print()
  print('Active milestones (chromiumdash): %s' % ', '.join(
      '%s (%s)' % (format_milestone(m), label)
      for m, label in sorted(plan.active.items(), reverse=True)))
  print('Channel refs:')
  for channel_ref, milestone in plan.channels.items():
    print('  %-22s %s -> %s' % (channel_ref, refs[channel_ref][:12],
                                format_milestone(milestone) if milestone else
                                'UNKNOWN MILESTONE (not protected!)'))
  for channel_ref in CHANNEL_REFS:
    if channel_ref not in plan.channels:
      print('  %-22s missing' % channel_ref)
  print()

  counts = collections.defaultdict(collections.Counter)
  for ref in plan.refs:
    counts[ref.milestone][ref.kind] += 1
  print('%-10s' % 'Milestone' + ''.join('%15s' % k for k in KIND_NAMES) +
        '  Action')
  for milestone in sorted(counts):
    if plan.is_kept(milestone):
      reasons = plan.protected.get(milestone)
      action = 'keep' + (' (%s)' % ', '.join(reasons) if reasons else '')
    else:
      action = 'archive'
    print('%-10s' % format_milestone(milestone) +
          ''.join('%15d' % counts[milestone][k] for k in KIND_NAMES) +
          '  ' + action)
  print()

  total = collections.Counter(r.kind for r in plan.refs)
  archivable = plan.archivable(kinds)
  if not archivable:
    print('Nothing to archive (kinds: %s).' % ', '.join(kinds))
    return
  by_kind = collections.Counter(r.kind for r in archivable)
  print('Suggestion: archive milestones %s - %s:' %
        (format_milestone(archivable[0].milestone),
         format_milestone(archivable[-1].milestone)))
  for kind in kinds:
    print('  %-15s %6d of %6d' % (kind, by_kind[kind], total[kind]))
  kinds_arg = 'all' if tuple(kinds) == KIND_NAMES else ','.join(kinds)
  print('  %s archive --checkout /path/to/v8 --kind %s --before %s --dry-run'
        % (sys.argv[0], kinds_arg, format_milestone(plan.cutoff)))


def chunks(items: Sequence, size: int) -> Iterator[Sequence]:
  for i in range(0, len(items), size):
    yield items[i:i + size]


class GitError(Error):
  pass


class Git:
  """Thin wrapper around the git command line."""

  def __init__(self, cwd: Optional[str] = None, verbose: bool = False):
    self.cwd = cwd
    self.verbose = verbose

  def run(self, *args: str, stdin: Optional[str] = None,
          check: bool = True) -> subprocess.CompletedProcess:
    cmd = ('git',) + args
    if self.verbose:
      shown = ' '.join(cmd)
      print('+ ' + (shown if len(shown) < 300 else shown[:300] + ' ...'))
    proc = subprocess.run(
        cmd, cwd=self.cwd, input=stdin, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, universal_newlines=True, errors='replace')
    if check and proc.returncode != 0:
      raise GitError('Command failed (exit code %d): %s\n%s%s' % (
          proc.returncode, ' '.join(cmd[:12]) + (' ...' if len(cmd) > 12
                                                 else ''),
          proc.stdout, proc.stderr))
    return proc

  def out(self, *args: str, stdin: Optional[str] = None) -> str:
    return self.run(*args, stdin=stdin).stdout.strip()


def ls_remote(git: Git, remote: str,
              extra_refs: Sequence[str] = ()) -> Dict[str, str]:
  """Lists the remote refs relevant for planning, plus extra_refs.

  extra_refs is used for the archive ref, which might live outside of the
  listed namespaces.
  """
  return parse_refs(git.out(
      'ls-remote', remote, 'refs/heads/*', 'refs/branch-heads/*',
      'refs/tags/*', *extra_refs))


def push_options(git: Git, justification: Optional[str]) -> List[str]:
  """Returns the push options to use for all pushes.

  Without an explicit justification, an already configured
  push.pushOption=push-justification=... is respected (git ignores
  push.pushOption if -o is passed), otherwise the default is used.
  """
  if justification is None:
    configured = git.run('config', '--get-all', 'push.pushOption',
                         check=False).stdout.splitlines()
    if any(o.startswith('push-justification=') for o in configured):
      return []
    justification = DEFAULT_PUSH_JUSTIFICATION
  if not justification:
    return []
  return ['-o', 'push-justification=' + justification]


def tmp_ref(ref: str) -> str:
  return '%s/%s' % (TMP_NAMESPACE, ref)


ARCHIVE_TMP_REF = tmp_ref('archive-tip')


@dataclasses.dataclass
class DeleteResult:
  deleted: List[str] = dataclasses.field(default_factory=list)
  # Ref -> reason.
  failed: Dict[str, str] = dataclasses.field(default_factory=dict)
  # Number of refs not attempted after deletion was aborted.
  skipped: int = 0


# Lines in archive commit messages recording an archived ref.
RECORD_RE = re.compile(r'^([0-9a-f]{40}(?:[0-9a-f]{24})?) (refs/\S+)$')

# Upper bound for the number of refs listed in a single archive commit message.
MAX_REFS_PER_COMMIT = 1000

# Flags for every fetch: write only the refs given on the command line, i.e.
# don't opportunistically update remote-tracking refs (refs/remotes/...) via the
# configured remote.<name>.fetch refspecs, and don't write FETCH_HEAD.
FETCH_ARGS = ('fetch', '--no-tags', '--quiet', '--refmap=',
              '--no-write-fetch-head')


class Archiver:
  """Implements the individual archiving steps on a local checkout."""

  def __init__(self, git: Git, remote: str, archive_ref: str,
               push_options: Sequence[str] = (),
               parents_per_commit: int = DEFAULT_PARENTS_PER_COMMIT,
               fetch_batch_size: int = DEFAULT_FETCH_BATCH_SIZE,
               delete_batch_size: int = DEFAULT_DELETE_BATCH_SIZE):
    self.git = git
    self.remote = remote
    self.archive_ref = archive_ref
    self.push_options = list(push_options)
    self.parents_per_commit = parents_per_commit
    self.fetch_batch_size = fetch_batch_size
    self.delete_batch_size = delete_batch_size

  def cleanup(self) -> None:
    """Removes all refs in the private namespace."""
    refs = self.git.out('for-each-ref', '--format=%(refname)', TMP_NAMESPACE)
    if refs:
      self.git.run('update-ref', '--stdin', stdin=''.join(
          'delete %s\n' % ref for ref in refs.splitlines()))

  def _local_tmp_refs(self, *extra_args: str) -> Dict[str, str]:
    """Returns original ref -> sha for fetched refs in the namespace."""
    output = self.git.out(
        'for-each-ref', '--format=%(objectname) %(objecttype) %(refname)',
        *extra_args, tmp_ref('refs'))
    result = {}
    prefix = TMP_NAMESPACE + '/'
    for line in output.splitlines():
      sha, objtype, ref = line.split(' ')
      if objtype != 'commit':
        # E.g. annotated tags: the tag object can't be preserved as a parent.
        raise Error('%s points to a %s, not a commit; refusing to archive it' %
                    (ref[len(prefix):], objtype))
      result[ref[len(prefix):]] = sha
    return result

  def fetch(self, refs: Sequence[ArchivableRef]) -> Tuple[str, Dict[str, str]]:
    """Fetches the archive ref and the given refs into the private namespace.

    The fetched values (not any earlier listing) are the source of truth for
    everything that follows: exactly these commits get archived, and the refs
    are only deleted if they still point to them.

    Returns the archive tip and a dict ref -> sha.
    """
    self.git.run(*FETCH_ARGS, self.remote,
                 '+%s:%s' % (self.archive_ref, ARCHIVE_TMP_REF))
    archive_tip = self.git.out('rev-parse', '--verify',
                               ARCHIVE_TMP_REF + '^{commit}')
    for batch in chunks(refs, self.fetch_batch_size):
      self.git.run(*FETCH_ARGS, '--stdin', self.remote,
                   stdin=''.join('+%s:%s\n' % (r.ref, tmp_ref(r.ref))
                                 for r in batch))
    tips = self._local_tmp_refs()
    missing = [r.ref for r in refs if r.ref not in tips]
    if missing:
      raise Error('Failed to fetch: %s' % ', '.join(missing))
    return archive_tip, tips

  def unarchived(self, commit: str) -> Set[str]:
    """Returns fetched refs whose targets are not reachable from commit."""
    return set(self._local_tmp_refs('--no-merged=%s' % commit))

  def recorded(self, commit: str) -> Set[Tuple[str, str]]:
    """Returns the (sha, ref) pairs listed in the archive history of commit.

    The archive history is the first-parent chain. Commits by the old script
    only listed branch names without SHAs and therefore don't count.
    """
    log = self.git.out('log', '--first-parent', '--format=%B', commit)
    result = set()
    for line in log.splitlines():
      match = RECORD_RE.match(line.strip())
      if match:
        result.add((match.group(1), match.group(2)))
    return result

  def build_commits(self, archive_tip: str, tips: Dict[str, str],
                    refs: Sequence[ArchivableRef]) -> Tuple[str, int]:
    """Creates commits on top of archive_tip that record and preserve all refs.

    Every ref is listed as `<sha> <ref>` (the `git ls-remote` format) in the
    message of an archive commit, which keeps the ref -> commit mapping and
    makes restoring a ref easy. Refs already listed with the same sha are
    skipped, which makes re-running after a partial failure cheap.

    Targets not yet reachable from the archive become additional parents
    (after the previous archive tip as first parent), at most
    parents_per_commit per commit. Targets that are already reachable, e.g.
    via a roll branch archived earlier or via the old script, are only listed.
    Refs pointing to the same commit (e.g. a roll branch and its tags) share a
    parent. The tree is the one of the current archive tip, i.e. the archive
    ref's content never changes.

    Returns the new archive tip and the number of commits created.
    """
    recorded = self.recorded(archive_tip)
    unreachable = {tips[ref] for ref in self.unarchived(archive_tip)}
    by_sha = collections.OrderedDict()
    for ref in refs:
      if (tips[ref.ref], ref.ref) not in recorded:
        by_sha.setdefault(tips[ref.ref], []).append(ref)

    # Group refs into commits, keeping refs with the same target together.
    groups = []  # List of (parents, refs).
    for sha, sha_refs in by_sha.items():
      new_parents = [sha] if sha in unreachable else []
      if (not groups or
          len(groups[-1][0]) + len(new_parents) > self.parents_per_commit or
          len(groups[-1][1]) + len(sha_refs) > MAX_REFS_PER_COMMIT):
        groups.append(([], []))
      groups[-1][0].extend(new_parents)
      groups[-1][1].extend(sha_refs)

    tree = self.git.out('rev-parse', '--verify', archive_tip + '^{tree}')
    head = archive_tip
    for parents, archived in groups:
      message = '\n'.join(
          ['Archive %d V8 refs (%s - %s)' % (
              len(archived), archived[0].version_str,
              archived[-1].version_str),
           '',
           'Created by archive_refs.py. The targets of the refs below are',
           'reachable from this commit, so the refs can be deleted without',
           'losing objects. To restore one: git push origin <sha>:<ref>',
           ''] +
          ['%s %s' % (tips[r.ref], r.ref) for r in archived]) + '\n'
      args = ['commit-tree', tree, '-p', head]
      for sha in parents:
        args += ['-p', sha]
      head = self.git.out(*args, '-F', '-', stdin=message)
    return head, len(groups)

  def verify(self, archive_tip: str, new_tip: str,
             tips: Dict[str, str]) -> None:
    """Checks that new_tip preserves the old archive and records all tips."""
    self.git.run('merge-base', '--is-ancestor', archive_tip, new_tip)
    lost = self.unarchived(new_tip)
    if lost:
      raise Error('Internal error, not archived: %s' % ', '.join(sorted(lost)))
    unrecorded = set((sha, ref) for ref, sha in tips.items()) - self.recorded(
        new_tip)
    if unrecorded:
      raise Error('Internal error, not recorded: %s' % ', '.join(
          sorted(ref for _, ref in unrecorded)))

  def push_archive(self, new_tip: str) -> None:
    """Fast-forwards the remote archive ref to new_tip.

    This is a regular (non-force) push, i.e. it fails if somebody else updated
    the archive ref in the meantime. The result is verified by re-fetching.
    """
    print('Pushing %s to %s ...' % (new_tip, self.archive_ref))
    self.git.run('push', '--no-verify', '--quiet', *self.push_options,
                 self.remote, '%s:%s' % (new_tip, self.archive_ref))
    landed_ref = tmp_ref('archive-landed')
    self.git.run(*FETCH_ARGS, self.remote,
                 '+%s:%s' % (self.archive_ref, landed_ref))
    if self.git.run('merge-base', '--is-ancestor', new_tip, landed_ref,
                    check=False).returncode != 0:
      raise Error('%s on the remote does not contain %s after pushing' %
                  (self.archive_ref, new_tip))

  def delete(self, tips: Dict[str, str],
             refs: Sequence[ArchivableRef]) -> DeleteResult:
    """Deletes refs on the remote if they still point to the given tips.

    Every deletion is guarded by --force-with-lease=<ref>:<archived sha>, so a
    ref that moved after it was fetched is rejected instead of deleted.

    Deletion stops early if a whole batch fails for reasons other than lease
    mismatches, e.g. missing permissions or authentication problems, to not
    hammer the server with pushes that will all fail.
    """
    result = DeleteResult()
    total = len(refs)
    for i, batch in enumerate(chunks(refs, self.delete_batch_size)):
      print('Deleting refs %d-%d of %d ...' % (
          i * self.delete_batch_size + 1,
          i * self.delete_batch_size + len(batch), total))
      args = ['push', '--porcelain', '--no-verify'] + self.push_options
      args += [self.remote]
      args += ['--force-with-lease=%s:%s' % (r.ref, tips[r.ref]) for r in batch]
      args += [':%s' % r.ref for r in batch]
      proc = self.git.run(*args, check=False)
      statuses = {}
      for line in proc.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) >= 3 and ':' in parts[1]:
          statuses[parts[1].rsplit(':', 1)[1]] = (parts[0], parts[2])
      batch_deleted = 0
      batch_stale = 0
      for ref in batch:
        flag, summary = statuses.get(ref.ref, (None, None))
        if flag == '-':
          result.deleted.append(ref.ref)
          batch_deleted += 1
        else:
          if summary and 'stale info' in summary:
            batch_stale += 1
          result.failed[ref.ref] = summary or (
              'no status reported: %s' % proc.stderr.strip())
      if not batch_deleted and not batch_stale:
        result.skipped = total - (i * self.delete_batch_size + len(batch))
        if result.skipped:
          print('Aborting deletion, the whole batch was rejected:\n%s' %
                (proc.stderr.strip() or proc.stdout.strip()))
        break
    return result


def select_refs(args: argparse.Namespace,
                refs: Dict[str, str]) -> List[ArchivableRef]:
  existing = archivable_refs(refs, args.kind)
  selected = set()
  if args.before:
    selected.update(r for r in existing if r.milestone < args.before)
  if args.milestone:
    milestones = set(args.milestone)
    selected.update(r for r in existing if r.milestone in milestones)
  for name in args.refs:
    if name.startswith('refs/'):
      ref = ArchivableRef.from_ref(name)
      if not ref:
        raise Error('Not an archivable ref (%s): %s' % (
            ', '.join(k.description for k in KINDS), name))
      if ref.kind not in args.kind:
        raise Error('%s is a %s ref, which is not selected via --kind' %
                    (name, ref.kind))
      if ref not in existing:
        raise Error('Ref does not exist on the remote: %s' % name)
      selected.add(ref)
    else:
      matches = [r for r in existing if r.version_str == name]
      if not matches:
        raise Error('No %s ref for version "%s" on the remote' %
                    ('/'.join(args.kind), name))
      selected.update(matches)
  result = sorted(selected)
  if args.limit:
    result = result[:args.limit]
  return result


def confirm(prompt: str) -> bool:
  if not sys.stdin.isatty():
    raise Error('Not running interactively; pass --yes to confirm.')
  return input('%s Type "yes" to continue: ' % prompt).strip() == 'yes'


def cmd_plan(args: argparse.Namespace) -> int:
  if args.refs_file:
    with open(args.refs_file) as f:
      refs = parse_refs(f.read())
    source = args.refs_file
  else:
    refs = ls_remote(Git(verbose=args.verbose), args.url, [args.archive_ref])
    source = '%s (live)' % args.url
  plan = compute_plan(refs, args.keep, active_milestones(args))
  print_plan(plan, source, args.archive_ref, refs, args.kind)
  return 0


def cmd_archive(args: argparse.Namespace) -> int:
  if not os.path.isdir(args.checkout):
    raise Error('Checkout not found: %s' % args.checkout)
  git = Git(args.checkout, verbose=args.verbose)
  if git.run('rev-parse', '--git-dir', check=False).returncode != 0:
    raise Error('Not a git checkout: %s' % args.checkout)
  # Fails early if no committer identity is configured.
  ident = git.out('var', 'GIT_COMMITTER_IDENT').rsplit(' ', 2)[0]
  url = git.out('remote', 'get-url', args.remote)
  options = push_options(git, args.push_justification)
  active = active_milestones(args)

  print('Listing refs of %s (%s) ...' % (args.remote, url))
  refs = ls_remote(git, args.remote, [args.archive_ref])
  if args.archive_ref not in refs:
    raise Error('Archive ref %s does not exist on the remote' %
                args.archive_ref)
  selected = select_refs(args, refs)
  if not selected:
    print('No refs selected.')
    return 0

  plan = compute_plan(refs, args.keep, active)
  problems = []
  protected = sorted({r.milestone for r in selected if plan.is_kept(r.milestone)})
  if protected:
    problems.append(
        'Refusing to archive refs of milestones %s; only milestones older than '
        '%s are considered safe (see the "plan" command).' %
        (', '.join(map(format_milestone, protected)),
         format_milestone(plan.cutoff)))
  unknown = [ref for ref, m in plan.channels.items() if m is None]
  if unknown:
    problems.append(
        'Could not determine the milestone of %s, so it is not protected. '
        'Check by hand (see the "plan" command).' % ', '.join(unknown))
  for problem in problems:
    if not args.skip_safety_check:
      raise Error(problem)
    print('WARNING: ' + problem)

  archiver = Archiver(git, args.remote, args.archive_ref,
                      push_options=options,
                      parents_per_commit=args.parents_per_commit,
                      fetch_batch_size=args.fetch_batch_size,
                      delete_batch_size=args.delete_batch_size)
  archiver.cleanup()
  try:
    print('Fetching %d refs ...' % len(selected))
    archive_tip, tips = archiver.fetch(selected)
    new_tip, created = archiver.build_commits(archive_tip, tips, selected)
    archiver.verify(archive_tip, new_tip, tips)

    milestones = sorted({r.milestone for r in selected})
    by_kind = collections.Counter(r.kind for r in selected)
    print()
    print('Remote:          %s (%s)' % (args.remote, url))
    print('Committer:       %s' % ident)
    print('Push options:    %s' % (' '.join(options) or
                                   '(none; using push.pushOption config)'))
    print('Refs:            %d (%s) in %d milestone(s) (%s - %s)' % (
        len(selected), ', '.join('%d %s' % (by_kind[k], k) for k in args.kind
                                 if by_kind[k]),
        len(milestones), format_milestone(milestones[0]),
        format_milestone(milestones[-1])))
    print('Archive ref:     %s' % args.archive_ref)
    print('  current tip:   %s' % archive_tip)
    print('  new tip:       %s (%d new commit(s))' % (new_tip, created))
    print()
    if args.dry_run:
      print('Dry run: all refs are recorded in and their targets reachable '
            'from the new archive tip (verified locally). Nothing was pushed.')
      return 0
    if not args.yes and not confirm(
        'This pushes to %s and DELETES %d refs.' %
        (args.archive_ref, len(selected))):
      print('Aborted.')
      return 1

    if new_tip != archive_tip:
      archiver.push_archive(new_tip)
    else:
      print('All refs are already archived; skipping archive push.')
    result = archiver.delete(tips, selected)
  finally:
    archiver.cleanup()

  print()
  print('Deleted %d of %d refs.' % (len(result.deleted), len(selected)))
  if result.failed or result.skipped:
    print('Failed to delete %d refs and skipped %d (their archived targets are '
          'safe; refs that moved since fetching are archived on a re-run):' %
          (len(result.failed), result.skipped))
    for ref, reason in sorted(result.failed.items()):
      print('  %s: %s' % (ref, reason))
    return 1
  return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
  parser = argparse.ArgumentParser(
      description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument('-v', '--verbose', action='store_true',
                      help='Print git commands.')
  subparsers = parser.add_subparsers(dest='command', required=True)

  common = argparse.ArgumentParser(add_help=False)
  common.add_argument(
      '--archive-ref', default=DEFAULT_ARCHIVE_REF,
      help='Ref collecting the archived targets (default: %(default)s).')
  common.add_argument(
      '--keep', type=positive_int, default=DEFAULT_KEEP,
      help='Number of newest milestones that are always kept, in addition to '
      'active Chrome milestones (default: %(default)s).')
  common.add_argument(
      '--milestones-url', default=DEFAULT_MILESTONES_URL,
      help='Source of active Chrome milestones, including LTS '
      '(default: %(default)s).')
  common.add_argument(
      '--active-milestone', type=parse_milestone, action='append',
      metavar='X.Y',
      help='Active V8 milestone. Can be repeated. Replaces querying '
      '--milestones-url, e.g. when offline.')

  plan_parser = subparsers.add_parser(
      'plan', parents=[common],
      help='Suggest which milestones to archive (read-only).')
  plan_parser.add_argument(
      '--kind', type=parse_kinds, default=KIND_NAMES,
      help='Kinds of refs for the suggestion: "all" (default) or a '
      'comma-separated list of: %s.' % ', '.join(KIND_NAMES))
  plan_parser.add_argument(
      '--refs-file',
      help='Refs listing to analyze instead of querying the remote, e.g. '
      'from %s/+refs?format=text or `git ls-remote`.' % DEFAULT_URL)
  plan_parser.add_argument('--url', default=DEFAULT_URL,
                           help='Repository to query (default: %(default)s).')
  plan_parser.set_defaults(func=cmd_plan)

  archive_parser = subparsers.add_parser(
      'archive', parents=[common], help='Archive and delete refs.')
  archive_parser.add_argument(
      '--kind', type=parse_kinds, default=('roll-branches',),
      help='Kinds of refs to archive: "all" or a comma-separated list of: %s '
      '(default: roll-branches).' % ', '.join(KIND_NAMES))
  archive_parser.add_argument(
      '--checkout', required=True,
      help='Local V8 git checkout used for fetching and creating commits. '
      'Only a private ref namespace is touched; the working tree is not.')
  archive_parser.add_argument(
      '--remote', default=DEFAULT_REMOTE,
      help='Remote of the checkout to use (default: %(default)s). Needs to be '
      'authenticated for pushing.')
  archive_parser.add_argument(
      '--push-justification',
      help='Value for -o push-justification=... on all pushes. Default: an '
      'already configured push.pushOption push-justification, otherwise '
      '%s. Pass an empty string to not send any.' % DEFAULT_PUSH_JUSTIFICATION)
  archive_parser.add_argument(
      '--before', type=parse_milestone, metavar='X.Y',
      help='Select all refs of milestones older than X.Y.')
  archive_parser.add_argument(
      '--milestone', type=parse_milestone, action='append', metavar='X.Y',
      help='Select all refs of milestone X.Y. Can be repeated.')
  archive_parser.add_argument(
      'refs', nargs='*', metavar='REF',
      help='Individual refs to select: full names (e.g. refs/tags/1.2.3-pgo) '
      'or versions X.Y.Z (all refs of the selected kinds).')
  archive_parser.add_argument(
      '--limit', type=positive_int,
      help='Only process the N oldest selected refs, e.g. for a trial.')
  archive_parser.add_argument(
      '--dry-run', action='store_true',
      help='Fetch and create the archive commits locally, but push nothing.')
  archive_parser.add_argument('--yes', action='store_true',
                              help='Do not ask for confirmation.')
  archive_parser.add_argument(
      '--skip-safety-check', action='store_true',
      help='Allow archiving milestones that "plan" would keep.')
  archive_parser.add_argument(
      '--parents-per-commit', type=positive_int,
      default=DEFAULT_PARENTS_PER_COMMIT,
      help='Maximum number of new parents per archive commit '
      '(default: %(default)s).')
  archive_parser.add_argument(
      '--fetch-batch-size', type=positive_int, default=DEFAULT_FETCH_BATCH_SIZE,
      help='Refs per fetch (default: %(default)s).')
  archive_parser.add_argument(
      '--delete-batch-size', type=positive_int,
      default=DEFAULT_DELETE_BATCH_SIZE,
      help='Refs deleted per push (default: %(default)s).')
  archive_parser.set_defaults(func=cmd_archive)

  args = parser.parse_args(argv)
  if args.command == 'archive' and not (args.before or args.milestone or
                                        args.refs):
    parser.error('archive: select refs via --before, --milestone or names')
  try:
    return args.func(args)
  except Error as e:
    print('ERROR: %s' % e, file=sys.stderr)
    return 2
  except KeyboardInterrupt:
    print('Interrupted.', file=sys.stderr)
    return 130


if __name__ == '__main__':
  sys.exit(main())
