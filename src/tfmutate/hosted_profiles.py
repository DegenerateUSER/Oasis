"""Operator-pinned source for the hosted worker; not an execution sandbox."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import selectors
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

import hcl2
from lark import Token, Tree
from lark.exceptions import LarkError

from .mutators import CATALOG

_PRESET = re.compile(r'repo-[a-z0-9][a-z0-9-]{0,43}')
_TEAM = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')
_REPOSITORY_ID = re.compile(r'[1-9][0-9]{0,19}')
_COMMIT = re.compile(r'[a-f0-9]{40}')
_DIGEST = re.compile(r'[a-f0-9]{64}')
_COMPONENT = re.compile(r'[A-Za-z0-9_.][A-Za-z0-9_.-]{0,127}')
_RESERVED_PATHS = {
    '.', '..', '.git', '.gitmodules', '.gitattributes', '.terraform', '.tofu',
    '.terraform.lock.hcl', '.terraformrc', '.tofurc', 'terraform.rc', 'tofu.rc',
}
_DEVICE_NAME = re.compile(r'(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?')
_LIMITS = {
    'budget_seconds': 14_400, 'max_mutants': 256,
    'timeout_seconds': 300, 'init_timeout_seconds': 300,
}
_PROFILE_KEYS = {
    'github_repository_id', 'commit_sha', 'bundle_sha256', 'engine',
    'target_dir', 'test_directory', 'operators', 'limits',
}
_MAX_MANIFEST_BYTES = 128 * 1024
_MAX_BUNDLE_BYTES = 32 * 1024 * 1024
_MAX_BUNDLE_REFS = 128
_MAX_PACK_OBJECTS = 20_000
_MAX_TREE_ENTRIES = 2048  # includes directories
_MAX_FILE_BYTES = 1024 * 1024
_MAX_TREE_BYTES = 16 * 1024 * 1024
_IO_CHUNK = 64 * 1024
_GIT_TIMEOUT = 30
_GIT_POLL_SECONDS = 0.1
_BUNDLE_REF = re.compile(rb'([0-9a-f]{40}) (HEAD|refs/[A-Za-z0-9_./-]+)\n')

# The pinned python-hcl2 grammar is intentionally used as a syntax tree, not a
# dict conversion (which can lose duplicate attributes and literal provenance).
_HCL_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_-]*')
_LABEL_COUNTS = {'module': 1, 'resource': 2, 'variable': 1, 'output': 1, 'run': 1}
_HCL_BODIES: dict[str, tuple[set[str] | None, set[str]]] = {
    'configuration': (set(), {'terraform', 'module', 'resource', 'variable', 'output', 'locals'}),
    'test_file': (set(), {'test', 'variables', 'run'}),
    'tfvars': (None, set()),
    'terraform': ({'required_version'}, {'required_providers'}),
    'required_providers': (set(), set()),  # An empty block only.
    'module': (None, set()),  # Special attributes (source, version, providers) checked below.
    'resource': ({'count', 'for_each', 'depends_on', 'input', 'triggers_replace'}, {'lifecycle'}),
    'variable': ({'description', 'type', 'default', 'nullable', 'sensitive'}, {'validation'}),
    'output': ({'value', 'description', 'sensitive', 'depends_on'}, {'precondition'}),
    'locals': (None, set()),
    'lifecycle': ({'create_before_destroy', 'prevent_destroy', 'ignore_changes', 'replace_triggered_by'},
                  {'precondition', 'postcondition'}),
    'validation': ({'condition', 'error_message'}, set()),
    'precondition': ({'condition', 'error_message'}, set()),
    'postcondition': ({'condition', 'error_message'}, set()),
    'test': ({'parallel'}, set()),
    'variables': (None, set()),
    'run': ({'command', 'expect_failures', 'parallel'}, {'variables', 'assert', 'plan_options'}),
    'assert': ({'condition', 'error_message'}, set()),
    'plan_options': ({'mode', 'refresh', 'target', 'replace'}, set()),
}
_HCL_EXPRESSIONS = {
    'arguments', 'attr_splat', 'attr_splat_expr_term', 'binary_op', 'binary_operator',
    'binary_term', 'braces_index', 'conditional', 'expr_term', 'float_lit', 'for_cond',
    'for_intro', 'for_object_expr', 'for_tuple_expr', 'full_splat', 'full_splat_expr_term',
    'function_call', 'get_attr', 'get_attr_expr_term', 'identifier', 'index_expr_term',
    'int_lit', 'interpolation', 'keyword', 'literal_value', 'new_line_or_comment', 'object',
    'object_elem', 'object_elem_key', 'short_index', 'string', 'string_part', 'tuple', 'unary_op',
}
_HCL_OPAQUE_TOKENS = {'ESCAPED_INTERPOLATION', 'ESCAPED_DIRECTIVE', 'TEMPLATE_STRING'}
_PURE_FUNCTIONS = frozenset('''
    abs alltrue anytrue can ceil coalesce coalescelist compact concat contains distinct
    element flatten floor format formatlist join jsondecode jsonencode keys length list
    lookup lower map max merge min object optional range regex regexall replace reverse
    set setdifference setintersection setunion sha256 slice sort split startswith
    endswith substr sum title tobool tolist tomap tonumber toset tostring trim trimspace
    try tuple upper values zipmap
'''.split())
_UNSUPPORTED_SOURCE_SUFFIXES = (
    '.hcl', '.tf.json', '.tfvars.json', '.tftest.json', '.tfmock.json', '.tfquery.json',
    '.tofu', '.tofu.json', '.tofuvars', '.tofuvars.json', '.tofutest.json', '.tofumock.json',
)


def _profile_error() -> ValueError:
    return ValueError('invalid hosted repository profile')


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _safe_component(part: str) -> bool:
    folded = part.lower()
    return (bool(_COMPONENT.fullmatch(part)) and not part.endswith('.')
            and folded not in _RESERVED_PATHS and not _DEVICE_NAME.fullmatch(folded))


def _safe_path(value: object) -> bool:
    return (type(value) is str and len(value) <= 240
            and (value == '.' or all(_safe_component(part) for part in value.split('/'))))


@dataclass(frozen=True, slots=True)
class RepoProfile:
    preset: str
    github_repository_id: str
    commit_sha: str
    bundle_sha256: str
    engine: str
    target_dir: str
    test_directory: str
    operators: tuple[str, ...]
    budget_seconds: int
    max_mutants: int
    timeout_seconds: int
    init_timeout_seconds: int

    def __post_init__(self) -> None:
        if (not _matches(_PRESET, self.preset)
                or not _matches(_REPOSITORY_ID, self.github_repository_id)
                or not _matches(_COMMIT, self.commit_sha) or not _matches(_DIGEST, self.bundle_sha256)
                or type(self.engine) is not str or self.engine not in {'terraform', 'tofu'}
                or not _safe_path(self.target_dir) or not _safe_path(self.test_directory)
                or type(self.operators) is not tuple or not 1 <= len(self.operators) <= len(CATALOG)
                or any(type(op) is not str or op not in CATALOG for op in self.operators)
                or len(set(self.operators)) != len(self.operators)):
            raise _profile_error()
        for name, maximum in _LIMITS.items():
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise _profile_error()

    def to_config(self) -> dict:
        """Return a fresh copy of the exact operator config, without the preset key."""
        return {
            'github_repository_id': self.github_repository_id,
            'commit_sha': self.commit_sha,
            'bundle_sha256': self.bundle_sha256,
            'engine': self.engine,
            'target_dir': self.target_dir,
            'test_directory': self.test_directory,
            'operators': list(self.operators),
            'limits': {name: getattr(self, name) for name in _LIMITS},
        }


def parse_profile(preset: str, config: object) -> RepoProfile:
    """Parse one version-1 entry; coerce no values and supply no defaults."""
    if type(config) is not dict or config.keys() != _PROFILE_KEYS:
        raise _profile_error()
    limits, operators = config['limits'], config['operators']
    if (type(limits) is not dict or limits.keys() != _LIMITS.keys()
            or type(operators) is not list or not 1 <= len(operators) <= len(CATALOG)):
        raise _profile_error()
    return RepoProfile(
        preset=preset, github_repository_id=config['github_repository_id'],
        commit_sha=config['commit_sha'], bundle_sha256=config['bundle_sha256'],
        engine=config['engine'], target_dir=config['target_dir'], test_directory=config['test_directory'],
        operators=tuple(operators), **limits,
    )


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    """Walk an absolute configured path using no-follow directory descriptors."""
    if path.anchor != '/' or '..' in path.parts or '\x00' in str(path):
        raise _profile_error()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open('/', flags)
    try:
        for part in path.parts[1:]:
            parent = fd
            fd = os.open(part, flags, dir_fd=parent)
            os.close(parent)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular_file(directory: int, name: str, limit: int) -> Iterator[tuple[BinaryIO, int]]:
    before = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or not 1 <= before.st_size <= limit:
        raise _profile_error()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(name, flags, dir_fd=directory), 'rb') as stream:
        actual = os.fstat(stream.fileno())
        if (not stat.S_ISREG(actual.st_mode) or actual.st_dev != before.st_dev
                or actual.st_ino != before.st_ino or not 1 <= actual.st_size <= limit):
            raise _profile_error()
        yield stream, actual.st_size


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _profile_error()
    return result


def _bundle_name(digest: str) -> str:
    return digest + '.bundle'


def load_profiles(profile_file: Path, bundle_dir: Path, team_id: str) -> dict[str, RepoProfile]:
    """Load this team's manifest and check the mounted bundle entries exist.

    Bundle bytes are authenticated at staging, on the descriptor being copied.
    The manifest is an operator attestation, not proof of GitHub ownership.
    """
    if not _matches(_TEAM, team_id) or not profile_file.name:
        raise _profile_error()
    try:
        with _directory(profile_file.parent) as directory:
            with _regular_file(directory, profile_file.name, _MAX_MANIFEST_BYTES) as (stream, size):
                data = stream.read(_MAX_MANIFEST_BYTES + 1)
        if len(data) != size:
            raise _profile_error()
        try:
            raw = json.loads(data.decode('utf-8'), object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            raise _profile_error() from None
        if (type(raw) is not dict or raw.keys() != {'version', 'team_id', 'profiles'}
                or type(raw['version']) is not int or raw['version'] != 1
                or type(raw['team_id']) is not str or raw['team_id'] != team_id
                or type(raw['profiles']) is not dict or not 1 <= len(raw['profiles']) <= 32):
            raise _profile_error()
        profiles = {preset: parse_profile(preset, config) for preset, config in raw['profiles'].items()}
        with _directory(bundle_dir) as directory:
            for digest in {profile.bundle_sha256 for profile in profiles.values()}:
                with _regular_file(directory, _bundle_name(digest), _MAX_BUNDLE_BYTES):
                    pass
        return profiles
    except OSError:
        raise OSError('hosted repository profile files unavailable') from None


def _source_error() -> ValueError:
    return ValueError('invalid hosted repository source')


def _no_deadline() -> float:
    return float('inf')


def _copy_bundle(profile: RepoProfile, bundle_dir: Path, copy: BinaryIO,
                 remaining_seconds: Callable[[], float]) -> None:
    digest, copied = hashlib.sha256(), 0
    with _directory(bundle_dir) as directory:
        with _regular_file(directory, _bundle_name(profile.bundle_sha256), _MAX_BUNDLE_BYTES) as (bundle, size):
            while chunk := bundle.read(_IO_CHUNK):
                remaining_seconds()
                copied += len(chunk)
                if copied > size:
                    raise _source_error()
                digest.update(chunk)
                copy.write(chunk)
    if copied != size or digest.hexdigest() != profile.bundle_sha256:
        raise _source_error()
    copy.seek(0)


def _extract_pack(bundle: BinaryIO, pack_file: Path, remaining_seconds: Callable[[], float]) -> set[str]:
    """Admit SHA-1 v2/v3 bundles without prerequisite or partial-clone headers."""
    remaining_seconds()
    signature = bundle.readline(32)
    if signature == b'# v3 git bundle\n':
        if bundle.readline(64) != b'@object-format=sha1\n':
            raise _source_error()
    elif signature != b'# v2 git bundle\n':
        raise _source_error()
    refs: dict[bytes, str] = {}
    while (line := bundle.readline(512)) != b'\n':
        match = _BUNDLE_REF.fullmatch(line)
        if not match or len(refs) >= _MAX_BUNDLE_REFS or match[2] in refs:
            raise _source_error()
        refs[match[2]] = match[1].decode('ascii')
    header = bundle.read(12)
    if not refs or len(header) != 12:
        raise _source_error()
    magic, version, objects = struct.unpack('>4sII', header)
    if magic != b'PACK' or version not in {2, 3} or not 1 <= objects <= _MAX_PACK_OBJECTS:
        raise _source_error()
    with pack_file.open('xb') as pack:
        pack.write(header)
        while chunk := bundle.read(_IO_CHUNK):
            remaining_seconds()
            pack.write(chunk)
    return set(refs.values())


class _LocalGit:
    def __init__(self, source: Path, private: Path, env: Mapping[str, str],
                 remaining_seconds: Callable[[], float]):
        # PATH is the only input from the operator-built child environment.
        path = env.get('PATH', '')
        if not path or any(not Path(part).is_absolute() for part in path.split(os.pathsep)):
            raise _source_error()
        executable = shutil.which('git', path=path)
        if not executable:
            raise OSError('Git unavailable')
        executable = str(Path(executable).resolve(strict=True))
        self.source = source
        self.remaining_seconds = remaining_seconds
        self.env = {
            'PATH': path, 'HOME': str(private), 'XDG_CONFIG_HOME': str(private),
            'TMPDIR': str(private), 'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_SYSTEM': os.devnull, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_ATTR_NOSYSTEM': '1',
            'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1',
            'GIT_ALLOW_PROTOCOL': '', 'GIT_TERMINAL_PROMPT': '0',
        }
        self.argv = [executable]
        if sys.platform == 'darwin' and platform.machine() == 'arm64' and executable == '/usr/bin/git':
            self.argv = ['/usr/bin/arch', '-arm64', executable]
        self.argv += [
            '-c', f'core.hooksPath={os.devnull}', '-c', 'core.fsmonitor=false',
            '-c', 'core.protectHFS=true', '-c', 'core.protectNTFS=true', '-c', 'core.autocrlf=false',
            '-c', 'protocol.allow=never', '-c', 'maintenance.auto=false', '-c', 'gc.auto=0',
        ]

    def run(self, *args: str, output_limit: int = 0) -> bytes:
        """Fixed local commands only, with bounded time and captured output."""
        command = [*self.argv, *args]
        deadline = time.monotonic() + _GIT_TIMEOUT
        output = bytearray()

        def wait_slice() -> float:
            remaining = min(self.remaining_seconds(), deadline - time.monotonic())
            if remaining <= 0:
                raise _source_error()
            return min(remaining, _GIT_POLL_SECONDS)

        # The worker latches SIGINT rather than throwing during staging.
        # Check even when a Git helper ignores it or its stdout stays open.
        wait_slice()
        with subprocess.Popen(
            command, cwd=self.source, env=self.env, stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, stdout=subprocess.PIPE if output_limit else subprocess.DEVNULL,
        ) as process:
            try:
                if process.stdout is not None:
                    with selectors.DefaultSelector() as selector:
                        fd = process.stdout.fileno()
                        selector.register(fd, selectors.EVENT_READ)
                        while True:
                            if not selector.select(wait_slice()):
                                continue
                            chunk = os.read(fd, min(_IO_CHUNK, output_limit + 1 - len(output)))
                            if not chunk:
                                break
                            output.extend(chunk)
                            if len(output) > output_limit:
                                raise _source_error()
                while True:
                    try:
                        code = process.wait(timeout=wait_slice())
                    except subprocess.TimeoutExpired:
                        continue
                    break
                self.remaining_seconds()
                if code:
                    raise _source_error()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        return bytes(output)


def _import_pack(git: _LocalGit, pack: Path, roots: set[str], commit: str) -> None:
    git.run('init', '--quiet', '--template=', '--object-format=sha1', '--initial-branch=oasis-pinned')
    # File mode (not --stdin/--fix-thin) rejects trailing bytes and unresolved deltas.
    pack_id = git.run('index-pack', '--strict', '--threads=1', str(pack), output_limit=64).strip().decode('ascii')
    if not _matches(_COMMIT, pack_id):
        raise _source_error()
    destination = git.source / '.git/objects/pack' / ('pack-' + pack_id)
    pack.replace(destination.with_suffix('.pack'))
    pack.with_suffix('.idx').replace(destination.with_suffix('.idx'))
    if git.run('cat-file', '-t', commit, output_limit=16) != b'commit\n':
        raise _source_error()
    git.run('fsck', '--strict', '--full', '--no-reflogs', '--no-dangling', '--no-progress', *sorted(roots | {commit}))


def _check_tree(git: _LocalGit, commit: str) -> tuple[set[str], list[str]]:
    raw = git.run('ls-tree', '-r', '-t', '-l', '-z', '--full-tree', commit, '--',
                  output_limit=_MAX_TREE_ENTRIES * 340)
    records = raw.split(b'\x00')
    if records.pop() != b'' or not 1 <= len(records) <= _MAX_TREE_ENTRIES:
        raise _source_error()
    directories, seen, files = {'.'}, set(), []
    tree_bytes = 0
    for record in records:
        git.remaining_seconds()
        metadata, tab, name_bytes = record.partition(b'\t')
        path = name_bytes.decode('ascii')
        folded = path.lower()
        if not tab or path == '.' or not _safe_path(path) or folded in seen:
            raise _source_error()
        seen.add(folded)
        mode, kind, _, size = metadata.split()
        if (mode, kind, size) == (b'040000', b'tree', b'-'):
            directories.add(path)
        elif mode == b'100644' and kind == b'blob' and len(size) <= 10 and size.isdigit():
            count = int(size)
            tree_bytes += count
            if count > _MAX_FILE_BYTES or tree_bytes > _MAX_TREE_BYTES:
                raise _source_error()
            files.append(path)
        else:
            # Includes symlinks, gitlinks, executable files and unsupported modes.
            raise _source_error()
    return directories, files


def _is_node(value: object, rule: str) -> bool:
    return isinstance(value, Tree) and value.data == rule


def _is_token(value: object, kind: str) -> bool:
    return isinstance(value, Token) and value.type == kind


def _identifier(node: object, *, keyword: bool = False) -> str | None:
    if (isinstance(node, Tree) and (node.data == 'identifier' or (keyword and node.data == 'keyword'))
            and len(node.children) == 1 and isinstance(node.children[0], Token)
            and _HCL_NAME.fullmatch(node.children[0])):
        return str(node.children[0])
    return None


def _plain_string(node: object) -> str | None:
    if not isinstance(node, Tree) or node.data != 'string' or len(node.children) != 3:
        return None
    opening, part, closing = node.children
    if (_is_token(opening, 'DBLQUOTE') and _is_token(closing, 'DBLQUOTE')
            and isinstance(part, Tree) and part.data == 'string_part'
            and len(part.children) == 1 and _is_token(part.children[0], 'STRING_CHARS')):
        return str(part.children[0])
    return None


def _expression_atom(node: object) -> object:
    if isinstance(node, Tree) and node.data == 'expr_term' and len(node.children) == 1:
        return node.children[0]
    return None


def _check_expression(node: object) -> None:
    if not isinstance(node, Tree):
        raise _source_error()
    pending = [node]
    while pending:
        item = pending.pop()
        if isinstance(item, Tree) and item.data in _HCL_EXPRESSIONS:
            if item.data == 'function_call' and (
                len(item.children) < 3 or not _is_token(item.children[1], 'LPAR')
                or _identifier(item.children[0]) not in _PURE_FUNCTIONS
            ):
                raise _source_error()
            pending.extend(item.children)
        elif not isinstance(item, Token) or item.type in _HCL_OPAQUE_TOKENS:
            # Includes heredocs and template directives whose internals are not
            # uniformly exposed by the parser, as well as unknown grammar rules.
            raise _source_error()


def _local_dependency(value: object, directory: str, edges: dict[str, set[str]]) -> None:
    source = _plain_string(_expression_atom(value))
    if source is None or not source.startswith(('./', '../')):
        raise _source_error()
    resolved = list(PurePosixPath(directory).parts)
    for part in source.split('/'):
        if part == '..' and resolved:
            resolved.pop()
        elif part != '.':
            if not _safe_component(part):
                raise _source_error()
            resolved.append(part)
    relative = '/'.join(resolved) or '.'
    if relative not in edges:
        raise _source_error()
    edges[directory].add(relative)


def _check_hcl_body(body: object, context: str, directory: str, edges: dict[str, set[str]]) -> dict[str, object]:
    if not isinstance(body, Tree) or body.data != 'body':
        raise _source_error()
    allowed_attrs, allowed_blocks = _HCL_BODIES[context]
    attrs: dict[str, object] = {}
    for item in body.children:
        if _is_node(item, 'new_line_or_comment'):
            continue
        if not isinstance(item, Tree):
            raise _source_error()
        if item.data == 'attribute' and len(item.children) == 3:
            name, equals, value = item.children
            field = _identifier(name, keyword=True)
            if (field is None or field in attrs or not _is_token(equals, 'EQ')
                    or (allowed_attrs is not None and field not in allowed_attrs)):
                raise _source_error()
            _check_expression(value)
            attrs[field] = value
        elif item.data == 'block':
            children = [child for child in item.children if not _is_node(child, 'new_line_or_comment')]
            if len(children) < 4:
                raise _source_error()
            name, opening, nested, closing = children[0], *children[-3:]
            kind = _identifier(name)
            if (kind is None or kind not in allowed_blocks or not _is_token(opening, 'LBRACE')
                    or not _is_token(closing, 'RBRACE')):
                raise _source_error()
            labels = [_identifier(label) or _plain_string(label) for label in children[1:-3]]
            if (len(labels) != _LABEL_COUNTS.get(kind, 0)
                    or any(not _matches(_HCL_NAME, label) for label in labels)
                    or (kind == 'resource' and labels[0] != 'terraform_data')):
                raise _source_error()
            _check_hcl_body(nested, kind, directory, edges)
        else:
            raise _source_error()
    if context == 'run' and _identifier(_expression_atom(attrs.get('command'))) != 'plan':
        raise _source_error()  # An omitted command defaults to apply.
    if context == 'module':
        if {'version', 'providers'} & attrs.keys():
            raise _source_error()
        _local_dependency(attrs.get('source'), directory, edges)
    return attrs


def _reject_module_cycles(edges: dict[str, set[str]]) -> None:
    incoming = dict.fromkeys(edges, 0)
    for dependencies in edges.values():
        for dependency in dependencies:
            incoming[dependency] += 1
    pending = [module for module, count in incoming.items() if count == 0]
    visited = 0
    while pending:
        visited += 1
        for dependency in edges[pending.pop()]:
            incoming[dependency] -= 1
            if incoming[dependency] == 0:
                pending.append(dependency)
    if visited != len(edges):
        raise _source_error()


def _check_hosted_hcl(source: Path, files: list[str], remaining_seconds: Callable[[], float]) -> None:
    """Defense in depth across the pinned tree, including non-selected directories."""
    edges: dict[str, set[str]] = {PurePosixPath(path).parent.as_posix(): set() for path in files
                                 if path.endswith('.tf')}
    for path in files:
        remaining_seconds()
        name = path.lower()
        if path.endswith('.tf'):
            context = 'configuration'
        elif path.endswith('.tftest.hcl'):
            context = 'test_file'
        elif path.endswith('.tfvars'):
            context = 'tfvars'
        elif name.endswith(('.tf', '.tfvars', *_UNSUPPORTED_SOURCE_SUFFIXES)):
            raise _source_error()
        else:
            continue
        # The exact regular paths and byte sizes were checked in the tree. No
        # source-controlled Git attributes/filters can transform these bytes.
        text = (source / path).read_bytes().decode('utf-8').replace('\r\n', '\n')
        try:
            tree = hcl2.parses_to_tree(text)
        except (AttributeError, LarkError, RecursionError):
            raise _source_error() from None
        remaining_seconds()
        if not isinstance(tree, Tree) or tree.data != 'start' or len(tree.children) != 1:
            raise _source_error()
        _check_hcl_body(tree.children[0], context, PurePosixPath(path).parent.as_posix(), edges)
    _reject_module_cycles(edges)


def stage_profile(profile: RepoProfile, bundle_dir: Path, workspace: Path, env: Mapping[str, str], *,
                  remaining_seconds: Callable[[], float] = _no_deadline) -> Path:
    """Stage an exact pinned checkout in a fresh source directory under workspace."""
    if type(profile) is not RepoProfile:
        raise _source_error()
    source = workspace / 'source'
    ready = False
    try:
        remaining_seconds()
        with _directory(workspace) as directory:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise _source_error()
            os.mkdir('source', mode=0o700, dir_fd=directory)
            try:
                with tempfile.TemporaryDirectory(prefix='.profile-', dir=workspace) as staging:
                    private = Path(staging)
                    pack = private / 'bundle.pack'
                    with tempfile.TemporaryFile(dir=private, mode='w+b') as bundle:
                        _copy_bundle(profile, bundle_dir, bundle, remaining_seconds)
                        roots = _extract_pack(bundle, pack, remaining_seconds)
                    git = _LocalGit(source, private, env, remaining_seconds)
                    _import_pack(git, pack, roots, profile.commit_sha)
                    directories, files = _check_tree(git, profile.commit_sha)
                    if profile.target_dir not in directories:
                        raise _source_error()
                    git.run('checkout', '--quiet', '--detach', '--no-recurse-submodules', profile.commit_sha, '--')
                    if git.run('rev-parse', '--verify', 'HEAD', output_limit=64) != profile.commit_sha.encode() + b'\n':
                        raise _source_error()
                    target = source / profile.target_dir
                    if not target.is_dir():
                        raise _source_error()
                    _check_hosted_hcl(source, files, remaining_seconds)
                remaining_seconds()
                ready = True
                return target
            finally:
                if not ready:
                    shutil.rmtree(source)
    except (ValueError, subprocess.TimeoutExpired):
        raise _source_error() from None
    except OSError:
        raise OSError('hosted repository source unavailable') from None
