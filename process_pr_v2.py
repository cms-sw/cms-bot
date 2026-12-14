#!/usr/bin/env python3
"""
cms-bot: A GitHub bot for automating CI tests and PR reviews.

This bot is stateless except for a small cache stored in PR issue comments.
It handles code ownership, approval workflows, and merge automation.
"""

import base64
import hashlib
import itertools
import json
import logging
import re
import sys
import types
import zlib
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from functools import wraps
from json import load as json_load
from os import getenv as os_getenv
from os.path import dirname, exists, join
from subprocess import getstatusoutput
from typing import Any, Optional, Union

import yaml
from github.IssueComment import IssueComment

import forward_ports_map
from categories import (
    CMSSW_CATEGORIES,
    CMSSW_ISSUES_TRACKERS,
    CMSSW_L2,
    CMSSW_ORP,
    EXTERNAL_REPOS,
    PR_HOLD_MANAGERS,
    TRIGGER_PR_TESTS,
)
from github_utils import api_rate_limits

# Import CMSSW_LABELS for auto-labeling based on file patterns
try:
    from categories import CMSSW_LABELS
except ImportError:
    CMSSW_LABELS: dict[str, list[Any]] = {}

# Import get_dpg_pog for DPG/POG label filtering
try:
    from categories import get_dpg_pog
except ImportError:

    def get_dpg_pog() -> dict[str, Any]:
        return {}


# Import external_to_package for mapping external repos to packages
try:
    from categories import external_to_package
except ImportError:

    def external_to_package(_repo_full_name: str) -> str:
        return ""


from releases import CMSSW_DEVEL_BRANCH, RELEASE_BRANCH_MILESTONE, RELEASE_BRANCH_PRODUCTION

# Import release management functions
try:
    from releases import get_release_managers, is_closed_branch
except ImportError:

    def get_release_managers(_branch: str) -> list[str]:
        return []

    def is_closed_branch(_branch: str) -> bool:
        return False


from cms_static import (
    BACKPORT_STR,
    BUILD_REL,
    CMSBOT_IGNORE_MSG,
    CMSBOT_NO_NOTIFY_MSG,
    CMSBOT_TECHNICAL_MSG,
    CREATE_REPO,
    GH_CMSDIST_REPO,
    GH_CMSSW_ORGANIZATION,
    GH_CMSSW_REPO,
    NEW_ISSUE_PREFIX,
    NEW_PR_PREFIX,
    VALID_CMS_SW_REPOS_FOR_TESTS,
    VALID_CMSDIST_BRANCHES,
)
from githublabels import TEST_IGNORE_REASON, TYPE_COMMANDS
from repo_config import GH_REPO_ORGANIZATION

# Derived constants
CMSSW_REPO_NAME = join(GH_REPO_ORGANIZATION, GH_CMSSW_REPO)

# =============================================================================
# LOGGING SETUP
# =============================================================================


# noinspection PyUnresolvedReferences
def addLoggingLevel(levelName, levelNum, methodName=None):
    """
    Comprehensively adds a new logging level to the `logging` module and the
    currently configured logging class.

    `levelName` becomes an attribute of the `logging` module with the value
    `levelNum`. `methodName` becomes a convenience method for both `logging`
    itself and the class returned by `logging.getLoggerClass()` (usually just
    `logging.Logger`). If `methodName` is not specified, `levelName.lower()` is
    used.

    To avoid accidental clobberings of existing attributes, this method will
    raise an `AttributeError` if the level name is already an attribute of the
    `logging` module or if the method name is already present

    Example
    -------
    >>> addLoggingLevel('TRACE', logging.DEBUG - 5)
    >>> logging.getLogger(__name__).setLevel("TRACE")
    >>> logging.getLogger(__name__).trace('that worked')
    >>> logging.trace('so did this')
    >>> logging.TRACE
    5

    """
    if not methodName:
        methodName = levelName.lower()

    if hasattr(logging, levelName):
        return
    if hasattr(logging, methodName):
        return
    if hasattr(logging.getLoggerClass(), methodName):
        return

    # This method was inspired by the answers to Stack Overflow post
    # http://stackoverflow.com/q/2183233/2988730, especially
    # http://stackoverflow.com/a/13638084/2988730
    def logForLevel(self, message, *args, **kwargs):
        if self.isEnabledFor(levelNum):
            self._log(levelNum, message, args, **kwargs)

    def logToRoot(message, *args, **kwargs):
        logging.log(levelNum, message, *args, **kwargs)

    logging.addLevelName(levelNum, levelName)
    setattr(logging, levelName, levelNum)
    setattr(logging.getLoggerClass(), methodName, logForLevel)
    setattr(logging, methodName, logToRoot)


logger = logging.getLogger("cms-bot")


def setup_logging(loglevel):
    addLoggingLevel("TRACE", logging.DEBUG - 5)

    if isinstance(loglevel, int):
        numeric_level = loglevel
    else:
        numeric_level = getattr(logging, loglevel.upper(), None)
        if numeric_level is None:
            raise ValueError(f"Invalid log level: {loglevel}")

    global logger
    logger = logging.getLogger(__name__)
    if not len(logger.handlers):
        logger.setLevel(numeric_level)
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(numeric_level)
        formatter = logging.Formatter("%(filename)s:%(lineno)d [%(levelname)s] %(message)s")
        handler.setFormatter(formatter)
        logger.addHandler(handler)


# =============================================================================
# PYGITHUB PATCHES
# =============================================================================
# These patches fix known bugs in PyGithub. Set to False to disable once fixed upstream.

APPLY_PYGITHUB_PATCHES = True

if APPLY_PYGITHUB_PATCHES:
    try:
        import github.CommitCombinedStatus
        import github.CommitStatus
        import github.PaginatedList

        def _patched_statuses(self):
            """
            Patched statuses property that properly paginates through all statuses.

            The original PyGithub implementation doesn't handle pagination correctly
            for combined status, causing it to miss statuses when there are many.

            :type: list of :class:`CommitStatus`
            """
            return github.PaginatedList.PaginatedList(
                contentClass=github.CommitStatus.CommitStatus,
                requester=self._requester,
                firstUrl=self.url,
                firstParams={},
                headers=None,
                list_item="statuses",
            )

        # Patch the statuses property on CommitCombinedStatus
        # noinspection PyPropertyAccess
        github.CommitCombinedStatus.CommitCombinedStatus.statuses = property(_patched_statuses)
        logger.debug("Applied PyGithub CommitCombinedStatus.statuses patch")

    except Exception as e:
        logger.warning(f"Failed to apply PyGithub patches: {e}")


# =============================================================================
# ENUMS AND CONSTANTS
# =============================================================================


class ApprovalState(Enum):
    """Possible approval states for a file or category."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    STARTED = "started"  # Tests have been triggered but not yet completed


class PRState(Enum):
    """Possible states for a Pull Request."""

    TESTS_PENDING = "tests-pending"
    SIGNATURES_PENDING = "signatures-pending"
    FULLY_SIGNED = "fully-signed"
    MERGED = "merged"


# Cache comment marker - identifies bot cache comments
CACHE_COMMENT_MARKER = CMSBOT_TECHNICAL_MSG + "<!--"
CACHE_COMMENT_END = "-->"

# Maximum size for cache data per comment chunk
# GitHub limit is 65535 chars, but cache is embedded in comment with markers,
# so we limit data portion to 55000 chars (matching old cms-bot behavior)
BOT_CACHE_CHUNK_SIZE = 55000

# Reaction types
REACTION_PLUS_ONE = "+1"
REACTION_MINUS_ONE = "-1"

# File count thresholds
TOO_MANY_FILES_WARN_THRESHOLD = 1500  # Warning level
TOO_MANY_FILES_FAIL_THRESHOLD = 3001  # Hard block level (no override possible)

# Bot command patterns that are reset on new commits
# (code-checks results, CI test results like +1/-1)
# These are only skipped when from bot comments before the latest commit
BOT_COMMANDS_RESET_ON_PUSH = [
    r"^[+-]code-checks$",
    r"^[+-]1$",
]

# Regex patterns for build/test command parameters
WF_PATTERN = r"(?:[a-z][a-z0-9_]+|[1-9][0-9]*(?:\.[0-9]+)?)"
CMSSW_QUEUE_PATTERN = "CMSSW_[0-9]+_[0-9]+_(X|[A-Z][A-Z0-9]+_X|[0-9]+(_[a-zA-Z0-9_]+)?)"
CMSSW_PACKAGE_PATTERN = "[A-Z][a-zA-Z0-9]+(?:/[a-zA-Z0-9]+|)"
ARCH_PATTERN = "[a-z0-9]+_[a-z0-9]+_[a-z0-9]+"
CMSSW_RELEASE_QUEUE_PATTERN = (
    f"(?:{CMSSW_QUEUE_PATTERN}|{ARCH_PATTERN}|{CMSSW_QUEUE_PATTERN}/{ARCH_PATTERN})"
)
RELVAL_OPTS = r"[-][a-zA-Z0-9_.,\s/'-]+"
JENKINS_NODES = r"[a-zA-Z0-9_|&\s()-]+"

CMS_PR_PATTERN = (
    "(?:#[1-9][0-9]*|(?:{cmsorgs})/+[a-zA-Z0-9_-]+#[1-9][0-9]*"
    "|https://+github.com/+(?:{cmsorgs})/+[a-zA-Z0-9_-]+/+pull/+[1-9][0-9]*)".format(
        cmsorgs="|".join(EXTERNAL_REPOS),
    )
)

RE_WF_LIST = re.compile(f"{WF_PATTERN}(,{WF_PATTERN})*")
RE_PR_LIST = re.compile(f"{CMS_PR_PATTERN}(,{CMS_PR_PATTERN})*")
RE_PKG_LIST = re.compile(f"{CMSSW_PACKAGE_PATTERN}(,{CMSSW_PACKAGE_PATTERN})*")
RE_QUEUE = re.compile(CMSSW_RELEASE_QUEUE_PATTERN)
TEST_VERBS = ("build", "test")

CMSSW_BRANCHES_FOR_AUTO_CODE_CHECKS = ["master", "CMSSW_17_1_X"]

CMS_BOT_VERSION = 2
# Layout of the cache payload: 1 = inline "filename::sha" keys, 2 = key table + indexes
CACHE_FORMAT = 2


# GPU flavors (loaded from files)
def _load_gpu_flavors() -> list[str]:
    """Load GPU flavors from configuration files."""
    gpus = []
    base_dir = dirname(__file__)
    for filename in ("gpu_flavors.txt", "gpu_flavors_ondemand.txt"):
        filepath = join(base_dir, filename)
        try:
            with open(filepath, "r") as f:
                gpus.extend(line.strip() for line in f if line.strip())
        except FileNotFoundError:
            pass
    return gpus


ALL_GPUS = _load_gpu_flavors()
ALL_GPU_BRANDS = sorted({gpu.split("_", 1)[0] for gpu in ALL_GPUS})

# Test-related patterns
EXTRA_RELVALS_TESTS = ["threading", "gpu", "high_stats", "nano", "rntuple"]
EXTRA_RELVALS_TESTS_OPTS = "_" + "|_".join(EXTRA_RELVALS_TESTS)
EXTRA_TESTS = (
    "|".join(EXTRA_RELVALS_TESTS)
    + "|hlt_p2_integration|hlt_p2_timing|l1t_dpg|profiling|none|multi_microarchs"
)
SKIP_TESTS = "static|header"
ENABLE_TEST_PTRN = "enable(_tests?)?"

# Multiline comment parameter mapping for 'test parameters:' command
# Format: {key_pattern: [value_pattern, param_name, preserve_spaces?]}
MULTILINE_COMMENTS_MAP: dict[str, list[Any]] = {
    f"(workflow|relval)s?({EXTRA_RELVALS_TESTS_OPTS})?": [
        rf"({WF_PATTERN})(,({WF_PATTERN}))*",
        "MATRIX_EXTRAS",
    ],
    "(workflow|relval)s?_profiling": [
        rf"({WF_PATTERN})(,({WF_PATTERN}))*",
        "PROFILING_WORKFLOWS",
    ],
    "pull_requests?": [
        f"{CMS_PR_PATTERN}(,{CMS_PR_PATTERN})*",
        "PULL_REQUESTS",
    ],
    "full_cmssw|full": ["true|false", "BUILD_FULL_CMSSW"],
    "disable_poison": ["true|false", "DISABLE_POISON"],
    "use_ib_tag": ["true|false", "USE_IB_TAG"],
    "baseline": ["self|default", "USE_BASELINE"],
    "set_env": [r"[A-Z][A-Z0-9_]+(,[A-Z][A-Z0-9_]+)*", "CMSBOT_SET_ENV"],
    "skip_tests?": [rf"({SKIP_TESTS})(,({SKIP_TESTS}))*", "SKIP_TESTS"],
    "dry_run": ["true|false", "DRY_RUN"],
    "jenkins_(slave|node)": [JENKINS_NODES, "RUN_ON_SLAVE"],
    "(arch(itectures?)?|release|release/arch)": [CMSSW_RELEASE_QUEUE_PATTERN, "RELEASE_FORMAT"],
    ENABLE_TEST_PTRN: [
        rf"({EXTRA_TESTS})(,({EXTRA_TESTS}))*",
        "ENABLE_BOT_TESTS",
    ],
    "ignore_tests?": ["build-warnings|clang-warnings", "IGNORE_BOT_TESTS"],
    "container": [
        r"[a-zA-Z][a-zA-Z0-9_-]+/[a-zA-Z][a-zA-Z0-9_-]+(:[a-zA-Z0-9_-]+)?",
        "DOCKER_IMGAGE",
    ],
    "cms-addpkg|addpkg": [
        f"{CMSSW_PACKAGE_PATTERN}(,({CMSSW_PACKAGE_PATTERN}))*",
        "EXTRA_CMSSW_PACKAGES",
    ],
    "build_verbose": ["true|false", "BUILD_VERBOSE"],
    f"(workflow|relval)s?_opt(ion)?s?({EXTRA_RELVALS_TESTS_OPTS}|_input)?": [
        RELVAL_OPTS,
        "EXTRA_MATRIX_ARGS",
        True,
    ],
    f"(workflow|relval)s?_command_opt(ion)?s?({EXTRA_RELVALS_TESTS_OPTS}|_input)?": [
        RELVAL_OPTS,
        "EXTRA_MATRIX_COMMAND_ARGS",
        True,
    ],
    "gpu(_flavor|_type)?s?": [
        f"({'|'.join(itertools.chain(ALL_GPUS, ALL_GPU_BRANDS))})(,({'|'.join(itertools.chain(ALL_GPUS, ALL_GPU_BRANDS))}))*",
        "SELECTED_GPU_TYPES",
    ],
}

# Regex patterns for PR description flags (compiled from cms_static constants)
RE_CMS_BOT_IGNORE = re.compile(CMSBOT_IGNORE_MSG, re.IGNORECASE)
RE_NOTIFY_NO_AT = re.compile(CMSBOT_NO_NOTIFY_MSG, re.IGNORECASE)
RE_IGNORE_CHANGED_FILES = re.compile(
    r"^\s*<cmsbot ignore-changed-files/>\s*$", re.IGNORECASE | re.MULTILINE
)

# Global L2 data cache
_L2_DATA: dict[str, list[dict[str, Any]]] = {}


# =============================================================================
# HELPER FUNCTIONS FOR TEST PARAMETERS
# =============================================================================


def get_prs_list_from_string(pr_string: str, repo_string: str = "") -> list[str]:
    """
    Parse a comma-separated PR string into a list of normalized PR references.

    Args:
        pr_string: Comma-separated PR references
        repo_string: Default repository for bare PR numbers

    Returns:
        List of normalized PR references (org/repo#number format)
    """
    prs = []
    for pr in pr_string.split(","):
        pr = pr.strip()
        if not pr:
            continue
        # Handle full GitHub URLs
        if "/github.com/" in pr:
            pr = pr.split("/github.com/", 1)[-1]
            pr = pr.replace("/pull/", "#").strip("/")
        # Normalize double slashes
        while "//" in pr:
            pr = pr.replace("//", "/")
        # Add repo prefix for bare PR numbers
        if pr.startswith("#"):
            pr = repo_string + pr
        prs.append(pr)
    return prs


def check_ignore_bot_tests(value: str, *_args) -> tuple[str, Optional[str]]:
    """Normalize IGNORE_BOT_TESTS value."""
    return value.upper().replace(" ", ""), None


def check_enable_bot_tests(value: str, *_args) -> tuple[str, Optional[str]]:
    """Normalize ENABLE_BOT_TESTS value, handling 'none' specially."""
    tests = value.upper().replace(" ", "")
    if "NONE" in tests:
        tests = "NONE"
    return tests, None


def check_extra_matrix_args(
    value: str, _repo, _params: dict[str, str], key: str, param: str
) -> tuple[str, Optional[str]]:
    """Handle EXTRA_MATRIX_ARGS with suffix based on key."""
    key_parts = key.split("_")
    if key_parts[-1] in ["input"] + EXTRA_RELVALS_TESTS:
        param = f"{param}_{key_parts[-1].upper().replace('-', '_')}"
    return value, param


def check_extra_matrix_command_args(
    value: str, repo, params: dict[str, str], key: str, param: str
) -> tuple[str, Optional[str]]:
    """Handle EXTRA_MATRIX_COMMAND_ARGS with suffix based on key."""
    # Same logic as check_extra_matrix_args
    return check_extra_matrix_args(value, repo, params, key, param)


def check_matrix_extras(
    value: str, _repo, _params: dict[str, str], key: str, param: str
) -> tuple[str, Optional[str]]:
    """Handle MATRIX_EXTRAS with suffix and sort workflows."""
    key_parts = key.split("_")
    if key_parts[-1] in EXTRA_RELVALS_TESTS:
        param = f"{param}_{key_parts[-1].upper().replace('-', '_')}"
    # Sort workflows
    value = ",".join(sorted(value.split(",")))
    return value, param


def check_pull_requests(value: str, repo, *_args) -> tuple[str, Optional[str]]:
    """Normalize PULL_REQUESTS value."""
    repo_string = repo.full_name if hasattr(repo, "full_name") else str(repo)
    return " ".join(get_prs_list_from_string(value, repo_string)), None


def check_release_format(
    value: str, _repo, params: dict[str, str], *_args
) -> tuple[str, Optional[str]]:
    """Handle RELEASE_FORMAT, extracting architecture if present."""
    release_queue = value
    arch = ""
    if "/" in release_queue:
        release_queue, arch = release_queue.split("/", 1)
    elif re.fullmatch(ARCH_PATTERN, release_queue):
        arch = release_queue
        release_queue = ""
    params["ARCHITECTURE_FILTER"] = arch
    return release_queue, None


# =============================================================================
# L2 DATA MANAGEMENT
# =============================================================================


def read_repo_file(
    repo_config: types.ModuleType,
    repo_file: str,
    default: Any = None,
    is_yaml: bool = True,
) -> Any:
    """
    Read a configuration file from the repository config directory.

    Args:
        repo_config: Repository configuration module
        repo_file: Name of the file to read
        default: Default value if file doesn't exist
        is_yaml: If True, parse as YAML; otherwise parse as JSON

    Returns:
        Parsed file contents or default value
    """
    file_path = join(repo_config.CONFIG_DIR, repo_file)
    contents = default

    if exists(file_path):
        with open(file_path, "r") as f:
            if is_yaml:
                contents = yaml.safe_load(f)
            else:
                contents = json_load(f)
        if not contents:
            contents = default

    return contents


def init_l2_data(
    repo_config: types.ModuleType, cms_repo: bool = True
) -> dict[str, list[dict[str, Any]]]:
    """
    Initialize L2 category membership data.

    Loads L2 membership information from configuration files. For CMS repos,
    reads from l2.json in the config directory. For other repos, uses the
    static CMSSW_L2 mapping.

    Args:
        repo_config: Repository configuration module
        cms_repo: True if this is a CMS repository

    Returns:
        Dict mapping username to list of membership periods
        Each period has: start_date, category, and optionally end_date
    """
    global _L2_DATA

    if _L2_DATA:
        return _L2_DATA

    if cms_repo:
        # Load default L2 data from cmssw_l2/l2.json
        default_l2_path = join(dirname(__file__), "cmssw_l2", "l2.json")
        default_l2_data: dict[str, list[dict[str, Any]]] = {}

        if exists(default_l2_path):
            with open(default_l2_path, "r") as f:
                default_l2_data = json_load(f)

        # Read repo-specific l2.json, falling back to default
        l2_data = read_repo_file(repo_config, "l2.json", default_l2_data, is_yaml=False)

        # For users in CMSSW_L2, ensure their latest period has no end_date
        for user in CMSSW_L2:
            if l2_data.get(user) and "end_date" in l2_data[user][-1]:
                del l2_data[user][-1]["end_date"]
    else:
        # For non-CMS repos, use static CMSSW_L2 mapping
        l2_data = {}
        for user, category in CMSSW_L2.items():
            l2_data[user] = [{"start_date": 0, "category": category}]

    _L2_DATA = l2_data
    return l2_data


def get_watchers(
    context: "PRContext",
    changed_files: list[str],
) -> set[str]:
    """
    Get watchers for the PR based on changed files and categories.

    Watchers are users who want to be notified when certain files or
    categories are modified, but don't have signing permission.

    Args:
        context: PR processing context
        changed_files: List of files changed in the PR

    Returns:
        Set of usernames who should be notified
    """
    watchers: set[str] = set()
    author = context.issue.user.login if context.issue else ""

    # Load file watchers from watchers.yaml
    file_watchers = read_repo_file(context.repo_config, "watchers.yaml", {})

    # Find watchers based on changed files
    for chg_file in changed_files:
        for user, watched_regexps in file_watchers.items():
            if user == author:
                continue
            for regexp in watched_regexps:
                if re.match(f"^{regexp}.*", chg_file):
                    watchers.add(user)
                    break

    # Load category watchers from category-watchers.yaml
    cat_watchers = read_repo_file(context.repo_config, "category-watchers.yaml", {})

    for user, cats in cat_watchers.items():
        if user == author:
            continue
        for cat in cats:
            if cat in context.signing_categories or cat in context.pending_labels:
                logger.debug(f"Added {user} to watch due to category {cat}")
                watchers.add(user)
                break

    # Expand watching groups
    watching_groups = read_repo_file(context.repo_config, "groups.yaml", {})
    expanded_watchers: set[str] = set()

    for watcher in watchers:
        if watcher in watching_groups:
            # This is a group, expand it
            expanded_watchers.update(watching_groups[watcher])
        else:
            expanded_watchers.add(watcher)

    # Remove PR author from watchers
    expanded_watchers.discard(author)

    logger.info(f"Watchers: {', '.join(sorted(expanded_watchers))}")
    return expanded_watchers


# =============================================================================
# LABEL MANAGEMENT
# =============================================================================

# Compiled label patterns (populated by initialize_labels)
_LABEL_PATTERNS: dict[str, list[re.Pattern]] = {}


def initialize_labels(repo_config: types.ModuleType) -> dict[str, list[re.Pattern]]:
    """
    Initialize and compile label patterns for auto-labeling.

    Labels in CMSSW_LABELS map label names to file path patterns.
    This function:
    1. Optionally filters labels based on DPG/POG membership
    2. Compiles string patterns to regex objects

    Args:
        repo_config: Repository configuration module

    Returns:
        Dict mapping label names to lists of compiled regex patterns
    """
    global _LABEL_PATTERNS

    if _LABEL_PATTERNS:
        return _LABEL_PATTERNS

    # Check if DPG/POG filtering is enabled
    check_dpg_pog = getattr(repo_config, "CHECK_DPG_POG", False)
    dpg_pog = get_dpg_pog() if check_dpg_pog else {}

    compiled_labels: dict[str, list[re.Pattern]] = {}

    for label, patterns in CMSSW_LABELS.items():
        # Filter out labels not in DPG/POG or TYPE_COMMANDS if checking is enabled
        if check_dpg_pog and label not in dpg_pog and label not in TYPE_COMMANDS:
            continue

        # Compile patterns
        compiled_patterns = []
        for pattern in patterns:
            if isinstance(pattern, str):
                compiled_patterns.append(re.compile(f"^({pattern}).*$"))
            elif isinstance(pattern, re.Pattern):
                compiled_patterns.append(pattern)
            # Skip invalid pattern types

        compiled_labels[label] = compiled_patterns

    _LABEL_PATTERNS = compiled_labels
    return compiled_labels


def get_labels_for_file(filename: str) -> list[str]:
    """
    Get labels that should be applied based on a filename.

    Args:
        filename: Path to the file

    Returns:
        List of label names that match the file
    """
    matching_labels = []

    for label, patterns in _LABEL_PATTERNS.items():
        for pattern in patterns:
            if pattern.match(filename):
                matching_labels.append(label)
                break  # Only add each label once per file

    return matching_labels


def get_labels_for_pr(context: "PRContext") -> set[str]:
    """
    Get all labels that should be applied to a PR based on its files.

    Args:
        context: PR processing context

    Returns:
        Set of label names to apply
    """
    labels: set[str] = set()
    current_files = context.cache.current_file_versions

    if not current_files:
        return labels

    for fv_key in current_files:
        if fv_key in context.cache.file_versions:
            fv = context.cache.file_versions[fv_key]
            labels.update(get_labels_for_file(fv.filename))

    return labels


def add_nonblocking_labels(changed_files: list[str], pending_labels: set[str]) -> None:
    """
    Add non-blocking labels based on changed files.

    Matches changed files against CMSSW_LABELS patterns and adds matching
    labels to the pending_labels set.

    Args:
        changed_files: List of changed file paths
        pending_labels: Set to populate with labels (modified in place)
    """
    for pkg_file in changed_files:
        for label, patterns in _LABEL_PATTERNS.items():
            for regex in patterns:
                if regex.match(pkg_file):
                    pending_labels.add(label)
                    logger.debug(f"Non-blocking label: {label} for {pkg_file}")
                    break


# =============================================================================
# MILESTONE MANAGEMENT
# =============================================================================


def update_milestone(repo, issue, pr, dry_run: bool = False) -> None:
    """
    Update PR milestone based on target branch.

    Sets the milestone according to RELEASE_BRANCH_MILESTONE mapping.

    Args:
        repo: Repository object
        issue: Issue object
        pr: Pull request object
        dry_run: If True, don't make changes
    """
    milestone_id = RELEASE_BRANCH_MILESTONE.get(pr.base.label.split(":")[1], None)

    if not milestone_id:
        logger.warning("Unable to find a milestone for the given branch")
        return

    if pr.state != "open":
        logger.debug("PR not open, not setting/checking milestone")
        return

    if issue.milestone and issue.milestone.number == milestone_id:
        return

    milestone = repo.get_milestone(milestone_id)
    logger.info(f"Setting milestone to {milestone.title}")

    if dry_run:
        logger.info(f"[DRY RUN] Would set milestone to {milestone.title}")
        return

    issue.edit(milestone=milestone)


# =============================================================================
# DATA CLASSES
# =============================================================================


@dataclass
class FileVersion:
    """
    Tracks a specific version of a file (filename + blob_sha).

    Attributes:
        filename: Path to the file
        blob_sha: SHA of the file blob
        timestamp: When this version was first seen
        categories: L2 categories that own this file
    """

    filename: str
    blob_sha: str
    timestamp: str  # ISO format timestamp
    categories: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """Return the unique key for this file version."""
        return f"{self.filename}::{self.blob_sha}"


@dataclass
class CommentInfo:
    """
    Cached information about a processed comment.

    Attributes:
        timestamp: When the comment was created (ISO format)
        first_line: First non-blank line of comment (for command detection)
        ctype: Command type detected (e.g., '+1', '-1', 'hold', 'test')
        categories: Categories affected by this command
        signed_files: File version keys (filename::sha) at time of signing
        user: Username who made the comment
        locked: If True, comment won't be re-processed even if edited
    """

    timestamp: str
    first_line: str
    ctype: Optional[str] = None
    categories: list[str] = field(default_factory=list)
    signed_files: list[str] = field(default_factory=list)
    user: Optional[str] = None
    locked: bool = False


@dataclass
class Hold:
    """
    Represents a hold placed on a PR.

    Attributes:
        category: L2 category that placed the hold
        user: Username who placed the hold
        comment_id: ID of the comment containing the hold command
    """

    category: str
    user: str
    comment_id: int


@dataclass
class PRFilesSnapshot:
    """
    The PR's file list as of a given head commit / base branch.

    The file list (names, blob SHAs, renames) is a pure function of the head
    commit and the base branch, so as long as both are unchanged the list is
    too, and pr.get_files() (one API call per page of files) can be skipped.

    Attributes:
        head_sha: Head commit SHA the list was taken at
        base_ref: Base branch name the list was taken against
        files: filename -> blob SHA for files that have a blob (as get_pr_files_info)
        extra_names: changed names that are not in `files` (deleted files and
            the previous names of renamed files)
    """

    head_sha: str
    base_ref: str
    files: dict[str, str] = field(default_factory=dict)
    extra_names: list[str] = field(default_factory=list)

    def changed_files(self) -> list[str]:
        """Changed file names, as get_pr_files_info() returns them."""
        return list(self.files) + list(self.extra_names)


_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _encode_sha(sha: str) -> str:
    """Hex blob SHA (40 chars) -> base64 of the raw 20 bytes (28 chars)."""
    if _HEX_SHA_RE.match(sha):
        return base64.b64encode(bytes.fromhex(sha)).decode("ascii")
    return sha  # not a normal git SHA (e.g. in tests): keep as is


def _decode_sha(enc: str) -> str:
    # A base64 encoded 20 byte value is always 28 chars ending in "=" - which
    # a hex SHA (or any sensible SHA-like string) never is.
    if len(enc) == 28 and enc.endswith("="):
        try:
            return base64.b64decode(enc.encode("ascii")).hex()
        except Exception:
            pass
    return enc


def _split_fv_key(key: str) -> Optional[tuple[str, str]]:
    """
    Split "filename::sha" into (filename, sha).

    Returns None for anything else - notably the legacy v1 "filename::commit::sha"
    keys, which must not be taken for file versions (as they never were).
    """
    parts = key.split("::")
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


@dataclass
class BotCache:
    """
    Cache stored in PR comments to avoid repeated API calls.

    Structure matches the JSON format:
    {
        "emoji": { "<comment_id>": "<reaction>" },  # Bot's reactions (source of truth)
        "keys": [ "<filename>::<base64 sha>", ... ],  # each file version key, once
        "fvx": [ [<key index>, "<ts>", [cats]], ... ],  # File versions
        "comments": { "<comment_id>": { "ts": ..., "signed_files": [<key index>], ... } },
        "pf": { "head": ..., "base": ..., "cur": [<key index>], "extra": [...] },  # PR files snapshot
        "version": ... # Bot version at the time of cache creation
    }
    """

    # Bot's reactions on comments (comment_id -> reaction)
    emoji: dict[str, str] = field(default_factory=dict)

    # File versions (filename::sha -> FileVersion info)
    file_versions: dict[str, FileVersion] = field(default_factory=dict)

    # Processed comments (comment_id -> CommentInfo)
    comments: dict[str, CommentInfo] = field(default_factory=dict)

    # Runtime state: current file version keys (filename::sha) for this PR
    current_file_versions: list[str] = field(default_factory=list)

    # PR file list snapshot (see PRFilesSnapshot): lets us skip pr.get_files()
    # when neither the head commit nor the base branch changed since it was taken.
    files_snapshot: Optional["PRFilesSnapshot"] = None

    # Bot version this cache was created with. Defaults to the CURRENT bot
    # version so that a brand-new cache (new PR, or a load-error fallback)
    # is correctly stamped when it's first saved - NOT left as None (which
    # would rely on the "fv"/"commits" key heuristics in from_dict() to be
    # guessed correctly on the *next* load, and could silently mis-detect
    # the version after a future cache format change).
    version: int = field(default=CMS_BOT_VERSION)

    def to_dict(self) -> dict[str, Any]:
        """
        Serialize cache to a dictionary (compact format, "fmt": 2).

        The long "filename::sha" keys would otherwise be repeated for every
        file version, for every comment that signed it, and in the file list
        snapshot. Instead each distinct key is stored once in "keys" (SHAs
        as base64 of the raw bytes) and referenced everywhere else by its
        index. The table is rebuilt from the keys actually in use on every
        save, so it never has holes or stale entries.
        """
        used: set[str] = set(self.file_versions)
        for ci in self.comments.values():
            used.update(ci.signed_files)
        snap = self.files_snapshot
        if snap:
            used.update(f"{name}::{sha}" for name, sha in snap.files.items())
        keys = sorted(used)
        index = {k: i for i, k in enumerate(keys)}

        def enc_key(k: str) -> str:
            parts = _split_fv_key(k)
            return f"{parts[0]}::{_encode_sha(parts[1])}" if parts else k

        data: dict[str, Any] = {
            "emoji": self.emoji.copy(),
            "fmt": CACHE_FORMAT,
            "keys": [enc_key(k) for k in keys],
            "fvx": [
                [index[key], fv.timestamp, fv.categories] for key, fv in self.file_versions.items()
            ],
            "comments": {
                cid: {
                    "ts": ci.timestamp,
                    "first_line": ci.first_line,
                    **({"ctype": ci.ctype} if ci.ctype else {}),
                    **({"cats": ci.categories} if ci.categories else {}),
                    **(
                        {"signed_files": [index[k] for k in ci.signed_files]}
                        if ci.signed_files
                        else {}
                    ),
                    **({"user": ci.user} if ci.user else {}),
                    **({"locked": ci.locked} if ci.locked else {}),
                }
                for cid, ci in self.comments.items()
            },
            "version": self.version,
        }
        if snap:
            data["pf"] = {
                "head": snap.head_sha,
                "base": snap.base_ref,
                "cur": [index[f"{name}::{sha}"] for name, sha in snap.files.items()],
                "extra": list(snap.extra_names),
            }
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BotCache":
        """
        Deserialize cache from dictionary.

        Reads both the compact format ("fmt": 2, see to_dict()) and the older
        format with inline "filename::sha" keys ("fv" dict and string lists
        in "signed_files"); it is always written back in the compact format.
        """
        cache = cls()

        # Load emoji (reactions)
        cache.emoji = {str(k): v for k, v in data.get("emoji", {}).items()}

        compact = "keys" in data
        keys: list[str] = []
        if compact:
            for enc in data["keys"]:
                parts = _split_fv_key(enc)
                keys.append(f"{parts[0]}::{_decode_sha(parts[1])}" if parts else enc)

        def add_fv(key: str, ts: str, cats: list[str]) -> None:
            parts = _split_fv_key(key)
            if parts:
                cache.file_versions[key] = FileVersion(
                    filename=parts[0], blob_sha=parts[1], timestamp=ts, categories=cats
                )

        # Load file versions
        if compact:
            for idx, ts, cats in data.get("fvx", []):
                add_fv(keys[idx], ts, cats)
        else:
            for key, fv_data in data.get("fv", {}).items():
                add_fv(key, fv_data.get("ts", ""), fv_data.get("cats", []))

        # Note: current_file_versions is NOT loaded from cache
        # It's rebuilt from PR files every run by update_file_states()

        # Load comments
        for cid, ci_data in data.get("comments", {}).items():
            signed = ci_data.get("signed_files", [])
            if compact:
                signed = [keys[i] for i in signed]
            cache.comments[str(cid)] = CommentInfo(
                timestamp=ci_data.get("ts", ""),
                first_line=ci_data.get("first_line", ""),
                ctype=ci_data.get("ctype"),
                categories=ci_data.get("cats", []),
                signed_files=signed,
                user=ci_data.get("user"),
                locked=ci_data.get("locked", False),
            )

        # PR file list snapshot (compact format only)
        pf = data.get("pf")
        if compact and pf:
            files: dict[str, str] = {}
            for i in pf.get("cur", []):
                parts = _split_fv_key(keys[i])
                if parts:
                    files[parts[0]] = parts[1]
            cache.files_snapshot = PRFilesSnapshot(
                head_sha=pf.get("head", ""),
                base_ref=pf.get("base", ""),
                files=files,
                extra_names=list(pf.get("extra", [])),
            )

        # Determine cache version. Modern caches store it explicitly; older
        # caches (predating the "version" field) are detected via a
        # structural heuristic ("commits" key => v1, "fv" key => v2).
        cache_version = data.get("version", None)

        if cache_version is None and "commits" in data:
            cache_version = 1

        if cache_version is None and "fv" in data:
            cache_version = 2

        cache.version = cache_version or CMS_BOT_VERSION

        return cache

    def get_cached_reaction(self, comment_id: int) -> Optional[str]:
        """Get the cached reaction for a comment."""
        return self.emoji.get(str(comment_id))

    def set_reaction(self, comment_id: int, reaction: str) -> None:
        """Set the reaction for a comment in cache."""
        self.emoji[str(comment_id)] = reaction


class TestCmdParseError(ValueError):
    """Error raised when parsing build/test command fails."""


@dataclass
class TestCmdResult:
    """Result of parsing a build/test command."""

    verb: str  # 'build' or 'test'
    workflows: list[str] = field(default_factory=list)
    prs: list[str] = field(default_factory=list)
    queue: str = ""
    using: bool = False
    full: str = ""
    addpkg: list[str] = field(default_factory=list)


@dataclass
class TestCmdParam:
    """Definition of a parameter for build/test command parsing."""

    keyword: Union[str, re.Pattern]
    field_name: str
    rx: Union[str, re.Pattern, None] = None
    split_by: Optional[str] = ","
    prev_keyword: Union[str, re.Pattern, None] = None

    def __post_init__(self):
        if isinstance(self.keyword, str):
            self.keyword = re.compile(self.keyword, re.IGNORECASE)
        if isinstance(self.rx, str):
            self.rx = re.compile(self.rx, re.IGNORECASE)
        if isinstance(self.prev_keyword, str):
            self.prev_keyword = re.compile(self.prev_keyword, re.IGNORECASE)


@dataclass
class TestRequest:
    """A request to run tests/build."""

    verb: str  # 'build' or 'test'
    workflows: str = ""  # Comma-separated workflow list
    prs: list[str] = field(default_factory=list)  # Additional PRs to include
    queue: str = ""  # Target queue
    build_full: bool = False  # Build full CMSSW
    extra_packages: str = ""  # Extra packages to add
    triggered_by: str = ""  # Username who triggered
    comment_id: int = 0  # Comment that triggered this

    @property
    def test_key(self) -> str:
        """
        Generate a unique key for this test configuration.

        Used to deduplicate test requests - only one test per unique
        combination of parameters is triggered.
        """
        # Sort PRs and workflows for consistent keys
        sorted_prs = ",".join(sorted(self.prs)) if self.prs else ""
        sorted_workflows = ",".join(sorted(self.workflows.split(","))) if self.workflows else ""
        return f"{self.verb}|{sorted_workflows}|{sorted_prs}|{self.queue}|{self.build_full}|{self.extra_packages}"


@dataclass
class CommandUser:
    login: str
    context: "PRContext"
    timestamp: datetime

    @property
    def is_valid_commenter(self) -> bool:
        return (
            (self.login in TRIGGER_PR_TESTS + [self.context.repo_org])
            or (len(self.user_categories) > 0)
            or self.is_release_manager
            or self.login in self.context.granted_test_rights
        )

    @property
    def is_release_manager(self) -> bool:
        result = False
        if self.context.pr:
            try:
                release_managers = get_release_managers(self.context.pr.base.ref)
                result = self.login in release_managers
            except (AttributeError, KeyError, TypeError) as ex:
                logger.debug(f"Could not check release managers: {ex}")

        return result

    @property
    def user_categories(self) -> list[str]:
        return get_user_l2_categories(self.login, self.timestamp)

    @property
    def is_issue_tracker(self) -> bool:
        return self.login in CMSSW_ISSUES_TRACKERS

    @property
    def is_orp(self) -> bool:
        return self.login in CMSSW_ORP

    @property
    def is_pr_hold_manager(self) -> bool:
        return self.login in PR_HOLD_MANAGERS

    @property
    def is_requestor(self) -> bool:
        return self.login == self.context.issue.user.login

    @property
    def is_cmsbuild_user(self) -> bool:
        return self.login == self.context.cmsbuild_user


# =============================================================================
# CACHE MANAGEMENT
# =============================================================================


def deterministic_hash(s: str) -> int:
    """
    Generate a deterministic hash from a string.

    Unlike Python's built-in hash(), this returns the same value across
    different Python processes (hash randomization doesn't affect it).

    Args:
        s: String to hash

    Returns:
        Integer hash value
    """
    return int(hashlib.sha256(s.encode()).hexdigest()[:15], 16)


def compress_cache(data: str) -> str:
    """Compress cache data using zlib + base64."""
    compressed = zlib.compress(data.encode("utf-8"))
    return base64.b64encode(compressed).decode("ascii")


def decompress_cache(data: str) -> str:
    """Decompress cache data from zlib + base64."""
    compressed = base64.b64decode(data.encode("ascii"))
    return zlib.decompress(compressed).decode("utf-8")


def load_cache_from_comments(comments, dry_run: bool = False) -> Optional[BotCache]:
    """
    Load bot cache from PR issue comments.

    The cache is stored in comments with format:
    '{CMSBOT_TECHNICAL_MSG}<!-- bot cache: {JSON or compressed data} -->'

    The "bot cache: " marker text matches v1's own
    REGEX_COMMITS_CACHE = r"<!-- (?:commits|bot) cache: (.*) -->", so v1 can
    read (and detect the version of) caches written by this bot, and vice
    versa - this matters for the CMS_BOT_VERSION mismatch/restart mechanism.

    Multiple comments may be used if data is large; when they are, EACH
    comment independently carries its own "<!-- bot cache: ... -->" wrapper
    (mirroring v1's prepare_bot_cache/write_bot_cache), so the prefix must be
    stripped from each chunk individually before concatenating them - not
    once from the combined string, which would corrupt multi-chunk caches
    written with an embedded "bot cache: "/"commits cache: " marker.

    Args:
        comments: Iterable of comment objects from the issue/PR (list or dict.values())
        dry_run: If True, don't write cms-bot.properties on a version mismatch
    """
    cache_parts = []

    for comment in comments:
        body = comment.body or ""
        if body.startswith(CACHE_COMMENT_MARKER):
            # Extract the data between markers
            start = len(CACHE_COMMENT_MARKER)
            end = body.rfind(CACHE_COMMENT_END)
            if end > start:
                part = body[start:end].strip()
                # Strip a legacy/v1-style inline prefix from THIS chunk before
                # it's joined with any others (see docstring above).
                for _legacy_prefix in ("bot cache: ", "commits cache: "):
                    if part.startswith(_legacy_prefix):
                        part = part[len(_legacy_prefix) :]
                        break
                cache_parts.append((comment.id, part))

    if not cache_parts:
        logger.debug("No cache found in comments, starting fresh")
        return BotCache()

    # Sort by comment ID to ensure correct order
    cache_parts.sort(key=lambda x: x[0])

    # Combine all parts (each already stripped of its own prefix above)
    combined_data = "".join(part for _, part in cache_parts)

    try:
        # Try to parse as JSON first
        try:
            data = json.loads(combined_data)
        except json.JSONDecodeError:
            # Try decompressing
            decompressed = decompress_cache(combined_data)
            data = json.loads(decompressed)

        logger.debug("Successfully loaded cache from comments")
        cache_version = data.get("version", None)
        if cache_version is None and "commits" in data:
            cache_version = 1
        if cache_version is None and "fv" in data:
            cache_version = 2

        if cache_version is None:
            logger.error("Failed to determine cache version!")
            return None

        if cache_version != CMS_BOT_VERSION:
            logger.error(
                f"Bot version {CMS_BOT_VERSION} doesn't match bot version from cache {cache_version}, restarting job"
            )
            recreate_cms_bot_test_properties(cache_version, dry_run)
            return None

        return BotCache.from_dict(data)

    except Exception as e:
        logger.warning(f"Failed to load cache: {e}, starting fresh")
        return BotCache()


def save_cache_to_comments(issue, comments, cache: BotCache, dry_run: bool = False) -> None:
    """
    Save bot cache to PR issue comments.

    Creates or updates cache comments. Will compress if > chunk size, then split if needed.
    Follows same logic as old cms-bot: compress entire cache first, then chunk.

    Args:
        issue: The issue/PR object (used for creating new comments)
        comments: Iterable of existing comment objects (list or dict.values())
        cache: The cache to save
        dry_run: If True, don't actually save
    """
    # Serialize with compact separators and sorted keys (like old code)
    data = json.dumps(cache.to_dict(), separators=(",", ":"), sort_keys=True)

    # Compress if larger than chunk size (like old dumps_maybe_compress)
    if len(data) > BOT_CACHE_CHUNK_SIZE:
        data = compress_cache(data)

    # Split into chunks if still too large
    chunks = []
    while data:
        chunk, data = data[:BOT_CACHE_CHUNK_SIZE], data[BOT_CACHE_CHUNK_SIZE:]
        chunks.append(chunk)

    # Find existing cache comments
    existing_cache_comments = []
    for comment in comments:
        body = comment.body or ""
        if body.startswith(CACHE_COMMENT_MARKER):
            existing_cache_comments.append(comment)

    # Update or create comments
    for i, chunk in enumerate(chunks):
        comment_body = f"{CACHE_COMMENT_MARKER} bot cache: {chunk} {CACHE_COMMENT_END}"

        if i < len(existing_cache_comments):
            # Check if content actually changed
            old_body = existing_cache_comments[i].body or ""
            if old_body == comment_body:
                logger.debug(f"Cache comment {i + 1}/{len(chunks)} unchanged, skipping")
                continue
            # Update existing comment
            if dry_run:
                logger.info(f"[DRY RUN] Would update cache comment {i + 1}/{len(chunks)}")
                logger.debug(f"Old body: {old_body}")
                logger.debug(f"New body: {comment_body}")
            else:
                existing_cache_comments[i].edit(comment_body)
                logger.debug(f"Updated cache comment {i + 1}/{len(chunks)}")
        else:
            # Create new comment
            if dry_run:
                logger.info(f"[DRY RUN] Would create cache comment {i + 1}/{len(chunks)}")
            else:
                issue.create_comment(comment_body)
                logger.debug(f"Created cache comment {i + 1}/{len(chunks)}")

    # Delete additional cache comments if new cache is smaller
    for i, comment in enumerate(existing_cache_comments[len(chunks) :], start=len(chunks)):
        if dry_run:
            logger.info(
                f"[DRY RUN] Would delete extra cache comment {i + 1 - len(chunks)}/{len(existing_cache_comments) - len(chunks)}"
            )
        else:
            logger.debug(
                f"Deleting extra cache comment {i + 1 - len(chunks)}/{len(existing_cache_comments) - len(chunks)}"
            )
            comment.delete()


# =============================================================================
# CODE OWNERSHIP FUNCTIONS (Stubs - to be provided externally)
# =============================================================================


def file_to_package(repo_config: types.ModuleType, filename: str) -> str:
    """
    Convert a file path to its package name.

    Uses repo_config.file2Package if available, otherwise extracts
    the first two path components (e.g., "Subsystem/Package").

    Args:
        repo_config: Repository configuration module
        filename: Path to the file

    Returns:
        Package name
    """
    try:
        return repo_config.file2Package(filename)
    except AttributeError:
        # file2Package not defined in repo_config - use default
        pass
    except Exception as e:
        # Log unexpected exceptions
        logger.warning(f"file2Package failed for {filename}: {e}")

    # Default: extract first two path components
    parts = filename.split("/")
    if len(parts) >= 2:
        return "/".join(parts[0:2])
    return filename


# Categories that are legacy for the PR/issue being processed (see set_legacy_categories()).
_LEGACY_CATEGORIES_IN_EFFECT: set[str] = set()


def legacy_categories_at(repo_config: types.ModuleType, created_at: Any) -> set[str]:
    """
    Categories that were already legacy when the PR/issue was created.

    repo_config.LEGACY_CATEGORIES maps a category name to the datetime from which it is
    legacy. Only PRs/issues created after that moment are affected (as in v1): older ones
    keep requiring signatures for the category.
    """
    legacy = getattr(repo_config, "LEGACY_CATEGORIES", None) or {}
    if not legacy or created_at is None:
        return set()
    try:
        created = ensure_tz_aware(created_at)
        return {cat for cat, since in legacy.items() if created > ensure_tz_aware(since)}
    except (AttributeError, TypeError):
        return set()


def set_legacy_categories(repo_config: types.ModuleType, created_at: Any) -> None:
    """Select the legacy categories to ignore while processing the current PR/issue."""
    global _LEGACY_CATEGORIES_IN_EFFECT
    _LEGACY_CATEGORIES_IN_EFFECT = legacy_categories_at(repo_config, created_at)
    for cat in sorted(_LEGACY_CATEGORIES_IN_EFFECT):
        logger.info(f"Ignoring legacy category {cat}")


def get_cmssw_categories() -> dict[str, list[str]]:
    """CMSSW_CATEGORIES (category -> packages) without the legacy categories."""
    return {
        cat: packages
        for cat, packages in CMSSW_CATEGORIES.items()
        if cat not in _LEGACY_CATEGORIES_IN_EFFECT
    }


def get_package_categories(package: str) -> list[str]:
    """
    Get L2 categories responsible for a package.

    Uses CMSSW_CATEGORIES from categories module.

    Args:
        package: Package name (e.g., "RecoTracker/PixelSeeding")

    Returns:
        List of category names responsible for this package
    """
    # CMSSW_CATEGORIES maps category -> list of packages
    # We need to invert this to find categories for a package
    categories = []
    for category, packages in get_cmssw_categories().items():
        if package in packages:
            categories.append(category)

    return categories


def detect_new_packages(context: "PRContext") -> list[str]:
    """
    Detect packages that don't have a category assigned.

    This is only relevant for cmssw_repo. If new packages are found,
    adds 'new-package' to context.signing_categories.

    Args:
        context: PR processing context

    Returns:
        List of new package names (packages without categories)
    """
    if not context.cmssw_repo:
        return []

    if not context.packages:
        return []

    # Build list of all packages that have categories assigned
    # (from the values of CMSSW_CATEGORIES, not keys)
    all_known_packages: set[str] = set()
    for category_packages in get_cmssw_categories().values():
        all_known_packages.update(category_packages)

    # Find packages without categories
    new_packages = []
    for pkg in context.packages:
        pkg_cats = get_package_categories(pkg)
        if not pkg_cats and pkg not in all_known_packages:
            new_packages.append(pkg)

    # Add new-package signing category if there are new packages
    if new_packages:
        context.signing_categories.add("new-package")
        logger.info(f"New packages detected: {new_packages}")

    return new_packages


def get_file_l2_categories(repo_config: types.ModuleType, filename: str) -> list[str]:
    """
    Determine L2 categories for a file based on its path.

    For CMSSW-style repos: file → package → categories (two-stage)
    For other repos: Returns empty list (relies on manual 'assign' command)

    The repo is considered CMSSW-style if it has a file2Package method
    or if CMSSW_CATEGORIES contains mappings.

    Unlike user L2 membership (which is time-based, see get_user_l2_categories),
    the file->category mapping itself isn't tracked over time: whatever
    CMSSW_CATEGORIES says at the moment a file version is first seen is what
    gets frozen into that FileVersion's categories in the bot cache - it's
    never recomputed for that same filename::sha later.

    Args:
        repo_config: Repository configuration module
        filename: Path to the file

    Returns:
        List of L2 category names that own this file (empty if manual assignment required)
    """
    # Check if this repo uses automatic category assignment
    has_file2package = hasattr(repo_config, "file2Package")
    has_category_mappings = bool(get_cmssw_categories())

    if not has_file2package and not has_category_mappings:
        # This repo relies on manual assignment via 'assign' command
        return []

    # Two-stage process: file → package → categories
    package = file_to_package(repo_config, filename)
    categories = get_package_categories(package)

    return categories


def get_user_l2_categories(username: str, timestamp: datetime) -> list[str]:
    """
    Determine which L2 categories a user belongs to at a given time.

    Uses the global L2 data loaded by init_l2_data(). Matches v1's equivalent
    get_commenter_categories(commenter, comment_date): no repo_config here
    either - by the time this is called, init_l2_data() has already used it
    once to populate the global _L2_DATA / static CMSSW_L2 fallback.

    Args:
        username: GitHub username
        timestamp: Point in time to check membership

    Returns:
        List of L2 category names the user belongs to
    """
    if not _L2_DATA:
        # Fallback to static CMSSW_L2 if L2 data not initialized
        cat = CMSSW_L2.get(username)
        if cat is None:
            return []
        # Handle case where cat might be a list or string
        if isinstance(cat, list):
            return cat
        return [cat]

    if username not in _L2_DATA:
        return []

    # Find categories active at the given timestamp
    ts_epoch = timestamp if isinstance(timestamp, (int, float)) else timestamp.timestamp()

    for period in _L2_DATA[username]:
        start_date = period.get("start_date", 0)
        end_date = period.get("end_date")

        # Check if timestamp falls within this period
        if ts_epoch < start_date:
            return []

        if end_date is None or ts_epoch < end_date:
            cat = period.get("category", [])
            # Ensure we always return list[str], not list[list[str]]
            if isinstance(cat, str):
                return [cat]
            if isinstance(cat, list):
                # Flatten if nested
                result = []
                for c in cat:
                    if isinstance(c, list):
                        result.extend(c)
                    else:
                        result.append(c)
                return result
            return []

    return []


def get_category_l2s(category: str, timestamp: datetime) -> list[str]:
    """
    Get the L2 signers for a specific category at a given time.

    Uses the same L2 membership data source as signature authorization
    (_L2_DATA, loaded by init_l2_data() and consulted via
    get_user_l2_categories()) rather than reading the static CMSSW_L2
    mapping directly. This keeps "who gets mentioned/notified for this
    category" always consistent with "who is actually authorized to sign
    it", and lets tests override L2 membership (via _L2_DATA) the same way
    they do for signature checks - reading CMSSW_L2 directly bypassed that
    entirely, both in production (it could disagree with time-based l2.json
    data) and in tests (real CMSSW_L2 membership would leak in, regardless
    of any test-local L2 fixture).

    Args:
        category: Category name
        timestamp: Timestamp for time-based L2 lookup

    Returns:
        List of usernames who are L2 for this category
    """
    usernames = _L2_DATA.keys() if _L2_DATA else CMSSW_L2.keys()

    return [
        username
        for username in usernames
        if category in get_user_l2_categories(username, timestamp)
    ]


def get_package_category(repo_config: types.ModuleType, package: str) -> Optional[str]:
    """
    Map a package name to its primary category.

    First checks repo_config.PACKAGE_CATEGORIES for explicit mapping,
    then falls back to CMSSW_CATEGORIES lookup.

    Args:
        repo_config: Repository configuration module
        package: Package name

    Returns:
        Category name or None if not found
    """
    # First check repo-specific mapping
    package_map = getattr(repo_config, "PACKAGE_CATEGORIES", {})
    if package in package_map:
        return package_map.get(package)

    # Fallback to CMSSW_CATEGORIES
    categories = get_package_categories(package)
    return categories[0] if categories else None


@dataclass
class SigningChecks:
    """
    Required signing checks for a PR.

    Attributes:
        pre_checks: Categories required before running tests (reset on every commit)
        extra_checks: Categories required before merging (reset on every commit)
    """

    pre_checks: list[str] = field(default_factory=list)
    extra_checks: list[str] = field(default_factory=list)


def get_signing_checks(context: "PRContext") -> SigningChecks:
    """
    Determine required signing checks based on repository and target branch.

    This centralizes the logic for determining which categories require signatures
    based on the repository type and target branch.

    Check requirements by repository:

    | Repository           | code-checks | orp | externals | tests |
    |----------------------|-------------|-----|-----------|-------|
    | cms-sw/cmssw (master)| PRE         | EXT | -         | EXT   |
    | cms-sw/cmssw (fwport)| PRE         | EXT | -         | EXT   |
    | cms-sw/cmssw (other) | -           | EXT | -         | EXT   |
    | cms-sw/cmsdist       | -           | EXT | EXT       | EXT*  |
    | cms-data/*           | -           | EXT | EXT       | EXT*  |
    | cms-externals/*      | -           | EXT | EXT       | EXT*  |
    | Non-CMS repos        | -           | -   | -         | EXT   |

    PRE = pre_check (required before tests)
    EXT = extra_check (required before merge)
    * = only if repo is in VALID_CMS_SW_REPOS_FOR_TESTS

    Args:
        context: PR processing context

    Returns:
        SigningChecks with pre_checks and extra_checks lists
    """
    # Issues have no pre/extra checks (no tests, code-checks, orp, externals):
    # only manually assigned categories (`assign`) need signatures.
    if not context.is_pr:
        return SigningChecks()

    pre_checks: list[str] = []
    extra_checks: list[str] = []

    # Use PRContext properties for repo info
    repo_name = context.repo_name
    repo_org = context.repo_org
    target_branch = context.target_branch

    # Determine repo type using PRContext properties
    is_cmssw = context.cmssw_repo
    is_cmsdist = context.cmsdist_repo
    is_cms_org = context.cms_repo
    is_cms_data = repo_org == "cms-data"
    is_cms_externals = repo_org == "cms-externals"

    if is_cmssw:
        # cms-sw/cmssw repository
        # Check if target branch requires code-checks (master or forward-port branch)
        needs_code_checks = False
        if target_branch in CMSSW_BRANCHES_FOR_AUTO_CODE_CHECKS:
            needs_code_checks = True
        else:
            # Check forward-ports map for this branch
            try:
                fwports = forward_ports_map.GIT_REPO_FWPORTS.get("cmssw", {})
                if target_branch in fwports.get(CMSSW_DEVEL_BRANCH, []):
                    needs_code_checks = True
            except (AttributeError, KeyError, TypeError) as e:
                logger.debug(f"Could not check forward-ports map: {e}")

        if needs_code_checks:
            pre_checks.append("code-checks")

        extra_checks.extend(["orp", "tests"])

    elif is_cmsdist or is_cms_data or is_cms_externals:
        # cms-sw/cmsdist, cms-data/*, cms-externals/* repositories
        extra_checks.append("orp")
        extra_checks.append("externals")

        # tests only if in VALID_CMS_SW_REPOS_FOR_TESTS
        if repo_name in VALID_CMS_SW_REPOS_FOR_TESTS:
            extra_checks.append("tests")

    elif is_cms_org:
        # Other CMS organization repos (cms-sw/* except cmssw/cmsdist)
        extra_checks.append("orp")
        extra_checks.append("externals")

        # tests only if in VALID_CMS_SW_REPOS_FOR_TESTS
        if repo_name in VALID_CMS_SW_REPOS_FOR_TESTS:
            extra_checks.append("tests")

    else:
        # Non-CMS repos - only tests required
        extra_checks.append("tests")

    return SigningChecks(pre_checks=pre_checks, extra_checks=extra_checks)


# =============================================================================
# COMMAND REGISTRY WITH DECORATOR SUPPORT
# =============================================================================


@dataclass
class Command:
    """
    Definition of a bot command.

    Attributes:
        name: Command identifier
        pattern: Regex pattern to match the command
        handler: Function to execute when command matches.
                 Returns True for success, False for failure, or None to indicate
                 the command doesn't apply (allows fallthrough to other commands).
        acl: Access control (list of allowed users, L2 categories, or callback)
        description: Human-readable description
        pr_only: If True, command is only valid for PRs (not issues)
        reset_on_push: If True, command is skipped if comment is before latest commit
    """

    name: str
    pattern: re.Pattern
    handler: Callable[..., Optional[bool]]
    acl: Optional[Union[Iterable[str], Callable[..., bool]]] = None
    description: str = ""
    pr_only: bool = False
    reset_on_push: bool = False


class CommandRegistry:
    """Registry for all bot commands with decorator support."""

    def __init__(self):
        self.commands: list[Command] = []

    def register(
        self,
        name: str,
        pattern: str,
        handler: Callable[..., bool],
        acl: Optional[Union[Iterable[str], Callable[..., bool]]] = None,
        description: str = "",
        pr_only: bool = False,
        reset_on_push: bool = False,
    ) -> None:
        """Register a new command."""
        self.commands.append(
            Command(
                name=name,
                pattern=re.compile(pattern, re.IGNORECASE),
                handler=handler,
                acl=acl,
                description=description,
                pr_only=pr_only,
                reset_on_push=reset_on_push,
            )
        )

    def command(
        self,
        name: str,
        pattern: str,
        acl: Optional[Union[Iterable[str], Callable[..., bool]]] = None,
        description: str = "",
        pr_only: bool = False,
        reset_on_push: bool = False,
    ) -> Callable[[Callable[..., Optional[bool]]], Callable[..., Optional[bool]]]:
        r"""
        Decorator to register a command handler.

        Usage:
            @registry.command("approve", r"^\+1$|^\+(\w+)$", description="Approve PR")
            def handle_approve(context, match, comment) -> Optional[bool]:
                # ... handler logic ...
                return True  # Success, False = failure, None = fallthrough

        Args:
            name: Command identifier
            pattern: Regex pattern to match
            acl: Access control specification
            description: Human-readable description
            pr_only: If True, command only applies to PRs
            reset_on_push: If True, command is skipped if comment is before latest commit

        Returns:
            Decorator function
        """

        def decorator(func: Callable[..., Optional[bool]]) -> Callable[..., Optional[bool]]:
            @wraps(func)
            def wrapper(*args, **kwargs) -> Optional[bool]:
                return func(*args, **kwargs)

            self.register(name, pattern, wrapper, acl, description, pr_only, reset_on_push)
            return wrapper

        return decorator

    def find_commands(
        self, text: str, is_pr: bool = True
    ) -> Generator[tuple[Command, re.Match], None, None]:
        """
        Find all commands matching the given text.

        Yields commands in registration order, allowing handlers to return None
        to indicate fallthrough to the next matching command.

        Args:
            text: Command text to match
            is_pr: True if this is a PR, False if it's an Issue

        Yields:
            Tuple of (Command, Match) for each matching command
        """
        for command in self.commands:
            # Skip PR-only commands when processing issues
            if command.pr_only and not is_pr:
                continue
            match = command.pattern.match(text)
            if match:
                yield command, match


# Global command registry - commands register themselves via decorators
_global_registry = CommandRegistry()


def command(
    name: str,
    pattern: str,
    acl: Optional[Union[Iterable[str], Callable[[CommandUser], bool]]] = None,
    description: str = "",
    pr_only: bool = False,
    reset_on_push: bool = False,
) -> Callable[[Callable[..., Optional[bool]]], Callable[..., Optional[bool]]]:
    r"""
    Module-level decorator to register commands.

    Usage:
        @command("approve", r"^\+1$|^\+(\w+)$", description="Approve PR", pr_only=True)
        def handle_approve(context, match, comment) -> Optional[bool]:
            return True  # Success, False = failure, None = fallthrough
    """
    return _global_registry.command(name, pattern, acl, description, pr_only, reset_on_push)


def get_global_registry() -> CommandRegistry:
    """Get the global command registry."""
    return _global_registry


# =============================================================================
# COMMAND PREPROCESSING
# =============================================================================


def preprocess_command(line: str, cmsbuild_user: Optional[str] = None) -> tuple[str, bool]:
    """
    Preprocess a command line according to specification.

    - Normalize whitespace
    - Remove spaces around commas
    - Strip leading/trailing whitespace
    - Remove @cmsbuild_user and 'please' prefixes

    Args:
        line: The command line to preprocess
        cmsbuild_user: The bot username (for @mention detection)

    Returns:
        Tuple of (preprocessed_line, bot_was_mentioned)
    """
    # Normalize whitespace
    line = " ".join(line.split())

    # Remove spaces around commas
    line = re.sub(r"\s*,\s*", ",", line)

    # Strip leading/trailing whitespace
    line = line.strip()

    # Check if bot was mentioned and remove prefix
    _cmsbuild_user = cmsbuild_user or "cmsbuild"
    bot_pattern = rf"^(@?{re.escape(_cmsbuild_user)}\s?[,]*\s?)?(please\s?[,]*\s?)?"
    match = re.match(bot_pattern, line, flags=re.IGNORECASE)
    bot_mentioned = bool(match and match.group(1))
    line = re.sub(bot_pattern, "", line, flags=re.IGNORECASE)

    return line, bot_mentioned


def extract_command_line(
    comment_body: str, cmsbuild_user: Optional[str] = None
) -> tuple[Optional[str], bool]:
    """
    Extract the first non-blank line from a comment for command parsing.

    Args:
        comment_body: The comment body text
        cmsbuild_user: The bot username (for @mention detection)

    Returns:
        Tuple of (command_line, bot_was_mentioned)
    """
    if not comment_body:
        return None, False

    for line in comment_body.split("\n"):
        stripped = line.strip()
        if stripped:
            return preprocess_command(stripped, cmsbuild_user)
    return None, False


# =============================================================================
# PR DESCRIPTION PARSING
# =============================================================================


def should_ignore_issue(repo_config: types.ModuleType, repo: Any, issue: Any) -> bool:
    """
    Check if issue/PR should be ignored based on various criteria.

    Returns True if:
    1. Issue number is in IGNORE_ISSUES config
    2. Issue number is in repo-specific IGNORE_ISSUES[repo.full_name]
    3. Issue title matches BUILD_REL pattern (release build issues)
    4. First line of body matches <cms-bot></cms-bot> or CMSBOT_IGNORE_MSG

    Args:
        repo_config: Repository configuration module
        repo: Repository object
        issue: Issue/PR object

    Returns:
        True if issue should be ignored, False otherwise
    """
    # Check IGNORE_ISSUES config
    ig_issues = getattr(repo_config, "IGNORE_ISSUES", {})

    # Check if issue number is directly in IGNORE_ISSUES
    if issue.number in ig_issues:
        return True

    # Check if issue number is in repo-specific ignore list
    repo_full_name = repo.full_name if hasattr(repo, "full_name") else ""
    if repo_full_name in ig_issues and issue.number in ig_issues[repo_full_name]:
        return True

    # Check if title matches BUILD_REL pattern (release build issues)
    if issue.title and re.match(BUILD_REL, issue.title):
        return True

    # Check if body has ignore marker anywhere
    if issue.body:
        try:
            if RE_CMS_BOT_IGNORE.search(issue.body):
                return True
        except (AttributeError, TypeError):
            # issue.body may be None or not a string
            pass

    return False


def should_notify_without_at(pr_body: str) -> bool:
    """
    Check if notifications should omit @ symbol.

    Returns True if body contains <notify></notify> anywhere.
    """
    if not pr_body:
        return False
    return bool(RE_NOTIFY_NO_AT.search(pr_body))


def should_ignore_zero_changed_files(pr_body: str) -> bool:
    """
    Skip check for number of files changed by a PR - sometimes GitHub will
    report 0 changed files for big PRs (8000+ changed files)

    Returns True if body contains <cmsbot ignore-changed-files/> anywhere.
    """

    if not pr_body:
        return False
    return bool(RE_IGNORE_CHANGED_FILES.search(pr_body))


# =============================================================================
# PR CONTEXT
# =============================================================================


@dataclass
class PRContext:
    """
    Context for processing a PR or Issue.

    Holds all state needed during PR/Issue processing.
    """

    repo_config: types.ModuleType  # Repository configuration module
    gh: Any  # GitHub instance
    repo: Any  # Repository
    issue: Any  # Issue/PR
    pr: Optional[Any]  # PullRequest (None for issues)
    cache: BotCache
    command_registry: CommandRegistry
    dry_run: bool
    cmsbuild_user: Optional[str]

    # Flag to indicate if this is a PR or Issue
    is_pr: bool = True

    # Comments fetched once at the start of processing
    # Dict mapping comment_id -> comment object for O(1) lookups
    comments: dict[int, Any] = field(default_factory=dict)

    # Last commit (by date) - used for timestamp comparison and status creation
    # We don't need all commits, just the latest one for reset_on_push logic
    _last_commit: Optional[Any] = field(default=None, repr=False)

    # Commit statuses cache for head commit (context -> status)
    _commit_statuses: Optional[dict[str, Any]] = field(default=None, repr=False)

    # Pending commit status updates - executed at end of process_pr
    # Dict mapping context_name -> (sha, state, description, target_url)
    # Using dict ensures last update wins for each context
    pending_status_updates: dict[str, tuple[str, str, str, str]] = field(
        default_factory=dict, repr=False
    )

    # Processing state
    messages: list[str] = field(default_factory=list)
    should_merge: bool = False
    merged: bool = False  # the PR was actually merged by this run
    should_reopen: bool = False  # Reopen the issue/PR
    must_close: bool = False  # PR should be closed (e.g., closed branch)
    abort_comment: Optional[Any] = None  # Comment that requested abort (None = no abort)
    tests_to_run: list[Any] = field(default_factory=list)  # List of TestRequest objects
    holds: list[Hold] = field(default_factory=list)  # Active holds on the PR
    pending_labels: set[str] = field(default_factory=set)  # Labels to add
    pending_labels_to_remove: set[str] = field(
        default_factory=set
    )  # Labels to remove (from type command)
    signing_categories: set[str] = field(default_factory=set)  # Categories requiring signatures
    manually_assigned_categories: set[str] = field(
        default_factory=set
    )  # Categories assigned via 'assign' command

    # Categories newly required / no longer required this run (files added/reverted),
    # used when building the "PR updated" notification message
    new_categories: set[str] = field(default_factory=set, repr=False)
    removed_categories: set[str] = field(default_factory=set, repr=False)

    packages: set[str] = field(default_factory=set)  # Packages touched by PR
    test_params: dict[str, str] = field(default_factory=dict)  # Parameters from 'test parameters:'
    granted_test_rights: set[str] = field(default_factory=set)  # Users granted test rights

    # Test parameters status tracking
    test_params_comment_id: Optional[int] = None  # Comment ID that last set test params
    test_params_comment_url: Optional[str] = None  # HTML URL of the comment
    test_params_errors: Optional[str] = None  # Error message if any

    # Pending build/test command - processed after all comments are seen
    # Only the LAST command is kept (build and test share same slot - last one wins)
    # This is because build and test write to the same properties file
    # Tuple of (comment, parsed_result) or None
    pending_build_test_command: Optional[tuple[Any, Any]] = None

    # State of the LAST valid build/test command, used for the "requires-external"
    # label. Unlike pending_build_test_command it is NOT cleared by an abort (v1 behaviour).
    last_build_test_is_build: bool = False
    last_build_test_prs: list[str] = field(default_factory=list)

    # Code checks
    code_checks_requested: bool = False
    code_checks_tool_conf: Optional[str] = None
    code_checks_apply_patch: bool = False

    # Test overrides
    ignore_tests_rejected: Optional[str] = None  # Reason for ignoring test rejection
    ignore_file_count: bool = False  # Override file count warning (+file-count accepted)
    warned_too_many_files: bool = False  # Bot has already warned about files

    # Backport info
    backport_of: Optional[str] = None  # PR number this is a backport of

    # Repository info - only _repo_name and _repo_org are stored
    _repo_name: str = ""
    _repo_org: str = ""
    create_test_property: bool = False  # Should create test properties?

    # PR description flags
    _notify_without_at: bool = False  # If True, don't use @ when mentioning users

    @property
    def notify_without_at(self) -> bool:
        return self._notify_without_at or self.is_draft

    @notify_without_at.setter
    def notify_without_at(self, value: bool) -> None:
        self._notify_without_at = value

    # Message tracking (to avoid duplicate bot messages)
    posted_messages: set[str] = field(default_factory=set)  # Message keys already posted

    # Pending bot comments to post at end of processing
    # List of (message, message_key, comment_id) tuples
    pending_bot_comments: list[tuple[str, str, Optional[int]]] = field(default_factory=list)

    # Welcome message tracking
    welcome_message_posted: bool = False  # True if welcome message was posted

    # Watchers for this PR
    watchers: set[str] = field(default_factory=set)  # Users watching files/categories

    # PR files with blob SHAs (cached from pr.get_files(), see get_pr_files_with_sha())
    _pr_files_with_sha: Optional[dict[str, str]] = field(default=None, repr=False)

    @property
    def repo_name(self) -> str:
        """Get repository name."""
        if self._repo_name:
            return self._repo_name
        return self.repo.name if self.repo else ""

    @repo_name.setter
    def repo_name(self, value: str) -> None:
        self._repo_name = value

    @property
    def repo_org(self) -> str:
        """Get repository organization."""
        if self._repo_org:
            return self._repo_org
        if self.repo and hasattr(self.repo.owner, "login"):
            return self.repo.owner.login
        return ""

    @repo_org.setter
    def repo_org(self, value: str) -> None:
        self._repo_org = value

    @property
    def cmssw_repo(self) -> bool:
        """Check if this is the main CMSSW repo."""
        return self.repo_name == GH_CMSSW_REPO

    @property
    def cmsdist_repo(self) -> bool:
        """Check if this is the CMSDIST repo."""
        return self.repo_name == GH_CMSDIST_REPO

    @property
    def cms_repo(self) -> bool:
        """Check if this is a CMS organization repo."""
        return self.repo_org in EXTERNAL_REPOS

    @property
    def external_repo(self) -> bool:
        """Check if this is an external repo."""
        return self.repo_name != CMSSW_REPO_NAME and self.repo_org in EXTERNAL_REPOS

    @property
    def is_draft(self) -> bool:
        """Check if PR is in draft state."""
        if self.pr and hasattr(self.pr, "draft"):
            return self.pr.draft
        return False

    @property
    def repo_full_name(self) -> str:
        """Get full repository name (org/repo)."""
        if self.repo and hasattr(self.repo, "full_name"):
            return self.repo.full_name
        return f"{self.repo_org}/{self.repo_name}"

    @property
    def target_branch(self) -> str:
        """Get target branch for PR (empty string for issues)."""
        if self.pr and hasattr(self.pr, "base") and hasattr(self.pr.base, "ref"):
            return self.pr.base.ref
        return ""

    @property
    def last_commit(self) -> Optional[Any]:
        """Get the last (most recent) commit in the PR."""
        return self._last_commit

    def get_pr_files_with_sha(self) -> dict[str, str]:
        """
        Get PR files mapped to their blob SHAs, with caching.

        process_pr() pre-populates the cache (via get_pr_files_info(), which
        also returns the plain changed-files list in the same API call), but
        anything called before that - or for repos where it isn't - can still
        get a correct answer here, fetched on demand.

        Returns:
            Dict mapping filename to blob SHA
        """
        if self._pr_files_with_sha is None:
            self._pr_files_with_sha = load_pr_files_info(self)[0]
        return self._pr_files_with_sha

    def get_commit_statuses(self) -> dict[str, Any]:
        """
        Get commit statuses for the head commit as a dict, with caching.

        Uses the combined status API which returns only the latest status
        for each context, not the full history.

        Returns:
            Dict mapping status context name to status object

        Raises:
            No exceptions raised - returns empty dict on failure
        """
        # Return cached statuses if available
        if self._commit_statuses is not None:
            return self._commit_statuses

        # Get head commit SHA
        sha = None
        try:
            sha = self.pr.head.sha if self.pr else None
        except AttributeError as e:
            # pr.head or pr.head.sha not available
            logger.debug(f"Could not get PR head SHA: {e}")
            if self.last_commit:
                sha = self.last_commit.sha

        if not sha:
            logger.debug("No commit SHA available for status lookup")
            return {}

        # Fetch combined status from API
        try:
            # Use last_commit if it matches, otherwise fetch from API
            if self.last_commit and self.last_commit.sha == sha:
                commit = self.last_commit
            else:
                commit = self.repo.get_commit(sha)

            # Use get_combined_status() which returns latest status per context
            # For MockCommit, get_statuses() already returns from CommitCombinedStatus
            if hasattr(commit, "get_combined_status"):
                combined = commit.get_combined_status()
                statuses_list = list(combined.statuses)
            elif hasattr(commit, "get_statuses"):
                # Fallback for mocks - get_statuses() loads from CommitCombinedStatus
                statuses_list = list(commit.get_statuses())
            else:
                logger.warning("Commit object has no get_combined_status or get_statuses method")
                statuses_list = []

            # Convert to dict keyed by context
            self._commit_statuses = {s.context: s for s in statuses_list}
            return self._commit_statuses
        except AttributeError as e:
            # Possible causes:
            # - commit.get_combined_status() doesn't exist
            # - combined.statuses doesn't exist
            # - status object missing .context attribute
            logger.warning(f"AttributeError fetching commit statuses for {sha}: {e}")
            self._commit_statuses = {}
            return {}
        except (TypeError, ValueError) as e:
            # Possible causes:
            # - Invalid SHA format
            # - Malformed status data
            logger.warning(f"Data error fetching commit statuses for {sha}: {e}")
            self._commit_statuses = {}
            return {}
        except Exception as e:
            # Catch-all for network errors, API errors, rate limiting, etc.
            # Common exceptions from PyGithub:
            # - GithubException (API errors, 404, 403, etc.)
            # - RateLimitExceededException
            # - BadCredentialsException
            # - UnknownObjectException (commit not found)
            logger.error(
                f"Unexpected error fetching commit statuses for {sha}: {type(e).__name__}: {e}"
            )
            self._commit_statuses = {}
            return {}

    def get_commit_status(self, context_name: str) -> Optional[Any]:
        """
        Get a specific commit status by context name.

        Args:
            context_name: The status context (e.g., "bot/123/jenkins")

        Returns:
            Status object or None if not found
        """
        statuses = self.get_commit_statuses()
        return statuses.get(context_name)

    def queue_status_update(
        self,
        state: str,
        description: str,
        context_name: str,
        target_url: str = "",
        sha: Optional[str] = None,
    ) -> None:
        """
        Queue a commit status update to be executed at end of processing.

        The status cache is NOT updated here - it remains frozen to the state
        at the beginning of processing. This ensures consistent behavior within
        a single processing run. Status changes will take effect on the next
        bot invocation (triggered by the status change webhook).

        Using a dict keyed by context_name ensures that if the same status is
        updated multiple times in a run, the last update wins.

        Args:
            state: Status state (pending, success, failure, error)
            description: Status description
            context_name: Status context (e.g., "cms/123/code-checks")
            target_url: Optional URL for the status
            sha: Commit SHA (defaults to head commit)
        """
        if sha is None:
            try:
                sha = self.pr.head.sha if self.pr else None
            except AttributeError:
                # pr.head or pr.head.sha not available
                if self.last_commit:
                    sha = self.last_commit.sha

        if sha:
            self.pending_status_updates[context_name] = (sha, state, description, target_url)

    def get_signing_checks_for_pr(self) -> "SigningChecks":
        """
        Get signing checks for this PR based on repository and target branch.

        Returns:
            SigningChecks with pre_checks and extra_checks lists
        """
        return get_signing_checks(self)


def format_mention(context: PRContext, username: str, force_at: bool = False) -> str:
    """
    Format a username for mentioning in a comment.
    Args:
        context: PR processing context
        username: GitHub username to mention
        force_at: If True, use @ mention even if context.notify_without_at is True

    Returns:
        Formatted mention string (with or without @)
    """
    if force_at or not context.notify_without_at:
        return f"@{username}"

    return username


def has_bot_comment(
    context: PRContext, message_key: str, comment_id: Optional[int] = None
) -> bool:
    """
    Check if a bot comment with the given message key has been posted.

    Args:
        context: PR processing context
        message_key: The message key to look for (e.g., "welcome", "fully_signed")
        comment_id: Optional comment ID for exact key matching (key:comment_id)

    Returns:
        True if a comment with this key marker exists
    """
    # Build the key to search for
    if comment_id is not None:
        # Exact match for key:comment_id
        full_key = f"{message_key}:{comment_id}"
        search_pattern = f"<!--{full_key}-->"
    else:
        # Match either <!--key--> or <!--key:...-->
        search_pattern = None  # Will check both patterns

    for comment in context.comments.values():
        if context.cmsbuild_user and comment.user.login == context.cmsbuild_user:
            body = comment.body or ""
            if search_pattern:
                # Exact match
                if search_pattern in body:
                    return True
            else:
                # Match base key with or without comment_id suffix
                if f"<!--{message_key}-->" in body or f"<!--{message_key}:" in body:
                    return True
    return False


def post_bot_comment(
    context: PRContext,
    message: str,
    message_key: str,
    comment_id: Optional[int] = None,
) -> bool:
    """
    Queue a bot comment to be posted at the end of processing.

    Checks if a message with the same key (tied to a comment_id if provided)
    has already been posted or queued. If so, skips queuing.

    Messages are queued and posted later by flush_pending_comments() to allow
    later commands to potentially cancel or modify earlier messages.

    Args:
        context: PR processing context
        message: The message to post
        message_key: Unique key identifying the message type
        comment_id: Optional comment ID this message is in response to

    Returns:
        True if message was queued, False if skipped (duplicate)
    """
    # Build full key including comment_id if provided
    full_key = f"{message_key}:{comment_id}" if comment_id else message_key

    # Check if already posted
    if has_bot_comment(context, message_key, comment_id):
        logger.debug(f"Skipping duplicate message: {full_key}")
        return False

    # Check if we've already queued this message in current run
    if full_key in context.posted_messages:
        logger.debug(f"Message already queued: {full_key}")
        return False

    # Mark as queued
    context.posted_messages.add(full_key)

    # Queue the message for later posting
    context.pending_bot_comments.append((message, message_key, comment_id))
    logger.debug(f"Queued message: {full_key}")

    return True


def cancel_pending_comment(
    context: PRContext, message_key: str, comment_id: Optional[int] = None
) -> bool:
    """
    Cancel a pending bot comment that hasn't been posted yet.

    Args:
        context: PR processing context
        message_key: Key identifying the message type to cancel
        comment_id: Optional comment ID the message was in response to

    Returns:
        True if a message was canceled, False if not found
    """
    full_key = f"{message_key}:{comment_id}" if comment_id else message_key

    # Find and remove the pending comment
    for i, (msg, key, cid) in enumerate(context.pending_bot_comments):
        pending_key = f"{key}:{cid}" if cid else key
        if pending_key == full_key:
            context.pending_bot_comments.pop(i)
            context.posted_messages.discard(full_key)
            logger.debug(f"Cancelled pending message: {full_key}")
            return True

    return False


def flush_pending_comments(context: PRContext) -> int:
    """
    Post all pending bot comments.

    Should be called at the end of PR processing after all commands
    have been processed.

    Args:
        context: PR processing context

    Returns:
        Number of comments actually posted
    """
    posted_count = 0

    for message, message_key, comment_id in context.pending_bot_comments:
        full_key = f"{message_key}:{comment_id}" if comment_id else message_key

        # Add invisible marker to message for future detection
        marked_message = f"{message}\n<!--{full_key}-->"

        if context.dry_run:
            logger.info(f"[DRY RUN] Would post comment: {message[:100]}...")
            continue

        try:
            context.issue.create_comment(marked_message)
            logger.info(f"Posted comment: {message_key}")
            posted_count += 1
        except Exception as e:
            logger.error(f"Failed to post comment: {e}")

    # Clear the queue
    context.pending_bot_comments.clear()

    return posted_count


def flush_pending_statuses(context: PRContext) -> int:
    """
    Execute all pending commit status updates.

    Should be called at the end of PR processing to avoid invalidating
    status cache during processing.

    Only updates statuses that have actually changed (different state,
    description, or target_url).

    Args:
        context: PR processing context

    Returns:
        Number of statuses actually updated
    """
    if not context.pending_status_updates:
        return 0

    updated_count = 0
    shas_to_invalidate = set()

    # Get current statuses for comparison
    current_statuses = context.get_commit_statuses()

    for status_context, (
        sha,
        state,
        description,
        target_url,
    ) in context.pending_status_updates.items():
        # Check if status has changed
        existing = current_statuses.get(status_context)
        if existing:
            # Compare state, description, and target_url
            existing_state = getattr(existing, "state", None)
            existing_desc = getattr(existing, "description", None) or ""
            existing_url = getattr(existing, "target_url", None) or ""

            if (
                existing_state == state
                and existing_desc == description
                and existing_url == target_url
            ):
                logger.debug(f"Status {status_context} unchanged, skipping update")
                continue

        if context.dry_run:
            logger.info(f"[DRY RUN] Would set status {status_context}: {state} - {description}")
            updated_count += 1
            continue

        try:
            # Get commit object - use last_commit if SHA matches, otherwise fetch from API
            if context.last_commit and context.last_commit.sha == sha:
                commit = context.last_commit
            else:
                commit = context.repo.get_commit(sha)

            commit.create_status(
                state=state,
                description=description,
                target_url=target_url,
                context=status_context,
            )
            logger.info(f"Set status {status_context}: {state} - {description}")
            updated_count += 1
            shas_to_invalidate.add(sha)
        except Exception as e:
            logger.error(f"Failed to set status {status_context}: {e}")

    # Invalidate cache for all affected SHAs (only in non-dry-run mode)
    if shas_to_invalidate:
        # Since we only cache head commit statuses, just reset the cache
        context._commit_statuses = None

    # Clear the queue
    context.pending_status_updates.clear()

    return updated_count


# =============================================================================
# COMMAND HANDLERS (registered via decorators)
# =============================================================================

# Category name pattern: word characters and hyphens (e.g., code-checks, l1-trigger)
CATEGORY_PATTERN = r"[\w-]+"


@command(
    "approve",
    rf"^\+1$|^\+({CATEGORY_PATTERN})$",
    description="Approve for your L2 categories or specific category",
    acl=lambda u: bool(u.user_categories),
)
def handle_plus_one(context: PRContext, match: re.Match, comment: Any) -> Optional[bool]:
    """Handle +1 or +<category> approval."""
    user = comment.user.login
    comment_id = comment.id
    timestamp = get_comment_timestamp(comment)
    return _handle_approval(context, match, user, comment_id, timestamp, approved=True)


@command(
    "reject",
    rf"^-1$|^-({CATEGORY_PATTERN})$",
    description="Reject for your L2 categories or specific category",
    acl=lambda u: bool(u.user_categories),
)
def handle_minus_one(context: PRContext, match: re.Match, comment: Any) -> Optional[bool]:
    """Handle -1 or -<category> rejection."""
    user = comment.user.login
    comment_id = comment.id
    timestamp = get_comment_timestamp(comment)
    return _handle_approval(context, match, user, comment_id, timestamp, approved=False)


def _handle_approval(
    context: PRContext,
    match: re.Match,
    user: str,
    comment_id: int,
    timestamp: datetime,
    approved: bool,
) -> Optional[bool]:
    """
    Handle +1/-1 or +category/-category commands.

    Args:
        context: PR processing context
        match: Regex match object
        user: Username who made the comment
        comment_id: ID of the comment
        timestamp: When the comment was made
        approved: True for approval, False for rejection

    Returns:
        True if approval was recorded
        False if user lacks permission
        None if the category is not a signing category (allows fallthrough)
    """
    category_str = match.group(1) if match.lastindex and match.group(1) else None
    logger.debug(
        f"_handle_approval: category_str={category_str}, user={user}, approved={approved}"
    )

    # Determine which categories this signature applies to
    signing_checks = context.get_signing_checks_for_pr()
    pre_checks = set(signing_checks.pre_checks)
    logger.debug(
        f"_handle_approval: pre_checks={pre_checks}, extra_checks={signing_checks.extra_checks}"
    )
    logger.debug(
        f"_handle_approval: context.pr={context.pr}, target_branch={context.target_branch}"
    )

    if category_str:
        # Specific category - check if it's a valid signing category
        category = category_str.strip()

        if category in pre_checks:
            # Pre-check category (e.g. code-checks) - only the bot posts these
            # No L2 membership check needed: regular users never sign pre-checks
            if user == context.cmsbuild_user:
                categories = [category]
            else:
                logger.info(
                    f"User {user} is not a cmsbuild user, ignoring signature for {category}"
                )
                return False

        elif category in context.signing_categories | set(signing_checks.extra_checks) or (
            # Issues: signatures are order-independent (v1) - a signature given before the
            # category is assigned is recorded and counts once `assign` is processed.
            not context.is_pr
            and category in get_user_l2_categories(user, timestamp)
        ):
            # Regular or extra-check category - verify user belongs to it
            user_cats = get_user_l2_categories(user, timestamp)
            if category not in user_cats:
                logger.info(
                    f"User {user} tried to sign for category '{category}' but only has: {user_cats}"
                )
                return False
            categories = [category]
        else:
            # Not a signing category - return None to allow fallthrough to other commands
            logger.debug(f"Category '{category}' is not a signing category, allowing fallthrough")
            return None
    else:
        # Generic +1/-1 applies to all user's L2 categories at that time
        categories = get_user_l2_categories(user, timestamp)

    if not categories:
        logger.info(f"User {user} has no L2 categories to sign with")
        return False

    # Separate pre-check categories from regular categories
    pre_check_categories = [c for c in categories if c in pre_checks]
    regular_categories = [c for c in categories if c not in pre_checks]

    # Handle pre-check categories - update commit status directly, don't cache
    if pre_check_categories and context.pr:
        # Check if this command was made before the latest commit
        # Pre-check signatures only apply to the current HEAD, not old commits
        latest_commit_ts = get_latest_commit_timestamp(context)
        if latest_commit_ts and timestamp < latest_commit_ts:
            logger.debug(
                f"Skipping pre-check command from {user} - comment ({timestamp}) is before latest commit ({latest_commit_ts})"
            )
            # Don't process pre-checks, but continue with regular categories if any
            pre_check_categories = []

    if pre_check_categories and context.pr:
        pr_id = context.issue.number
        github_state = "success" if approved else "error"

        # Get comment URL for status target
        comment_url = get_comment_url(context, comment_id)

        for pre_check in pre_check_categories:
            status_context = f"cms/{pr_id}/{pre_check}"
            context.queue_status_update(
                state=github_state,
                description="See details",
                context_name=status_context,
                target_url=comment_url,
            )
            logger.info(f"Queued pre-check status {pre_check}: {github_state}")

    # Handle regular categories - cache the signature
    if regular_categories:
        # Get current file versions for the categories being signed
        # A signature is valid only if these exact file versions are still current
        signed_files = get_files_for_categories(context, regular_categories)

        # Update comment info in cache
        comment_info = CommentInfo(
            timestamp=timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp,
            first_line="+1" if approved else "-1",
            ctype="+1" if approved else "-1",
            categories=regular_categories,
            signed_files=signed_files,
            user=user,
        )
        context.cache.comments[str(comment_id)] = comment_info

        logger.info(
            f"Recorded {'approval' if approved else 'rejection'} from {user} "
            f"for categories: {regular_categories} (signed {len(signed_files)} files)"
        )
    elif pre_check_categories:
        logger.info(
            f"Recorded {'approval' if approved else 'rejection'} from {user} "
            f"for pre-checks: {pre_check_categories} (status updated)"
        )

    return True


@command(
    "assign_unassign",
    rf"^(?P<action>assign|unassign)(?: (?:from|package))? (?P<target>(?!from$|package$)(?:{CATEGORY_PATTERN}|[\w]+/[\w/,-]+)(?:,(?:{CATEGORY_PATTERN}|[\w]+/[\w/,-]+))*)$",
    description="Assign or unassign categories (directly or via package mapping)",
    acl=lambda u: bool(u.user_categories) or u.is_issue_tracker,
)
def handle_assign_unassign(context: PRContext, match: re.Match, comment: Any) -> Optional[bool]:
    """
    Handle assign/unassign commands for categories.

    Supported syntaxes:
    - assign <category>
    - assign <package>
    - assign from <package>
    - assign package <package>
    - unassign <category>
    - unassign <package>
    - unassign from <package>
    - unassign package <package>

    Multiple targets can be comma-separated.
    Package names contain '/' (e.g., Foo/Bar), category names don't.
    """
    comment_id = comment.id
    timestamp = get_comment_timestamp(comment)

    action = match.group("action").lower()  # "assign" or "unassign"
    target_str = match.group("target")

    # Split targets by comma
    targets = [t.strip() for t in target_str.split(",") if t.strip()]
    if not targets:
        logger.warning(f"No targets specified for {action} command")
        return False

    # Separate packages (contain '/') from direct categories
    packages = []
    direct_categories = []

    for target in targets:
        if "/" in target:
            packages.append(target)
        else:
            direct_categories.append(target)

    # Resolve all targets to categories
    categories = []
    invalid_items = []

    # Process direct categories - validate against CMSSW_CATEGORIES
    # If not a valid category, try as a package name
    for cat in direct_categories:
        if cat in get_cmssw_categories():
            if cat not in categories:
                categories.append(cat)
        else:
            # Not a category - try as a package name
            mapped_cat = get_package_category(context.repo_config, cat)
            if mapped_cat:
                if mapped_cat not in categories:
                    categories.append(mapped_cat)
            else:
                invalid_items.append(cat)

    # Process packages (with '/') -> map to categories via repo config
    for pkg in packages:
        cat = get_package_category(context.repo_config, pkg)
        if cat:
            if cat not in categories:
                categories.append(cat)
        else:
            invalid_items.append(pkg)

    # Report invalid items
    if invalid_items:
        logger.warning(f"Unknown categories/packages for {action}: {', '.join(invalid_items)}")
        context.messages.append(f"Unknown categories/packages: {', '.join(invalid_items)}")

    if not categories:
        return False

    # Perform the action
    if action == "assign":
        # Determine which categories are truly new
        new_categories = [cat for cat in categories if cat not in context.signing_categories]

        if new_categories:
            # Add new categories to signing_categories
            context.signing_categories.update(new_categories)

            # Track these as manually assigned (for unassign command)
            context.manually_assigned_categories.update(new_categories)

            # Get L2s for the new categories and notify them
            new_l2s = set()
            for cat in new_categories:
                cat_l2s = get_category_l2s(cat, timestamp)
                new_l2s.update(cat_l2s)

            if new_l2s:
                # Always use @ mentions for assign command, even in draft mode
                l2_mentions = ", ".join(
                    format_mention(context, l2, force_at=context.is_draft)
                    for l2 in sorted(new_l2s)
                )
                msg = (
                    f"New categories assigned: {', '.join(new_categories)}\n\n"
                    f"{l2_mentions} you have been requested to review this Pull request/Issue "
                    "and eventually sign. Thanks"
                )
                post_bot_comment(context, msg, "assign", comment_id)

        # Add nonblocking labels for packages
        # Packages are stored in the 'packages' list (items with '/')
        # Also check direct_categories that were mapped via get_package_category
        all_packages = packages.copy()
        for item in direct_categories:
            if item not in get_cmssw_categories():
                # This was treated as a package name
                all_packages.append(item)

        if all_packages:
            add_nonblocking_labels(all_packages, context.pending_labels)

        logger.info(f"Assigned categories: {', '.join(categories)}")
        return True

    else:  # unassign
        # Only remove categories that were manually assigned
        # Categories from file changes cannot be unassigned
        removable = []
        not_manually_assigned = []

        for cat in categories:
            if cat in context.manually_assigned_categories:
                removable.append(cat)
            else:
                not_manually_assigned.append(cat)

        if not_manually_assigned:
            logger.warning(
                f"Cannot unassign categories that were not manually assigned: "
                f"{', '.join(not_manually_assigned)}"
            )
            context.messages.append(
                f"Cannot unassign categories (not manually assigned): "
                f"{', '.join(not_manually_assigned)}"
            )

        if not removable:
            return False

        # Remove categories from both signing_categories and manually_assigned_categories
        for cat in removable:
            context.signing_categories.discard(cat)
            context.manually_assigned_categories.discard(cat)

        logger.info(f"Unassigned categories: {', '.join(removable)}")
        return True


@command(
    "hold",
    r"^hold$",
    description="Place a hold to prevent automerge",
    pr_only=True,
    acl=lambda u: u.is_release_manager or u.is_pr_hold_manager or bool(u.user_categories),
)
def handle_hold(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """
    Handle hold command - prevents automerge.

    Can be used by:
    - Users with L2 signing categories
    - Release managers
    - PR hold managers (PR_HOLD_MANAGERS)
    """
    user = comment.user.login
    comment_id = comment.id
    timestamp = get_comment_timestamp(comment)

    user_categories = get_user_l2_categories(user, timestamp)

    # Check if user is a release manager
    is_release_manager = False
    if context.pr:
        try:
            release_managers = get_release_managers(context.pr.base.ref)
            is_release_manager = user in release_managers
        except (AttributeError, KeyError, TypeError) as e:
            logger.debug(f"Could not check release managers: {e}")

    # Check if user is a PR hold manager
    is_hold_manager = user in PR_HOLD_MANAGERS

    # User must have L2 categories, be a release manager, or be a hold manager
    if not user_categories and not is_release_manager and not is_hold_manager:
        logger.info(
            f"User {user} cannot place hold (no L2 categories, not release manager, not hold manager)"
        )
        return False

    # Determine which category to use for the hold
    if user_categories:
        # Use L2 categories
        hold_categories = user_categories
    elif is_release_manager:
        # Release managers use a special category
        hold_categories = ["release-manager"]
    else:
        # Hold managers use a special category
        hold_categories = ["hold-manager"]

    # Place hold for each category
    for category in hold_categories:
        hold = Hold(category=category, user=user, comment_id=comment_id)
        context.holds.append(hold)
        logger.info(f"Hold placed by {user} ({category})")

    # Add hold label
    context.pending_labels.add("hold")

    # Post hold notification
    blockers = format_mention(context, user)
    msg = (
        f"Pull request has been put on hold by {blockers}\n"
        "They need to issue an `unhold` command to remove the `hold` state "
        "or L1 can `unhold` it for all"
    )
    post_bot_comment(context, msg, "hold", comment_id)

    return True


@command(
    "unhold",
    r"^unhold$",
    description="Remove hold (L2 for own category, ORP for all)",
    pr_only=True,
    acl=lambda u: (
        u.is_orp or bool(u.user_categories) or u.is_release_manager or u.is_pr_hold_manager
    ),
)
def handle_unhold(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """
    Handle unhold command.

    - ORP members can remove ALL holds
    - L2 members can remove their own holds only
    - Release managers can remove their own holds only
    - PR hold managers can remove their own holds only
    """
    user = comment.user.login
    timestamp = get_comment_timestamp(comment)

    user_categories = get_user_l2_categories(user, timestamp)
    is_orp = "orp" in [c.lower() for c in user_categories]

    if is_orp:
        # ORP unhold removes ALL holds
        removed_count = len(context.holds)
        # Cancel any pending hold messages
        for hold in context.holds:
            cancel_pending_comment(context, "hold", hold.comment_id)
        context.holds = []
        # Remove hold label from pending_labels (in case hold commands were processed earlier)
        context.pending_labels.discard("hold")
        logger.info(f"ORP user {user} removed all {removed_count} holds")
        return True  # ORP unhold always succeeds

    # Build list of categories this user can unhold
    # Users can only remove their own holds
    removable_categories = set(user_categories)

    # Check if user is a release manager
    if context.pr:
        try:
            release_managers = get_release_managers(context.pr.base.ref)
            if user in release_managers:
                removable_categories.add("release-manager")
        except (AttributeError, KeyError, TypeError) as e:
            logger.debug(f"Could not check release managers: {e}")

    # Check if user is a PR hold manager
    if user in PR_HOLD_MANAGERS:
        removable_categories.add("hold-manager")

    if not removable_categories:
        logger.info(f"User {user} cannot unhold (no permissions)")
        return False

    # Remove holds that match user's categories AND were placed by this user
    # Also cancel pending hold messages for removed holds
    original_count = len(context.holds)
    new_holds = []
    for h in context.holds:
        if h.category in removable_categories and h.user == user:
            # This hold is being removed, cancel its pending message
            cancel_pending_comment(context, "hold", h.comment_id)
        else:
            new_holds.append(h)
    context.holds = new_holds
    removed = original_count - len(context.holds)

    # If all holds are removed, remove hold label from pending_labels
    if not context.holds:
        context.pending_labels.discard("hold")

    if removed > 0:
        logger.info(f"User {user} removed {removed} hold(s)")
        return True
    else:
        logger.info(f"User {user} had no holds to remove")
        return False


@command(
    "merge",
    r"^merge$",
    description="Request merge of the PR",
    pr_only=True,
    acl=lambda u: u.is_release_manager or u.is_orp,
)
def handle_merge(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """Handle merge command."""
    user = comment.user.login
    if not can_merge(context):
        logger.info("Merge conditions not met")
        context.messages.append("Cannot merge: PR is not ready for merge")
        return False

    context.should_merge = True
    logger.info(f"Merge requested by {user}")

    # Note: merge commands are not cached - only signatures (+1/-1) are cached
    return True


@command(
    "close",
    r"^close$",
    description="Close the PR/Issue",
    acl=lambda u: bool(u.user_categories)
    or u.is_release_manager
    or (u.is_issue_tracker and not u.context.pr),
)
def handle_close(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """
    Handle close command.

    Can be used by L2s, release managers, and issue trackers.
    Cancels any previous 'reopen' command.
    """
    user = comment.user.login
    # ACL check would be done at command dispatch level
    context.must_close = True
    context.should_reopen = False  # Cancel any previous reopen
    logger.info(f"Close requested by {user}")
    return True


@command(
    "reopen",
    r"^(?:re)?open$",
    description="Reopen the PR/Issue",
    acl=lambda u: bool(u.user_categories)
    or u.is_release_manager
    or (u.is_issue_tracker and not u.context.pr),
)
def handle_reopen(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """
    Handle open/reopen command.

    Can be used by L2s, release managers, and issue trackers.
    Cancels any previous 'close' command.
    """
    user = comment.user.login
    context.should_reopen = True
    context.must_close = False  # Cancel any previous close
    logger.info(f"Reopen requested by {user}")
    return True


def is_valid_tester(user: CommandUser) -> bool:
    """
    Check if a user is allowed to trigger tests.

    A user is a valid tester if ANY of these conditions is true:
    1. User is in TRIGGER_PR_TESTS list
    2. User is a release manager for the target branch
    3. User is the repository organization
    4. User is an L2 signer (has any category assignment)
    5. User has been granted test rights via 'allow @user test rights'

    Args:
        user: Username to check

    Returns:
        True if user can trigger tests
    """
    return (
        user.login in TRIGGER_PR_TESTS  # Check if user is in TRIGGER_PR_TESTS
        or user.is_release_manager  # Check if user is a release manager
        or user.login == user.context.repo_org  # Check if user is the repo organization
        or bool(user.user_categories)  # Check if user has L2 categories
        or user.login
        in user.context.granted_test_rights  # Check if user has been granted test rights
    )


@command(
    "abort",
    r"^abort( test)?$",
    acl=is_valid_tester,
    description="Abort pending tests",
    pr_only=True,
    reset_on_push=True,
)
def handle_abort(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """
    Handle abort/abort test command.

    Stores the abort comment and cancels any pending build/test command.
    Actual checks (whether tests are running, jenkins status, etc.) are deferred
    to process_pending_build_test_commands() after all comments are processed.
    """
    user = comment.user.login

    # Store abort comment (used later for jenkins status URL)
    context.abort_comment = comment

    # Cancel any pending build/test command
    context.pending_build_test_command = None

    logger.info(f"Test abort requested by {user}")
    return True


@command(
    "urgent",
    r"^urgent$",
    description="Mark PR as urgent",
    acl=lambda u: bool(u.user_categories) or u.is_release_manager or u.is_requestor,
)
def handle_urgent(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """
    Handle urgent command.

    Can be used by L2s, release managers, or the PR author.
    """
    user = comment.user.login
    context.pending_labels.add("urgent")
    logger.info(f"PR marked as urgent by {user}")
    return True


@command(
    "backport",
    r"^backport (of )?#?(?P<pr_num>[1-9][0-9]*)$",
    description="Mark PR as backport of another PR",
    acl=lambda u: bool(u.user_categories) or u.is_release_manager or u.is_requestor,
)
def handle_backport(context: PRContext, match: re.Match, comment: Any) -> bool:
    """
    Handle backport [of] #<num> command.

    Marks this PR as a backport of the specified PR.
    Updates the welcome message to include backport info.
    Adds 'backport' label, or 'backport-ok' if original PR is merged.
    """
    user = comment.user.login
    pr_num_str = match.group("pr_num")

    # Validate PR number format (already validated by regex, but double-check)
    if not pr_num_str or not pr_num_str.isdigit():
        logger.warning(f"Invalid backport PR number: {pr_num_str}")
        return False

    pr_num = int(pr_num_str)

    # Try to find the original PR
    try:
        original_pr = context.repo.get_pull(pr_num)
        if original_pr:
            context.backport_of = pr_num_str
            if original_pr.merged:
                context.pending_labels.add("backport-ok")
                logger.info(f"PR marked as backport of merged #{pr_num} by {user}")
            else:
                context.pending_labels.add("backport")
                logger.info(f"PR marked as backport of #{pr_num} by {user}")
            return True
    except Exception as e:
        logger.warning(f"Could not find original PR #{pr_num}: {e}")

    # Original PR not found - don't add backport label
    logger.info(f"Backport command for #{pr_num} - original PR not found, skipping label")
    return False


@command(
    "allow_test_rights",
    r"^allow @(?P<username>[^ ]+) test rights$",
    description="Grant test rights to a user",
    pr_only=True,
    acl=lambda u: bool(u.user_categories) or u.is_release_manager,
)
def handle_allow_test_rights(context: PRContext, match: re.Match, comment: Any) -> bool:
    """
    Handle 'allow @<user> test rights' command.

    Can only be used by L2s and release managers.
    Grants the specified user permission to trigger tests.
    """
    user = comment.user.login
    timestamp = get_comment_timestamp(comment)

    user_categories = get_user_l2_categories(user, timestamp)

    # Check if user is a release manager
    is_release_manager = False
    if context.pr:
        try:
            release_managers = get_release_managers(context.pr.base.ref)
            is_release_manager = user in release_managers
        except (AttributeError, KeyError, TypeError) as e:
            logger.debug(f"Could not check release managers: {e}")

    if user_categories or is_release_manager:
        target_user = match.group("username")
        context.granted_test_rights.add(target_user)
        logger.info(f"Test rights granted to {target_user} by {user}")
        context.pending_labels.add(f"allow-{target_user}")
        return True
    else:
        logger.info(
            f"User {user} cannot grant test rights (no L2 categories, not release manager)"
        )
        return False


@command(
    "code_checks",
    r"^code-checks(?: with (?P<with>cms.week[0-9].PR_[0-9a-f]{8}/\S+))?(?P<apply> and apply patch)?$",
    description="Request code checks",
    pr_only=True,
)
def handle_code_checks(context: PRContext, match: re.Match, comment: Any) -> bool:
    """
    Handle code-checks command.

    Triggers code style/format checks on the PR.
    Optionally can specify tool configuration and apply patch.

    Parameters from this command affect ALL code-checks triggers (including auto-trigger).
    Only the latest command's parameters are used (processed chronologically).

    Re-trigger rules:
    - Cannot re-trigger while pending (code-checks already running)
    - Can re-trigger after completion (success or error) - resets status to pending
    - Apply parameters but don't trigger checks if commit status was updated later that the comment
    - Apply parameters but don't trigger checks if comment was created before last commit
    """
    user = comment.user.login
    with_tool_conf = match.group("with")
    apply_patch = bool(match.group("apply"))

    # Always store parameters - they affect ALL triggers (including auto-trigger)
    # Last command wins (comments processed chronologically)
    context.code_checks_tool_conf = with_tool_conf
    context.code_checks_apply_patch = apply_patch

    # Check if code-checks are currently pending (running)
    pr_id = context.issue.number
    status_context = f"cms/{pr_id}/code-checks"

    # Check pending updates first (from current run)
    if status_context in context.pending_status_updates:
        _sha, state, _description, _target_url = context.pending_status_updates[status_context]
        if state == "pending":
            logger.info(f"Ignoring code-checks from {user} - already pending in this run")
            return True
        # If success/error in pending, allow re-trigger and reset status below

    # Check frozen cache (existing status)
    status = context.get_commit_status(status_context)
    if status:
        if status.state == "pending":
            logger.info(f"Ignoring code-checks from {user} - already running (pending)")
            return True

        if ensure_tz_aware(status.updated_at) >= ensure_tz_aware(comment.updated_at):
            logger.info(
                f"Ignoring code-checks from {user} - already processed (status updated after comment)"
            )
            return True

    # Notice: should never happen
    if ensure_tz_aware(context.last_commit.commit.committer.date) > ensure_tz_aware(
        comment.updated_at
    ):
        logger.info(
            "Setting code-check params but not triggering checks: last_commit was after this comment"
        )
        return True

    # Reset the status to pending (re-triggering)
    # This clears the previous success/error status
    context.queue_status_update(
        state="pending",
        description="code-checks requested",
        context_name=status_context,
        target_url="",
    )

    context.code_checks_requested = True

    logger.info(
        f"Code checks requested by {user}"
        + (f" with {with_tool_conf}" if with_tool_conf else "")
        + (" (apply patch)" if apply_patch else "")
    )
    return True


@command(
    "ignore_tests_rejected",
    r"^ignore tests-rejected (with )?(?P<reason>[\w-]+)$",
    description="Override test failure with reason",
    pr_only=True,
    reset_on_push=True,
)
def handle_ignore_tests_rejected(context: PRContext, match: re.Match, comment: Any) -> bool:
    """
    Handle 'ignore tests-rejected with <reason>' command.

    Allows overriding a test failure with a valid reason.
    Valid reasons are defined in githublabels.TEST_IGNORE_REASON.

    Only takes effect if tests are actually in rejected state.
    Adds tests-{reason} label to indicate the override.
    """
    user = comment.user.login
    reason = match.group("reason")

    # Validate reason against TEST_IGNORE_REASON
    if reason not in TEST_IGNORE_REASON:
        logger.warning(f"Invalid test ignore reason: {reason}")
        return False

    # Check if tests are actually rejected (check raw status before setting ignore flag)
    # We need to check the underlying CI status, not the approval state
    lab_stats = check_ci_test_completion(context)
    if not lab_stats:
        logger.info("No test results yet, ignore command has no effect")
        return True  # Command is valid but has no effect

    required_status = lab_stats.get("required")
    if required_status != "error":
        logger.info(
            f"Tests are not failing (status: {required_status}), ignore command has no effect"
        )
        return True  # Command is valid but has no effect

    context.ignore_tests_rejected = reason

    # Add tests-{reason} label to indicate override
    context.pending_labels.add(f"tests-{reason}")

    logger.info(f"Test rejection ignored by {user} with reason: {reason}")
    return True


@command(
    "file_count_override",
    r"^\+file-count$",
    acl=CMSSW_ISSUES_TRACKERS,
    description="Ignore 'too many files' warning",
    pr_only=True,
)
def handle_file_count_override(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """
    Handle +file-count command.

    Overrides the 'too many files' warning. Only CMSSW_ISSUES_TRACKERS can use this.
    Only works if file count is below the FAIL threshold.
    """
    user = comment.user.login
    if not context.pr:
        return False

    file_count = context.pr.changed_files
    if file_count >= TOO_MANY_FILES_FAIL_THRESHOLD:
        context.messages.append(
            f"Cannot override: file count ({file_count}) is at or above "
            f"the hard limit ({TOO_MANY_FILES_FAIL_THRESHOLD})"
        )
        logger.warning(
            f"Cannot override file count: {file_count} >= {TOO_MANY_FILES_FAIL_THRESHOLD}"
        )
        return False

    context.ignore_file_count = True
    logger.info(f"File count warning overridden by {user}")
    return True


@command(
    "type",
    r"^type (?P<labels>.+)$",
    description="Add/remove type labels on the PR/Issue",
    acl=lambda u: bool(u.user_categories) or u.is_release_manager or u.is_requestor,
)
def handle_type(context: PRContext, match: re.Match, comment: Any) -> bool:
    """
    Handle type <labels> command.

    Adds or removes non-blocking labels on the PR/Issue. Labels are validated
    against TYPE_COMMANDS patterns.

    Label types:
    - 'type': Only one per label_type group (replaces previous)
    - 'mtype': Multiple can coexist
    - 'state': Special state labels (merged into mtype)

    Prefixes:
    - No prefix or '+': Add the label
    - '-': Remove the label

    Syntax:
        type <label>[,<label>...]

    Examples:
        type bug-fix
        type new-feature,urgent
        type +bug-fix,-documentation
        type -obsolete
    """
    user = comment.user.login
    labels_str = match.group("labels")

    # Parse comma-separated labels
    label_tokens = [x.strip() for x in labels_str.split(",") if x.strip()]

    # Track labels by label_type (type group)
    # extra_labels[label_type] = [label1, label2, ...]
    extra_labels = {}
    rem_labels = {}
    state_labels = {}  # For state-type labels

    for type_cmd in label_tokens:
        # Determine if adding or removing
        rem_lab = type_cmd.startswith("-")
        if type_cmd.startswith(("+", "-")):
            type_cmd = type_cmd[1:]

        # Try to match against TYPE_COMMANDS patterns
        valid_lab = False
        for lab_key in TYPE_COMMANDS:
            lab_info = TYPE_COMMANDS[lab_key]
            # lab_info = [color, regexp, label_type, use_input?, state?]
            if len(lab_info) < 2:
                continue

            # Match the input against the pattern
            if re.fullmatch(lab_info[1], type_cmd, re.IGNORECASE):
                label_type = lab_info[2] if len(lab_info) > 2 else "mtype"

                # Determine which collection to update
                obj_labels = rem_labels if rem_lab else extra_labels

                # Check if this is a state label (index 4 == "state")
                if len(lab_info) > 4 and lab_info[4] == "state":
                    # State labels are stored separately and merged into mtype later
                    state_labels[lab_key] = type_cmd
                    valid_lab = True
                    break

                # Initialize label_type list if needed
                if label_type not in obj_labels:
                    obj_labels[label_type] = []

                # Determine the actual label to use
                # If index 3 is True, use the matched input text; otherwise use the key
                if len(lab_info) > 3 and lab_info[3]:
                    actual_label = type_cmd
                else:
                    actual_label = lab_key

                obj_labels[label_type].append(actual_label)
                valid_lab = True
                break

        if not valid_lab:
            valid_labels = ", ".join(sorted(TYPE_COMMANDS.keys()))
            context.messages.append(
                f"Invalid type label: '{type_cmd}'. Valid labels: {valid_labels}"
            )
            logger.warning(f"Invalid type label: {type_cmd}")
            return False

    # Merge state labels into mtype
    if state_labels:
        if "mtype" not in extra_labels:
            extra_labels["mtype"] = []
        extra_labels["mtype"].extend(state_labels.values())

    # Apply additions: for each label_type, add all specified labels
    for label_type, labels_for_type in extra_labels.items():
        for label in labels_for_type:
            # If this is a 'type' label_type (singular), remove other labels of same type
            if label_type == "type":
                # Remove all existing 'type' label_type labels
                type_labels_to_remove = set()
                for existing_label in context.pending_labels:
                    if existing_label in TYPE_COMMANDS:
                        existing_info = TYPE_COMMANDS[existing_label]
                        existing_type = existing_info[2] if len(existing_info) > 2 else "mtype"
                        if existing_type == "type" and existing_label != label:
                            type_labels_to_remove.add(existing_label)

                context.pending_labels -= type_labels_to_remove
                if type_labels_to_remove:
                    logger.debug(f"Removed previous type labels: {type_labels_to_remove}")

            context.pending_labels.add(label)
            context.pending_labels_to_remove.discard(label)
            logger.info(f"Type label '{label}' ({label_type}) added by {user}")

    # Apply removals
    for label_type, labels_for_type in rem_labels.items():
        for label in labels_for_type:
            context.pending_labels.discard(label)
            context.pending_labels_to_remove.add(label)
            logger.info(f"Type label '{label}' marked for removal by {user}")

    return True


# =============================================================================
# BUILD/TEST COMMAND PARSING
# =============================================================================


def parse_test_cmd(first_line: str) -> TestCmdResult:
    """
    Parse a build/test command line.

    Syntax:
        build|test [workflows <wf_list>] [with <pr_list>] [for <queue>]
                   [using [full cmssw] [addpkg <pkg_list>]]

    Args:
        first_line: The command line to parse

    Returns:
        TestCmdResult with parsed parameters

    Raises:
        TestCmdParseError: If parsing fails
    """
    tokens = first_line.strip().split()
    if not tokens:
        raise TestCmdParseError("empty input")

    seen: set[re.Pattern] = set()
    res = TestCmdResult(verb=tokens.pop(0).lower())

    if res.verb not in TEST_VERBS:
        raise TestCmdParseError(f"Unknown verb: {res.verb}")

    params: list[TestCmdParam] = [
        TestCmdParam(
            keyword=r"workflows?",
            rx=RE_WF_LIST,
            split_by=",",
            field_name="workflows",
        ),
        TestCmdParam(
            keyword=r"with",
            rx=RE_PR_LIST,
            split_by=",",
            field_name="prs",
        ),
        TestCmdParam(
            keyword=r"for",
            rx=RE_QUEUE,
            split_by=None,
            field_name="queue",
        ),
        TestCmdParam(
            keyword=r"using",
            rx=None,
            field_name="using",
            split_by=None,
        ),
        TestCmdParam(
            keyword=r"full",
            rx=r"cmssw",
            split_by=None,
            field_name="full",
            prev_keyword=r"using",
        ),
        TestCmdParam(
            keyword=r"(cms-)?addpkg",
            rx=RE_PKG_LIST,
            split_by=",",
            field_name="addpkg",
            prev_keyword=r"using",
        ),
    ]

    t: Optional[str] = ""

    while tokens:
        prev_t: Optional[str] = t
        t = tokens.pop(0)

        matched = False
        for p in params:
            # noinspection unresolved-references
            if not p.keyword.match(t):
                continue

            if p.keyword in seen:
                raise TestCmdParseError(f"Duplicate {t} clause")

            next_val: Any = True

            # noinspection unresolved-references
            if p.prev_keyword and (not prev_t or not p.prev_keyword.fullmatch(prev_t)):
                # noinspection unresolved-references
                raise TestCmdParseError(
                    f"Keyword {t} must be preceded by {p.prev_keyword.pattern}"
                )

            if p.rx or p.split_by:
                try:
                    next_val = tokens.pop(0)
                except IndexError:
                    raise TestCmdParseError(f"Missing parameter for keyword {t}")

                # noinspection unresolved-references
                if p.rx and not p.rx.fullmatch(next_val):
                    raise TestCmdParseError(f"Invalid parameter for keyword {t}: {next_val!r}")

                if p.split_by:
                    next_val = next_val.split(p.split_by)

            setattr(res, p.field_name, next_val)
            seen.add(p.keyword)
            matched = True
            break

        if not matched:
            raise TestCmdParseError(f"Unexpected token: {t!r}")

    if res.using and not (res.addpkg or res.full):
        raise TestCmdParseError("Empty using statement")

    return res


# Cache for check functions (populated on first use)
_CHECK_FUNCTIONS: Optional[dict[str, Callable]] = None


def get_check_functions() -> dict[str, Callable]:
    """
    Get all check_* functions for parameter validation.

    Returns:
        Dict mapping function names to callables
    """
    global _CHECK_FUNCTIONS
    if _CHECK_FUNCTIONS is None:
        all_globals = globals()
        _CHECK_FUNCTIONS = {
            name: func
            for name, func in all_globals.items()
            if name.startswith("check_") and callable(func)
        }
    return _CHECK_FUNCTIONS


def parse_test_parameters(comment_lines: list[str], repo) -> dict[str, str]:
    """
    Parse test parameters from a multi-line comment.

    Each line (after the first) should be in format: key = value
    Lines can optionally start with - or * (list markers).

    Args:
        comment_lines: Lines of the comment (first line is 'test parameters')
        repo: Repository object for validation functions

    Returns:
        Dict of parsed parameters, or {"errors": "..."} if parsing failed
    """
    errors: dict[str, list[str]] = {"format": [], "key": [], "value": []}
    matched_params: dict[str, str] = {}
    check_functions = get_check_functions()

    for line in comment_lines[1:]:  # Skip first line ('test parameters')
        line = line.strip()

        # Remove list markers
        if line.startswith(("-", "*")):
            line = line[1:].strip()

        if not line:
            continue

        # Parse key=value format
        if "=" not in line:
            errors["format"].append(f"'{line}'")
            continue

        key, value = line.split("=", 1)
        key = key.replace(" ", "")  # Remove spaces from key
        value = value.strip()

        # Match against MULTILINE_COMMENTS_MAP
        matched = False
        for pattern, config in MULTILINE_COMMENTS_MAP.items():
            if not re.fullmatch(pattern, key, re.IGNORECASE):
                continue

            # config is (value_pattern, param_name, [preserve_spaces])
            value_pattern = config[0]
            param_name = config[1]
            preserve_spaces = len(config) >= 3 and config[2]

            if not preserve_spaces:
                value = value.replace(" ", "")

            # Validate value against pattern
            if not re.fullmatch(value_pattern, value, re.IGNORECASE):
                errors["value"].append(f"{key}={value}")
                matched = True
                break

            # Run check function if available
            check_func_name = f"check_{param_name.lower()}"
            if check_func_name in check_functions:
                try:
                    value, new_param = check_functions[check_func_name](
                        value, repo, matched_params, key, param_name
                    )
                    if new_param:
                        param_name = new_param
                except (ValueError, TypeError, KeyError) as e:
                    logger.debug(f"Check function {check_func_name} failed: {e}")

            matched_params[param_name] = value
            matched = True
            break

        if not matched:
            errors["key"].append(key)

    # Format error message if any errors occurred
    error_parts = []
    for error_type in sorted(errors.keys()):
        if errors[error_type]:
            # "key:" lists the unknown keys; "value:" lists the offending "key=value" settings
            separator = ", " if error_type == "value" else ","
            error_parts.append(f"{error_type}:{separator.join(errors[error_type])}")

    if error_parts:
        return {"errors": "ERRORS: " + "; ".join(error_parts)}

    return matched_params


@command(
    "test_parameters",
    r"^test parameters:?$",
    acl=is_valid_tester,
    description="Set test parameters (multi-line)",
    pr_only=True,
)
def handle_test_parameters(context: PRContext, _match: re.Match, comment: Any) -> bool:
    """
    Handle 'test parameters:' command.

    This command processes a multi-line comment to set test parameters.
    Each line after 'test parameters:' should be in format: key = value

    Example:
        test parameters:
        - WORKFLOWS = 1.0,2.0
        - PULL_REQUESTS = cms-sw/cmssw#12345
        - ARCHITECTURE = el8_amd64_gcc12

    The parameters are stored in context for later use when triggering tests.
    Note: The 'test' command values override these for overlapping parameters.

    Updates bot/<prId>/test_parameters commit status with the current params.
    """
    user = comment.user.login
    # Get the full comment body and URL from dict

    comment_body = comment.body
    comment_url = getattr(comment, "html_url", None)

    # Split into lines
    lines = comment_body.split("\n")

    # Parse parameters
    params = parse_test_parameters(lines, context.repo)

    # Track this comment as the source of test params
    context.test_params_comment_id = comment.id
    context.test_params_comment_url = comment_url

    if "errors" in params:
        context.test_params_errors = params["errors"]
        context.messages.append(params["errors"])
        logger.warning(f"Test parameters parsing errors: {params['errors']}")
        return False

    # Clear any previous errors
    context.test_params_errors = None

    # Store parameters in context for later use; reset parameters if no parameters were passed
    if params:
        context.test_params.update(params)
    else:
        context.test_params = {}

    logger.info(f"Test parameters set by {user}: {params}")
    return True


@command(
    "enable_tests",
    rf"^enable (?P<tests>{MULTILINE_COMMENTS_MAP[ENABLE_TEST_PTRN][0]})$",
    acl=is_valid_tester,
    description="Enable specific bot tests",
    pr_only=True,
)
def handle_enable_tests(context: PRContext, match: re.Match, comment: Any) -> bool:
    """
    Handle 'enable <tests>' command.

    Enables specific bot tests. The tests value is normalized to uppercase.
    Special value 'none' disables all bot tests.

    Example:
        enable gpu
        enable none
    """
    user = comment.user.login
    enable_tests, _ = check_enable_bot_tests(match.group("tests"))
    if enable_tests == "NONE":
        enable_tests = ""
    context.test_params["ENABLE_BOT_TESTS"] = enable_tests

    logger.info(f"Bot tests enabled by {user}: {enable_tests or '(none)'}")
    return True


@command(
    "build_test",
    r"^(build|test)\b",
    acl=is_valid_tester,
    description="Trigger CI build/test",
    pr_only=True,
    reset_on_push=True,
)
def handle_build_test(context: PRContext, match: re.Match, comment: Any) -> bool:
    """
    Handle build/test command - validates parameters and stores for deferred processing.

    Commands are collected during comment processing and processed later by
    process_pending_build_test_commands() after all comments are seen.

    This handler only validates command syntax. Actual checks (jenkins status,
    signatures, etc.) are deferred to process_pending_build_test_commands().

    Syntax:
        build|test [workflows <wf_list>] [with <pr_list>] [for <queue>]
                   [using [full cmssw] [addpkg <pkg_list>]]
    """
    user = comment.user.login
    comment_id = comment.id

    # Get the full command line from the comment
    first_line = match.group(0)

    # Try to get full first line from the actual comment
    comment_obj = context.comments.get(comment_id)
    if comment_obj:
        extracted, _ = extract_command_line(comment_obj.body or "", context.cmsbuild_user)
        first_line = extracted or first_line

    # Parse and validate command syntax
    try:
        result = parse_test_cmd(first_line)
    except TestCmdParseError as e:
        logger.warning(f"Invalid build/test command: {e}")
        context.messages.append(f"Invalid build/test command: {e}")
        return False

    if result.verb == "build" and get_bot_reaction(context, comment_id):
        logger.info("Skipping build command - already processed")
        return True

    # NOTE: Do NOT touch context.test_params_comment_id / test_params_comment_url /
    # test_params_errors here. Those fields track the 'test parameters:' command
    # that set context.test_params (the persistent defaults) and are used to report
    # that state via the bot/{prId}/test_parameters status. Any parameter overrides
    # given directly in a 'please build'/'please test' command apply only to that
    # single job (see build_test_parameters()) and must not affect the persistent
    # test_params state or its reporting.

    # Cancel any pending abort command
    context.abort_comment = None

    # Remember what the last command asked for (see needs_external())
    context.last_build_test_is_build = result.verb == "build"
    context.last_build_test_prs = list(result.prs) if result.prs else []

    # Store as pending build/test command (last one wins - build and test share same slot)
    if context.pending_build_test_command:
        old_comment, _ = context.pending_build_test_command
        logger.info(
            f"Replacing old build/test command from comment {old_comment.id} by {old_comment.user.login}"
        )
    context.pending_build_test_command = (comment, result)
    logger.debug(f"Stored {result.verb} command from {user} (comment {comment_id})")

    return True


def get_bot_reaction(context: PRContext, comment_id: int) -> Optional[str]:
    """
    Get the bot's reaction on a comment.

    Args:
        context: PR processing context
        comment_id: Comment ID to check

    Returns:
        Reaction type (e.g., '+1' or '-1') from bot, or None if no reaction
    """
    if not context.cmsbuild_user:
        return None

    comment = context.comments.get(comment_id)
    if comment:
        try:
            for reaction in comment.get_reactions():
                if reaction.user.login == context.cmsbuild_user:
                    return reaction.content
        except AttributeError:
            pass

    return None


def get_jenkins_status_url(context: PRContext) -> Optional[str]:
    """
    Get the URL from the bot/{prId}/jenkins commit status.

    Args:
        context: PR processing context

    Returns:
        URL from the status, or None if status doesn't exist
    """
    if not context.pr:
        return None

    pr_id = context.issue.number
    status_context = f"bot/{pr_id}/jenkins"

    status = context.get_commit_status(status_context)
    if status:
        return status.target_url
    return None


def get_comment_url(context: PRContext, comment_id: int) -> str:
    """
    Get the URL for a comment.

    Args:
        context: PR processing context
        comment_id: Comment ID

    Returns:
        Comment URL
    """
    # GitHub comment URL format: https://github.com/{owner}/{repo}/pull/{pr_number}#issuecomment-{comment_id}
    repo_name = context.repo_name
    repo_org = context.repo_org
    pr_number = context.issue.number

    return f"https://github.com/{repo_org}/{repo_name}/pull/{pr_number}#issuecomment-{comment_id}"


def process_pending_build_test_commands(context: PRContext) -> None:
    """
    Process pending build/test/abort commands after all comments have been seen.

    This function performs all deferred checks that weren't done in command handlers:
    - For abort: Check if tests are actually running, update jenkins status
    - For build: Check if already processed (has +1 reaction)
    - For test: Check jenkins URL to avoid duplicate triggers

    Note: build and test share same slot (last one wins) since they write to same file.
    """
    # v1 behaviour: nothing is aborted when tests can't be triggered for this PR
    # (e.g. closed PR) - neither the properties file nor the Aborted status.
    if context.abort_comment and not context.create_test_property:
        logger.info("Abort requested but tests are not enabled for this PR (e.g. closed)")
        context.abort_comment = None
        return

    # Handle abort if requested (no pending build/test command means abort won)
    if context.abort_comment:
        # Check if already aborted
        jenkins_status = get_jenkins_status(context)
        if jenkins_status:
            description = jenkins_status.description or ""
            if description.startswith("Aborted"):
                logger.info("Abort already processed - jenkins status shows Aborted")
                context.abort_comment = None
                return

        # Check if there are tests to abort (tests must be in pending state)
        statuses = get_ci_test_statuses(context)
        has_pending_tests = False
        for results in statuses.values():
            for result in results:
                if result.status == "pending":
                    has_pending_tests = True
                    break
            if has_pending_tests:
                break

        if not has_pending_tests:
            logger.info("Abort requested but no pending tests to abort")
            return

        # Set jenkins status to aborted with URL pointing to abort comment
        abort_comment_url = getattr(context.abort_comment, "html_url", None) or ""
        set_jenkins_status_aborted(context, abort_comment_url)
        logger.info("Abort processed - jenkins status set to Aborted")
        return

    # Process the pending build/test command if present
    if not context.pending_build_test_command:
        return

    comment, result = context.pending_build_test_command
    comment_id = comment.id
    user = comment.user.login
    timestamp = get_comment_timestamp(comment)
    comment_url = getattr(comment, "html_url", None) or get_comment_url(context, comment_id)

    if result.verb == "build":
        _execute_build_test_command(context, comment_id, user, result)
    else:
        # Test command - check jenkins status URL to avoid duplicate triggers
        jenkins_url = get_jenkins_status_url(context)

        if jenkins_url and jenkins_url == comment_url:
            logger.info(
                f"Skipping test command (comment {comment_id}) - jenkins status already set for this comment"
            )
            return

        if _execute_build_test_command(context, comment_id, user, result):
            # Update jenkins status URL to this comment's URL
            set_jenkins_status_url(context, comment_url, user, timestamp)


def get_jenkins_status(context: PRContext) -> Optional[Any]:
    """
    Get the full bot/{prId}/jenkins commit status object.

    Args:
        context: PR processing context

    Returns:
        Status object, or None if status doesn't exist
    """
    if not context.pr:
        return None

    pr_id = context.issue.number
    status_context = f"bot/{pr_id}/jenkins"

    return context.get_commit_status(status_context)


def initialize_jenkins_status(context: PRContext) -> None:
    """
    Initialize the bot/{prId}/jenkins commit status if not already set.

    Sets status to 'pending' with "Waiting for authorized user to issue the test command."
    if there's no existing status for the current head commit.

    This should be called early in process_pr to ensure the status exists.

    Does NOT create a new status if the PR is closed and no jenkins status exists.

    Args:
        context: PR processing context
    """
    if not context.pr:
        return

    jenkins_status = get_jenkins_status(context)

    # If no jenkins status exists, set it to waiting (unless PR is closed)
    if not jenkins_status:
        # Don't create jenkins status for closed PRs
        if context.pr.state == "closed":
            logger.debug("Skipping jenkins status creation for closed PR")
            return
        set_jenkins_status_waiting(context)
        return

    # Check if status is from a test request (has "requested by" in description)
    # If so, don't overwrite it - tests are in progress or completed
    description = jenkins_status.description or ""
    if " requested by " in description:
        return

    # Check if status is already in waiting or aborted state
    if "Waiting for authorized user" in description:
        return
    if "Aborted, waiting for" in description:
        return

    # For any other state, keep it as is (could be legacy status)
    logger.debug(f"Jenkins status exists with description: {description}")


def has_unknown_release_error(context: PRContext) -> bool:
    """
    Check if there's an error status for cms/{prId}/unknown/release.

    This indicates that tests failed to start properly and should be re-triggered.

    Args:
        context: PR processing context

    Returns:
        True if there's an error status for unknown/release
    """
    if not context.pr:
        return False

    pr_id = context.issue.number
    error_context = f"cms/{pr_id}/unknown/release"

    status = context.get_commit_status(error_context)
    return status is not None and status.state == "error"


def set_jenkins_status_url(
    context: PRContext, url: str, user: Optional[str] = None, timestamp: Optional[datetime] = None
) -> bool:
    """
    Set the bot/{prId}/jenkins commit status when tests are requested.

    Sets status to 'success' with description "Tests requested by {user} at {time} UTC."
    This is used to track which test command comment triggered the current test,
    so we don't re-trigger the same test on subsequent runs.

    Args:
        context: PR processing context
        url: URL to set as the status target_url (typically the comment URL)
        user: Username who triggered the test (for description)
        timestamp: When the test was triggered (for description)

    Returns:
        True if status was queued successfully
    """
    if not context.pr:
        return False

    pr_id = context.issue.number
    status_context = f"bot/{pr_id}/jenkins"

    try:
        head_sha = context.pr.head.sha

        # Build description with user and timestamp
        if user and timestamp:
            # Format timestamp as UTC
            ts_str = timestamp.strftime("%Y-%m-%d %H:%M:%S")
            description = f"Tests requested by {user} at {ts_str} UTC."
        else:
            description = "Tests requested."

        # Queue status update - state is 'success' to indicate tests were requested
        context.queue_status_update(
            state="success",
            description=description,
            context_name=status_context,
            target_url=url,
            sha=head_sha,
        )

        logger.info(f"Queued jenkins status URL: {url}")
        return True
    except Exception as e:
        logger.error(f"Error queuing jenkins status: {e}")
        return False


def set_jenkins_status_waiting(context: PRContext) -> bool:
    """
    Set the bot/{prId}/jenkins commit status to waiting for test command.

    Sets status to 'pending' with description "Waiting for authorized user to issue the test command."
    This should be called when a new commit is pushed.

    Args:
        context: PR processing context

    Returns:
        True if status was queued successfully
    """
    if not context.pr:
        return False

    pr_id = context.issue.number
    status_context = f"bot/{pr_id}/jenkins"

    try:
        head_sha = context.pr.head.sha

        context.queue_status_update(
            state="pending",
            description="Waiting for authorized user to issue the test command.",
            context_name=status_context,
            target_url="",
            sha=head_sha,
        )

        logger.info("Set jenkins status to waiting for test command")
        return True
    except Exception as e:
        logger.error(f"Error setting jenkins status to waiting: {e}")
        return False


def set_jenkins_status_aborted(context: PRContext, url: str = "") -> bool:
    """
    Set the bot/{prId}/jenkins commit status to aborted.

    Sets status to 'pending' with description "Aborted, waiting for authorized user to issue the test command."
    This is used after processing the abort command to prevent continuously triggering abort.

    Args:
        context: PR processing context
        url: URL to set as target_url (typically the abort comment URL)

    Returns:
        True if status was queued successfully
    """
    if not context.pr:
        return False

    pr_id = context.issue.number
    status_context = f"bot/{pr_id}/jenkins"

    try:
        head_sha = context.pr.head.sha

        context.queue_status_update(
            state="pending",
            description="Aborted, waiting for authorized user to issue the test command.",
            context_name=status_context,
            target_url=url,
            sha=head_sha,
        )

        logger.info("Set jenkins status to aborted")
        return True
    except Exception as e:
        logger.error(f"Error setting jenkins status to aborted: {e}")
        return False


def update_test_parameters_status(context: PRContext) -> bool:
    """
    Update the bot/{prId}/test_parameters commit status.

    The status description is formatted as: {comment_id}:{message}
    where message is either:
    - Error message if there were parsing errors (prefixed with "ERRORS: ")
    - JSON dump of test_params (sorted keys)
    - "No special test parameter set." if no params

    Args:
        context: PR processing context

    Returns:
        True if status was updated successfully
    """
    if not context.pr or not context.issue:
        return False

    pr_id = context.issue.number
    status_context = f"bot/{pr_id}/test_parameters"

    # Build the status message
    comment_id = context.test_params_comment_id

    if context.test_params_errors:
        # There were errors parsing parameters
        test_params_msg = f"ERRORS: {context.test_params_errors}"
        state = "error"
    elif context.test_params:
        # Have valid parameters
        test_params_msg = json.dumps(context.test_params, sort_keys=True)
        state = "success"
    else:
        # No parameters set
        test_params_msg = "No special test parameter set."
        state = "success"

    # Format: {comment_id}:{message}
    if comment_id:
        description = f"{comment_id}:{test_params_msg}"
    else:
        description = test_params_msg

    # Truncate if too long (GitHub limit is 140 chars)
    if len(description) > 140:
        description = description[:135] + "..."

    # Check if we need to update (compare with existing status)
    try:
        head_sha = context.pr.head.sha

        # Check existing status using cached statuses
        existing_status = context.get_commit_status(status_context)

        # Only update if different or new
        if existing_status and existing_status.description == description:
            logger.debug(f"Test parameters status unchanged: {description}")
            return True

        if not existing_status and not context.test_params and not context.test_params_errors:
            # No existing status and no params to set
            logger.debug("No test parameters status to set")
            return True

        target_url = context.test_params_comment_url or ""

        # Queue status update (will be set at end of processing)
        context.queue_status_update(
            state=state,
            description=description,
            context_name=status_context,
            target_url=target_url,
            sha=head_sha,
        )

        logger.info(f"Queued test_parameters status: {description}")
        return True

    except Exception as e:
        logger.error(f"Error queuing test_parameters status: {e}")
        return False


def _execute_build_test_command(
    context: PRContext, comment_id: int, user: str, result: "TestCmdResult"
) -> bool:
    """
    Execute a build/test command (internal helper).

    Args:
        context: PR processing context
        comment_id: Comment ID that triggered this
        user: User who triggered the command
        result: Parsed test command result

    Returns:
        True if command was executed successfully
    """
    # Check if required signatures (PRE_CHECKS) are present
    signing_checks = context.get_signing_checks_for_pr()
    required_categories = signing_checks.pre_checks
    if required_categories:
        category_states = compute_category_approval_states(context)
        missing_signatures = []

        for cat in required_categories:
            state = category_states.get(cat, ApprovalState.PENDING)
            if state != ApprovalState.APPROVED:
                missing_signatures.append(cat)

        if missing_signatures:
            msg = f"Cannot trigger {result.verb}: missing required signatures for {', '.join(missing_signatures)}"
            logger.info(msg)
            context.messages.append(msg)
            return False

    # Start with defaults from 'test parameters:' command
    # Command values override test_params values
    workflows = result.workflows if result.workflows else []
    prs = result.prs if result.prs else []
    queue = result.queue or ""
    build_full = bool(result.full)
    extra_packages = result.addpkg if result.addpkg else []

    # Apply test_params as defaults (only if not specified in command)
    if context.test_params:
        if not workflows and "WORKFLOWS" in context.test_params:
            workflows = context.test_params["WORKFLOWS"].split(",")
        if not prs and "PULL_REQUESTS" in context.test_params:
            prs = context.test_params["PULL_REQUESTS"].split(",")
        if not queue and "RELEASE_FORMAT" in context.test_params:
            queue = context.test_params["RELEASE_FORMAT"]
        if not extra_packages and "EXTRA_PACKAGES" in context.test_params:
            extra_packages = context.test_params["EXTRA_PACKAGES"].split(",")
        # Note: build_full from command always takes precedence

    # Normalize PR references (full URLs / bare #N -> ORG/REPO#N), as the Jenkins
    # job cannot check out a PR given by a full URL.
    prs = get_prs_list_from_string(",".join(prs), f"{context.repo_org}/{context.repo_name}")

    # Create test request
    request = TestRequest(
        verb=result.verb,
        workflows=",".join(sorted(set(workflows))) if workflows else "",
        prs=sorted(prs) if prs else [],
        queue=queue,
        build_full=build_full,
        extra_packages=",".join(sorted(set(extra_packages))) if extra_packages else "",
        triggered_by=user,
        comment_id=comment_id,
    )

    # Check for duplicate test (same parameters)
    existing_keys = {t.test_key for t in context.tests_to_run}
    if request.test_key in existing_keys:
        logger.info(f"Duplicate test request ignored: {request.test_key}")
        return True  # Still return True as the command was valid

    context.tests_to_run.append(request)
    logger.info(f"{result.verb.capitalize()} triggered by {user}: {request}")

    return True


# =============================================================================
# FILE STATE MANAGEMENT
# =============================================================================


def get_pr_files_info(pr) -> tuple[dict[str, str], list[str]]:
    """
    Get all files in the PR with their blob SHAs and changed file list.

    Fetches pr.get_files() once and returns both:
    - Dict mapping filename to blob_sha (for files with SHAs)
    - List of changed filenames including previous filenames for renames

    Returns:
        Tuple of (files_with_sha, changed_files_list)
    """
    files = {}
    changed_files = []
    for f in pr.get_files():
        # For deleted files, sha might be None
        if f.sha:
            files[f.filename] = f.sha
        changed_files.append(f.filename)
        # Include previous filename for renamed files
        if f.previous_filename:
            changed_files.append(f.previous_filename)
    return files, changed_files


def load_pr_files_info(context: "PRContext") -> tuple[dict[str, str], list[str]]:
    """
    Get the PR's files (filename -> blob SHA) and changed file names, using
    the snapshot in the bot cache when the head commit and base branch are
    unchanged since it was taken, so that pr.get_files() is only called after
    a push or a retarget. Otherwise fetches the files and refreshes the snapshot.
    """
    pr = context.pr
    head_sha = getattr(getattr(pr, "head", None), "sha", None)
    base_ref = getattr(getattr(pr, "base", None), "ref", None)
    can_cache = isinstance(head_sha, str) and isinstance(base_ref, str)

    snap = context.cache.files_snapshot
    if can_cache and snap and snap.head_sha == head_sha and snap.base_ref == base_ref:
        logger.debug(f"PR files unchanged since {head_sha[:8]}, using cached file list")
        return dict(snap.files), snap.changed_files()

    if not can_cache:
        reason = "head SHA / base ref not available"
    elif snap is None:
        reason = "no file list in the bot cache yet"
    elif snap.head_sha != head_sha:
        reason = f"head changed ({snap.head_sha[:8]} -> {head_sha[:8]})"
    else:
        reason = f"base changed ({snap.base_ref} -> {base_ref})"
    logger.info(f"Fetching PR files: {reason}")
    files_with_sha, chg_files = get_pr_files_info(pr)
    # A name containing "::" can't be stored as a "filename::sha" key
    if can_cache and not any("::" in name for name in files_with_sha):
        extra = [f for f in dict.fromkeys(chg_files) if f not in files_with_sha]
        context.cache.files_snapshot = PRFilesSnapshot(
            head_sha=head_sha, base_ref=base_ref, files=dict(files_with_sha), extra_names=extra
        )
    return files_with_sha, chg_files


def get_pr_files(pr) -> dict[str, str]:
    """
    Get all files in the PR with their blob SHAs.

    Returns:
        Dict mapping filename to blob_sha
    """
    files, _ = get_pr_files_info(pr)
    return files


def update_file_states(context: PRContext) -> tuple[set[str], set[str], set[str]]:
    """
    Update file states based on current PR state.

    Updates current_file_versions in cache with the current file version keys.

    When a file is reverted to base (no longer appears in pr.get_files()), it is:
    - Removed from the cache (cache.file_versions)
    - Removed from current_file_versions
    - Its categories are no longer required for signatures

    Returns:
        Tuple of (changed_files, new_categories, removed_categories):
        - changed_files: Set of filenames that changed since last check
        - new_categories: Set of categories that are new (not seen before in this PR)
        - removed_categories: Set of categories that are no longer required (files reverted)
    """
    current_files = context.get_pr_files_with_sha()
    changed_files = set()
    new_categories = set()

    # Get commit timestamp (PyGithub returns datetime)
    now = datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")
    if context.last_commit:
        try:
            commit_ts = ensure_tz_aware(context.last_commit.commit.author.date)
            now = commit_ts.isoformat().replace("+00:00", "Z")
        except AttributeError:
            pass

    # Get categories that were already known before this update
    # (from cached file versions)
    old_categories = set()
    for fv_key in context.cache.file_versions:
        if fv_key in context.cache.file_versions:
            old_categories.update(context.cache.file_versions[fv_key].categories)

    # Build list of current file version keys
    current_fv_keys = []

    for filename, blob_sha in current_files.items():
        fv_key = f"{filename}::{blob_sha}"
        current_fv_keys.append(fv_key)

        if fv_key not in context.cache.file_versions:
            # New file version - recalculate categories
            categories = get_file_l2_categories(context.repo_config, filename)
            context.cache.file_versions[fv_key] = FileVersion(
                filename=filename,
                blob_sha=blob_sha,
                timestamp=now,
                categories=categories,
            )
            changed_files.add(filename)

            # Track categories that are new to this PR
            for cat in categories:
                if cat not in old_categories:
                    new_categories.add(cat)

    # Check for files that were removed (reverted to base)
    # Old files are in cache.file_versions (from previous run)
    # New files are in current_files (from pr.get_files() this run)
    old_filenames = set()
    removed_fv_keys = []
    removed_categories = set()

    # Get all filenames from cached file versions
    for fv_key in context.cache.file_versions:
        if "::" in fv_key:
            filename = fv_key.split("::")[0]
            old_filenames.add(filename)
            # If file is no longer in PR, it was reverted to base
            if filename not in current_files:
                removed_fv_keys.append(fv_key)
                # Track categories from removed files
                if fv_key in context.cache.file_versions:
                    removed_categories.update(context.cache.file_versions[fv_key].categories)

    # Track reverted files as "changed"
    for filename in old_filenames:
        if filename not in current_files:
            changed_files.add(filename)

    # Remove reverted files from cache
    # When a file is reverted to base, it's removed from pr.get_files()
    # We need to remove it from cache so its categories are no longer required
    if removed_fv_keys:
        logger.info(f"Removing {len(removed_fv_keys)} reverted file(s) from cache")
        for fv_key in removed_fv_keys:
            if fv_key in context.cache.file_versions:
                removed_fv = context.cache.file_versions.pop(fv_key)
                logger.debug(f"Removed reverted file from cache: {removed_fv.filename}")

    # Filter removed_categories to only include categories that are no longer needed
    # A category is truly "removed" if no remaining files have it
    remaining_categories = set()
    for fv_key in current_fv_keys:
        if fv_key in context.cache.file_versions:
            remaining_categories.update(context.cache.file_versions[fv_key].categories)

    removed_categories = removed_categories - remaining_categories

    # Update current file versions
    context.cache.current_file_versions = current_fv_keys
    logger.debug(
        f"Updated file states: {len(current_fv_keys)} files, {len(changed_files)} changed, "
        f"{len(new_categories)} new categories, {len(removed_categories)} removed categories"
    )

    return changed_files, new_categories, removed_categories


# =============================================================================
# REACTION MANAGEMENT
# =============================================================================


def set_comment_reaction(
    context: PRContext,
    comment: IssueComment,
    comment_id: int,
    success: bool,
) -> None:
    """
    Set reaction on a comment based on command success.

    Uses cache to avoid redundant API calls.
    Skips bot's own comments (bot shouldn't react to itself).
    Always removes the opposite reaction if present (comment should have only one bot reaction).

    Args:
        context: PR processing context
        comment: The comment object
        comment_id: Comment ID
        success: True for +1 reaction, False for -1 reaction
    """
    # Don't put reactions on bot's own comments
    if (
        context.cmsbuild_user
        and hasattr(comment, "user")
        and comment.user
        and comment.user.login == context.cmsbuild_user
    ):
        logger.debug(f"Skipping reaction on bot's own comment {comment_id}")
        return

    desired_reaction = REACTION_PLUS_ONE if success else REACTION_MINUS_ONE
    opposite_reaction = REACTION_MINUS_ONE if success else REACTION_PLUS_ONE
    cached_reaction = context.cache.get_cached_reaction(comment_id)

    # If reaction already matches, no action needed
    if cached_reaction == desired_reaction:
        logger.debug(f"Comment {comment_id} already has {desired_reaction} reaction (cached)")
        return

    # Need to update reaction
    if context.dry_run:
        logger.info(f"[DRY RUN] Would set {desired_reaction} reaction on comment {comment_id}")
    else:
        try:
            # Remove any existing bot reactions (both old cached and opposite)
            # This ensures comment only has one reaction from bot
            try:
                for reaction in comment.get_reactions():
                    if (
                        reaction.user.login == context.cmsbuild_user
                        and reaction.content
                        in (cached_reaction, opposite_reaction, desired_reaction)
                        and reaction.content != desired_reaction
                    ):
                        # reaction.delete()
                        comment.delete_reaction(reaction.id)
                        logger.debug(
                            f"Removed {reaction.content} reaction from comment {comment_id}"
                        )
            except Exception as e:
                logger.warning(f"Failed to remove old reaction: {e}")

            # Add new reaction
            comment.create_reaction(desired_reaction)
            logger.debug(f"Set {desired_reaction} reaction on comment {comment_id}")

        except Exception as e:
            logger.warning(f"Failed to set reaction on comment {comment_id}: {e}")
            return

    # Update cache
    context.cache.set_reaction(comment_id, desired_reaction)


# =============================================================================
# COMMENT PROCESSING
# =============================================================================


def ensure_tz_aware(dt: datetime) -> datetime:
    """
    Ensure a datetime object is timezone-aware (UTC).

    PyGithub 1.56 returns tz-naive datetimes that are actually UTC.
    This function adds UTC timezone info to naive datetimes.

    Args:
        dt: A datetime object (may be naive or aware)

    Returns:
        Timezone-aware datetime in UTC
    """
    if dt.tzinfo is None:
        # Naive datetime - assume it's UTC (as GitHub always returns Zulu time)
        return dt.replace(tzinfo=timezone.utc)
    return dt


def parse_timestamp(ts: Union[str, datetime]) -> Optional[datetime]:
    """
    Parse an ISO format timestamp string to timezone-aware datetime.

    Always returns UTC timezone-aware datetime.
    """
    if not ts:
        return None
    try:
        # Handle various ISO formats
        ts = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts)
        return ensure_tz_aware(dt)
    except ValueError:
        return None


def get_comment_timestamp(comment) -> datetime:
    """
    Get the timestamp of a comment as timezone-aware datetime.

    PyGithub returns datetime objects for timestamps. We just ensure they're tz-aware.
    """
    return ensure_tz_aware(comment.created_at)


def check_command_acl(
    _context: PRContext, command: Command, user: CommandUser, _timestamp: datetime
) -> bool:
    """Check if user has permission to run a command."""
    if command.acl is None:
        return True

    if callable(command.acl):
        return command.acl(user)

    # acl is an Iterable[str] - check if user is in allowlist or has required L2 membership
    acl_items = list(command.acl)  # Convert to list for iteration
    if user.login in acl_items:
        return True

    # Check if user has required L2 membership
    user_categories = user.user_categories
    for required in acl_items:
        if required in user_categories:
            return True

    return False


def get_latest_commit_timestamp(context: PRContext) -> Optional[datetime]:
    """
    Get the timestamp of the latest (most recent) commit in the PR.

    Returns:
        Timestamp of latest commit, or None if no commits
    """
    if not context.last_commit:
        return None

    try:
        commit_date = context.last_commit.commit.author.date
        if commit_date:
            return ensure_tz_aware(commit_date)
    except AttributeError as e:
        logger.debug(f"Could not get commit timestamp: {e}")

    return None


def is_bot_command_reset_on_push(command_line: str) -> bool:
    """
    Check if a command is a bot command that resets on push.

    These are signatures posted by the bot itself (+1, -1, +code-checks, -code-checks).
    """
    if not command_line:
        return False

    for pattern in BOT_COMMANDS_RESET_ON_PUSH:
        if re.match(pattern, command_line, re.IGNORECASE):
            return True
    return False


def should_skip_command_before_latest_commit(
    context: PRContext,
    command: Command,
    command_line: str,
    comment_timestamp: datetime,
    is_bot_comment: bool,
) -> bool:
    """
    Check if a command should be skipped because it's before the latest commit.

    Commands with reset_on_push=True, and bot signatures (code-checks, +1/-1)
    should only apply to the current code state.

    Args:
        context: PR processing context
        command: The command being executed
        command_line: The command line text
        comment_timestamp: When the comment was created
        is_bot_comment: Whether the comment is from the bot

    Returns:
        True if command should be skipped
    """
    if not context.is_pr:
        return False

    latest_commit_ts = get_latest_commit_timestamp(context)
    if latest_commit_ts is None:
        return False

    # Check if comment is before latest commit
    if comment_timestamp >= latest_commit_ts:
        return False  # Comment is after latest commit, don't skip

    # Check if this command has reset_on_push property set
    if command.reset_on_push:
        logger.debug(f"Skipping command '{command.name}' - comment is before latest commit")
        return True

    # Check if this is a bot command that resets on push
    if is_bot_comment and is_bot_command_reset_on_push(command_line):
        logger.debug(f"Skipping bot command '{command_line}' - comment is before latest commit")
        return True

    return False


def process_comment(context: PRContext, comment, use_cached: bool = False) -> None:
    """
    Process a single comment for commands.

    Iterates through all matching commands until one returns True (success)
    or False (explicit failure). If a handler returns None, the next matching
    command is tried (fallthrough).

    Args:
        context: PR processing context
        comment: The comment object
        use_cached: If True, skip setting reactions (comment was already processed before)
    """
    command_line, bot_mentioned = extract_command_line(comment.body or "", context.cmsbuild_user)
    if not command_line:
        return

    user = CommandUser(
        login=comment.user.login, context=context, timestamp=get_comment_timestamp(comment)
    )
    timestamp = get_comment_timestamp(comment)

    if not (user.is_valid_commenter or user.is_requestor):
        logger.info(
            f"Not processing comment {comment.id}: not a valid commenter and not a requestor"
        )
        return

    comment_id = comment.id
    is_bot = context.cmsbuild_user and user.is_cmsbuild_user

    # Try each matching command until one handles it (returns True or False)
    command_handled = False
    for cmd, match in context.command_registry.find_commands(command_line, is_pr=context.is_pr):
        # Check if command should be skipped because it's before the latest commit
        if should_skip_command_before_latest_commit(context, cmd, command_line, timestamp, is_bot):
            # Only cache signature commands (approve/reject) - other commands don't need caching
            if not use_cached and cmd.name in ("approve", "reject"):
                context.cache.comments[str(comment_id)] = CommentInfo(
                    timestamp=timestamp.isoformat() if timestamp else "",
                    first_line=command_line,
                    ctype=cmd.name,
                    user=user.login,
                    locked=True,  # Mark as locked so it won't be re-processed
                )
            logger.debug(
                f"Skipped command '{cmd.name}' from comment {comment_id} (before latest commit)"
            )
            command_handled = True
            break

        # Check ACL
        if not check_command_acl(context, cmd, user, timestamp):
            logger.info(f"User {user.login} not authorized for command: {cmd.name}")
            # Set -1 reaction for unauthorized (skip if re-processing cached)
            if not use_cached:
                set_comment_reaction(context, comment, comment_id, success=False)
            command_handled = True
            break

        # Execute command - handler returns:
        #   True  = success (stop processing)
        #   False = failure (stop processing)
        #   None  = doesn't apply, try next command (fallthrough)
        logger.info(f"Trying command '{cmd.name}' from user {user.login} (comment {comment_id})")
        try:
            result = cmd.handler(context, match, comment)
        except Exception as e:
            logger.error(f"Command handler error: {e}")
            result = False

        if result is None:
            # Handler returned None - command doesn't apply, try next match
            logger.debug(f"Command '{cmd.name}' returned None, trying next match")
            continue

        # Command handled (success or failure)
        command_handled = True
        # Set reaction (skip if re-processing cached comment)
        if not use_cached:
            set_comment_reaction(context, comment, comment_id, success=result)
        break

    # If bot was mentioned but no command matched or handled, react with -1
    if not command_handled and bot_mentioned and not use_cached:
        logger.info(f"Bot mentioned but command not recognized: {command_line}")
        set_comment_reaction(context, comment, comment_id, success=False)


def get_last_commit_timestamp(context: PRContext) -> Optional[datetime]:
    """
    Get timestamp of the last commit in the PR.

    Returns:
        Timestamp of last commit, or None if no commits
    """
    if not context.last_commit:
        return None

    try:
        commit_date = context.last_commit.commit.author.date
        if commit_date:
            return ensure_tz_aware(commit_date)
    except AttributeError as e:
        logger.warning(f"Failed to get timestamp from last commit: {e}")

    return None


def has_commit_after(last_commit_ts: Optional[datetime], comment_timestamp: datetime) -> bool:
    """
    Check if the last commit is after the given comment timestamp.

    Args:
        last_commit_ts: Timestamp of the last commit, or None
        comment_timestamp: Timestamp to check against

    Returns:
        True if the last commit is after the comment timestamp
    """
    if last_commit_ts is None:
        return False
    return last_commit_ts > comment_timestamp


def process_all_comments(context: PRContext) -> None:
    """
    Process all comments on the PR/Issue.

    This function handles:
    1. Locking signatures that have a commit after them
    2. Detecting deleted comments (remove from cache if not locked)
    3. Processing ALL comments:
       - Locked comments: Use cached signature data (signatures are read from cache)
       - Non-locked cached comments: Re-process (to apply side effects like holds)
       - New comments: Process fully

    Uses context.comments which should be populated before calling this function.
    """
    # Use comments from context (already fetched once)
    current_comments = context.comments
    current_comment_ids = {str(cid) for cid in current_comments}

    # Get last commit timestamp for locking logic (only for PRs)
    last_commit_ts = get_last_commit_timestamp(context) if context.is_pr else None

    # First pass: lock any signatures that have commits after them
    for comment_id, comment_info in context.cache.comments.items():
        if comment_info.locked:
            continue  # Already locked

        # Only lock signature commands (+1, -1)
        if comment_info.ctype not in ("+1", "-1"):
            continue

        comment_ts = parse_timestamp(comment_info.timestamp)
        if comment_ts and has_commit_after(last_commit_ts, comment_ts):
            comment_info.locked = True
            logger.debug(f"Locked signature in comment {comment_id} (commit after)")

    # Second pass: handle deleted comments
    deleted_comment_ids = []
    for comment_id in list(context.cache.comments.keys()):
        if comment_id not in current_comment_ids:
            comment_info = context.cache.comments[comment_id]
            if comment_info.locked:
                # Keep locked signatures even if comment is deleted
                # Signature data is already in cache, will be read by compute_category_approval_states
                logger.debug(f"Keeping locked signature from deleted comment {comment_id}")
            else:
                # Remove unlocked comment from cache
                deleted_comment_ids.append(comment_id)
                logger.info(f"Removing deleted comment {comment_id} from cache")

    for comment_id in deleted_comment_ids:
        del context.cache.comments[comment_id]
        # Also remove reaction cache for deleted comment
        if comment_id in context.cache.emoji:
            del context.cache.emoji[comment_id]

    # Third pass: process current comments (sorted by ID for chronological order)
    sorted_comments = sorted(current_comments.values(), key=lambda c: c.id)

    for comment in sorted_comments:
        comment_id = str(comment.id)
        cached_info = context.cache.comments.get(comment_id)

        if cached_info:
            if cached_info.locked:
                # Locked comment - signature data is already in cache
                # Will be read by compute_category_approval_states
                # Don't re-process (would invalidate the locked signature)
                logger.debug(f"Skipping locked comment {comment_id} (using cached signature)")
                continue

            # Check if comment was edited by comparing preprocessed first line
            current_first_line, _ = extract_command_line(comment.body or "", context.cmsbuild_user)
            current_first_line = current_first_line or ""
            if cached_info.first_line != current_first_line:
                # Comment was edited - remove old info and re-process fully
                logger.info(f"Comment {comment_id} was edited, re-processing")
                del context.cache.comments[comment_id]
                if comment_id in context.cache.emoji:
                    del context.cache.emoji[comment_id]
                process_comment(context, comment, use_cached=False)
            else:
                # Comment unchanged - re-process to apply side effects (e.g., holds)
                # but skip setting reactions since we already did that
                process_comment(context, comment, use_cached=True)
        else:
            # New comment - process fully
            process_comment(context, comment, use_cached=False)


# =============================================================================
# CATEGORY AND STATE COMPUTATION
# =============================================================================


def get_current_categories(context: PRContext) -> dict[str, set[str]]:
    """
    Get all categories and their associated file version keys from current PR state.

    Categories come from multiple sources:
    1. Automatic assignment: file → package → categories (stored in FileVersion.categories)
    2. Manual assignment: 'assign'/'unassign' commands (stored in context.signing_categories)
    3. PRE_CHECKS: Categories required before tests (from repo_config)
    4. EXTRA_CHECKS: Categories required for merge (from repo_config)

    Returns:
        Dict mapping category name to set of file version keys (filename::sha)
    """
    categories: dict[str, set[str]] = {}

    # Issues have no files: the categories are exactly the assigned ones
    if not context.is_pr:
        return {cat: set() for cat in context.signing_categories}

    current_files = context.cache.current_file_versions

    if not current_files:
        return categories

    # Get categories from file versions (automatic assignment)
    for fv_key in current_files:
        if fv_key in context.cache.file_versions:
            fv = context.cache.file_versions[fv_key]
            for cat in fv.categories:
                if cat not in categories:
                    categories[cat] = set()
                categories[cat].add(fv_key)

    # Add manually assigned categories from context.signing_categories
    # (populated by assign/unassign command handlers during comment processing)
    # Only add categories that don't already have files assigned
    # (i.e., categories that were manually assigned but have no automatic file mapping)
    for cat in context.signing_categories:
        if cat not in categories:
            # This is a manually assigned category with no automatic file mapping
            # Add all current files to it
            categories[cat] = set(current_files)

    # Add PRE_CHECKS and EXTRA_CHECKS categories from get_signing_checks
    # These are required signatures that apply to all files
    signing_checks = context.get_signing_checks_for_pr()

    for cat in signing_checks.pre_checks + signing_checks.extra_checks:
        if cat not in categories:
            categories[cat] = set()
        # These categories apply to all files
        categories[cat].update(current_files)

    return categories


def get_files_for_categories(context: PRContext, categories: list[str]) -> list[str]:
    """
    Get current file version keys for the specified categories.

    When signing categories, this returns the files that the signature covers.
    The signature is valid only while these exact file versions are current.

    Args:
        context: PR processing context
        categories: List of category names being signed

    Returns:
        List of file version keys (filename::sha) for files in those categories
    """
    all_categories = get_current_categories(context)
    signed_files: set[str] = set()

    for cat in categories:
        if cat in all_categories:
            signed_files.update(all_categories[cat])

    return sorted(signed_files)


def is_signature_valid_for_category(
    context: PRContext, comment_info: CommentInfo, current_category_files: set[str]
) -> bool:
    """
    Check if a signature is still valid for a specific category.

    A signature for a category is valid if:
    1. All files that were signed are still current (haven't changed)
    2. All current files in the category were covered by the signature (no new files added)

    Note: the caller (compute_category_approval_states) already filters
    comment_info to the relevant category before calling this - and
    current_category_files is already scoped to that category - so no
    category name is needed here.

    Args:
        context: PR processing context
        comment_info: The signature comment info
        current_category_files: Current file version keys for this category

    Returns:
        True if signature is still valid for this category, False otherwise
    """
    if not context.is_pr:
        # Issues have no files: a signature stays valid
        return True

    if not comment_info.signed_files:
        # No files recorded - signature is invalid (legacy or error)
        return False

    signed_files_set = set(comment_info.signed_files)
    current_files_set = set(context.cache.current_file_versions)

    # Check 1: All signed files must still be current (haven't changed)
    for signed_file in signed_files_set:
        if signed_file not in current_files_set:
            # This file has changed since signing
            return False

    # Check 2: All current files in this category must have been signed
    # (No new files added to the category since signing)
    for current_file in current_category_files:
        if current_file not in signed_files_set:
            # New file added to category since signing
            return False

    return True


def compute_category_approval_states(context: PRContext) -> dict[str, ApprovalState]:
    """
    Compute approval state for each category based on signatures.

    A signature for a category is valid only if:
    1. All files signed are still current (haven't changed)
    2. No new files have been added to the category since signing

    Special handling:
    - 'tests' category: Determined by CI commit statuses, not user comments
    - Pre-check categories (e.g., 'code-checks'): Determined by commit statuses

    Returns:
        Dict mapping category name to approval state
    """
    categories = get_current_categories(context)
    category_states: dict[str, ApprovalState] = {}

    # Get pre-checks list for special handling
    signing_checks = context.get_signing_checks_for_pr()
    pre_checks = set(signing_checks.pre_checks)

    for cat_name, cat_files in categories.items():
        # Special handling for 'tests' category - determined by CI status
        if cat_name == "tests" and context.is_pr:
            category_states[cat_name] = _get_tests_approval_state(context)
            continue

        # Special handling for pre-checks - determined by commit status
        if cat_name in pre_checks:
            category_states[cat_name] = _get_pre_check_approval_state(context, cat_name)
            continue

        # Find valid signatures for this category from comments
        approved = False
        rejected = False

        for comment_info in context.cache.comments.values():
            if comment_info.ctype not in ("+1", "-1"):
                continue
            if cat_name not in comment_info.categories:
                continue
            if not is_signature_valid_for_category(context, comment_info, cat_files):
                continue

            if comment_info.ctype == "+1":
                approved = True
            elif comment_info.ctype == "-1":
                rejected = True

        if rejected:
            category_states[cat_name] = ApprovalState.REJECTED
        elif approved:
            category_states[cat_name] = ApprovalState.APPROVED
        else:
            category_states[cat_name] = ApprovalState.PENDING

    return category_states


def _get_tests_approval_state(context: PRContext) -> ApprovalState:
    """
    Get the approval state for the 'tests' category based on CI status.

    The tests category is special - it's determined by GitHub commit statuses
    from Jenkins CI, not by user comments.

    Logic:
    1. If there's an unknown/release error, tests are pending (failed to start)
    2. Check pending_status_updates for jenkins status changes in current run
    3. Check jenkins status for "requested by" - if present, tests are STARTED
    4. Use the required tests if there are any (even if still pending), otherwise the
       optional tests (v1 behaviour)
    5. Map CI status to approval state:
       - All success -> APPROVED
       - Any error (required or optional) -> REJECTED (APPROVED if failures are ignored)
       - Any pending or no tests -> PENDING/STARTED

    Returns:
        ApprovalState for the tests category
    """
    # Check for unknown/release error - this means tests failed to start
    # and should be considered pending (not failed)
    if has_unknown_release_error(context):
        return ApprovalState.PENDING

    lab_stats = check_ci_test_completion(context)

    # As in v1: "required" tests take precedence as soon as they exist - even while still
    # pending - and "optional" tests are only used when there are no required tests.
    # Both give the same result: all done and OK -> approved, any failure -> rejected.
    state_key = "required" if get_ci_test_statuses(context).get("required") else "optional"
    test_result = lab_stats.get(state_key) if lab_stats else None

    if test_result is None:
        # No (complete) test results yet - check if tests have been requested
        # First check pending_status_updates for changes in current run (e.g., abort)
        pr_id = context.issue.number if context.issue else None
        if pr_id:
            jenkins_context = f"bot/{pr_id}/jenkins"
            if jenkins_context in context.pending_status_updates:
                _sha, _state, description, _target_url = context.pending_status_updates[
                    jenkins_context
                ]
                # If aborted, tests are pending (not started)
                if description.startswith("Aborted"):
                    return ApprovalState.PENDING
                if "requested by" in description.lower():
                    return ApprovalState.STARTED

        # Fall back to frozen jenkins status
        jenkins_status = get_jenkins_status(context)
        if jenkins_status:
            description = jenkins_status.description or ""
            if "requested by" in description.lower():
                return ApprovalState.STARTED
        return ApprovalState.PENDING

    if test_result == "success":
        return ApprovalState.APPROVED

    # Failed tests (required or optional, as in v1): rejected unless failures are ignored
    if context.ignore_tests_rejected:
        return ApprovalState.APPROVED
    return ApprovalState.REJECTED


def _get_pre_check_approval_state(context: PRContext, pre_check: str) -> ApprovalState:
    """
    Get the approval state for a pre-check category based on commit status.

    Pre-checks (like code-checks) use commit statuses as the source of truth,
    similar to tests. The status is set when:
    - Auto-triggered: pending
    - Signed with +pre_check: success
    - Signed with -pre_check: error

    Also checks pending_status_updates for status changes queued in the current
    processing run, since commit status cache is frozen during processing.

    Args:
        context: PR processing context
        pre_check: Pre-check category name (e.g., "code-checks")

    Returns:
        ApprovalState for the pre-check category
    """
    if not context.pr:
        return ApprovalState.PENDING

    pr_id = context.issue.number
    status_context = f"cms/{pr_id}/{pre_check}"

    # First, check if there's a pending status update for this pre-check
    # (queued during this processing run)
    if status_context in context.pending_status_updates:
        _sha, state, _description, _target_url = context.pending_status_updates[status_context]
        if state == "success":
            return ApprovalState.APPROVED
        elif state in ("error", "failure"):
            return ApprovalState.REJECTED
        else:
            return ApprovalState.PENDING

    # Fall back to the frozen commit status from the start of processing
    status = context.get_commit_status(status_context)

    if status:
        if status.state == "success":
            return ApprovalState.APPROVED
        elif status.state in ("error", "failure"):
            return ApprovalState.REJECTED
        else:
            return ApprovalState.PENDING

    # No status found - pending
    return ApprovalState.PENDING


def determine_pr_state(context: PRContext) -> PRState:
    """
    Determine the current PR state.

    1. If merged -> merged
    2. If any L2 category signatures pending/rejected -> signatures-pending
    3. Else -> fully-signed

    L2 categories come from:
    - Automatic assignment based on file ownership
    - Manual assignment via 'assign' command

    Note: fully-signed does NOT wait for code-checks, tests, or orp.
    Those are checked separately (code-checks for test trigger, tests+orp for merge).

    IMPORTANT: "externals" (an extra-check for cmsdist/cms-data/cms-externals/
    cms-org repos) is deliberately NOT in the skip set below, even though it's
    also an "extra check". Unlike tests/orp/code-checks - which are tracked
    separately via CI status or a merge-time check - "externals" has no such
    automated tracking and must be explicitly signed (+externals/-externals)
    like any normal L2 category, so it DOES block fully-signed. Confirmed by
    real recorded PR data (test_cmsdist_start_tests): do not "fix" this by
    deriving the skip set from get_signing_checks_for_pr().pre_checks/extra_checks.
    """
    # Check if already merged
    if context.pr and context.pr.merged:
        return PRState.MERGED

    return determine_signature_state(context)


def determine_signature_state(context: PRContext) -> PRState:
    """
    Determine FULLY_SIGNED / SIGNATURES_PENDING from category signatures only,
    ignoring whether the PR is merged (used for labels, like v1: no "merged" label).
    """
    category_states = compute_category_approval_states(context)

    # Categories to skip for fully-signed determination
    # These are checked separately (code-checks for test trigger, tests+orp for merge)
    # (orp is only skipped for PRs: for issues it must be signed, as in v1)
    skip_for_fully_signed = {"code-checks", "tests"}
    if context.is_pr:
        skip_for_fully_signed.add("orp")

    # Check all L2 categories (from file ownership and manual assignment)
    for cat_name, state in category_states.items():
        # Skip categories that don't block fully-signed
        if cat_name.lower() in skip_for_fully_signed:
            continue
        if state != ApprovalState.APPROVED:
            return PRState.SIGNATURES_PENDING

    return PRState.FULLY_SIGNED


def is_merge_conflict_error(error: Exception) -> bool:
    """
    Whether a failed pr.merge() was refused because of merge conflicts.

    GitHub answers HTTP 405 {"message": "Pull Request has merge conflicts", ...}, which
    PyGithub raises as a GithubException (status / data attributes).
    """
    if getattr(error, "status", None) != 405:
        return False
    data = getattr(error, "data", None)
    message = data.get("message", "") if isinstance(data, dict) else str(data or "")
    return "conflict" in message.lower()


def handle_merge_conflict(context: PRContext) -> None:
    """
    The PR is ready to be merged but has merge conflicts: ask the author to resolve them.

    This is not an error of the bot. The bot tries again whenever it processes the PR
    after the conflict was resolved; post_bot_comment() posts the message only once per head commit.
    """
    logger.warning(f"PR #{context.issue.number} has merge conflicts, not merged")
    context.messages.append("Not merged: the pull request has merge conflicts")
    sha = getattr(context.last_commit, "sha", None)
    comment_id = deterministic_hash(sha) if isinstance(sha, str) else None
    base = context.pr.base.ref if context.pr else "the base branch"
    author = context.issue.user.login
    post_bot_comment(
        context,
        f"{format_mention(context, author)} this pull request is ready to be merged, but it has "
        f"merge conflicts. Please resolve them (e.g. by rebasing or merging {base}) so that it "
        "can be merged.",
        "merge_conflict",
        comment_id,
    )


def automerge_enabled(repo_config: types.ModuleType) -> bool:
    """
    Whether fully signed PRs are merged automatically.

    As in v1 (which merges in every repository) this is on unless the repo
    config explicitly sets AUTOMERGE = False.
    """
    return bool(getattr(repo_config, "AUTOMERGE", True))


def can_merge(context: PRContext) -> bool:
    """
    Check if PR can be merged.

    Conditions:
    1. PR is not in draft state
    2. PR state is fully-signed
    3. No active holds
    4. ORP approved (if in EXTRA_CHECKS)
    5. Tests approved (if in EXTRA_CHECKS)
    6. new-package approved (if in signing_categories)

    Note: fully-signed already checks L2 signatures, but we need to also check
    tests and orp which are excluded from fully-signed determination.
    """
    if not context.is_pr:
        return False

    if context.is_draft:
        return False

    pr_state = determine_pr_state(context)

    if pr_state != PRState.FULLY_SIGNED:
        return False

    if context.holds:
        return False

    category_states = compute_category_approval_states(context)

    # Check if new-package signature is required and approved
    if "new-package" in context.signing_categories:
        new_package_state = category_states.get("new-package", ApprovalState.PENDING)
        if new_package_state != ApprovalState.APPROVED:
            return False

    # Check if ORP is required (in EXTRA_CHECKS)
    signing_checks = context.get_signing_checks_for_pr()
    extra_checks = signing_checks.extra_checks

    if "orp" in [c.lower() for c in extra_checks]:
        orp_state = category_states.get("orp", ApprovalState.PENDING)
        if orp_state != ApprovalState.APPROVED:
            return False

    # Check if tests are required (in EXTRA_CHECKS)
    if "tests" in [c.lower() for c in extra_checks]:
        tests_state = category_states.get("tests", ApprovalState.PENDING)
        if tests_state != ApprovalState.APPROVED:
            return False

    return True


# =============================================================================
# STATUS REPORTING
# =============================================================================


# CI Status prefix for commit statuses
CMS_STATUS_PREFIX = "cms"


@dataclass
class CITestResult:
    """Result of CI test status check."""

    status: str  # "pending", "success", "error"
    is_optional: bool
    context: str  # Full status context
    description: str
    target_url: Optional[str] = None


def get_ci_test_statuses(context: PRContext) -> dict[str, list[CITestResult]]:
    """
    Get CI test statuses from GitHub commit statuses.

    Only processes statuses for the current PR (matching cms/<pr_id>/...).
    This is important because a commit can be part of multiple PRs.

    Looks for top-level statuses matching patterns:
    - cms/<pr_id>[/<flavor>]/<arch>/required
    - cms/<pr_id>[/<flavor>]/<arch>/optional

    The <flavor> component is optional and omitted when flavor is DEFAULT.

    Examples:
    - cms/10246/el8_amd64_gcc13/required (default flavor, omitted)
    - cms/10246/el8_amd64_gcc13/optional
    - cms/10246/ROOT638/el8_amd64_gcc13/required (with flavor)
    - cms/10246/ROOT638/el8_amd64_gcc13/optional

    And their sub-statuses for determining overall status:
    - cms/<pr_id>[/<flavor>]/<arch>/build
    - cms/<pr_id>[/<flavor>]/<arch>/relvals
    - etc.

    Returns:
        Dict mapping suffix ("required" or "optional") to list of CITestResult
    """
    if not context.pr or not context.last_commit:
        return {}

    # Get PR number for filtering statuses
    pr_id = context.issue.number if context.issue else None
    if not pr_id:
        return {}

    # Get commit statuses using cached method (returns dict of context -> status)
    status_map = context.get_commit_statuses()
    if not status_map:
        return {}

    # Filter statuses for this PR only
    # Status context format: cms/<pr_id>/...
    pr_prefix = f"{CMS_STATUS_PREFIX}/{pr_id}/"

    results: dict[str, list[CITestResult]] = {"required": [], "optional": []}

    # Find all top-level test statuses (cms/<pr_id>/<arch>/<test>/required or optional)
    for ctx, status in status_map.items():
        # Only process statuses for this PR
        if not ctx.startswith(pr_prefix):
            continue
        # Check if this is a top-level status (ends with /required or /optional)
        parts = ctx.rsplit("/", 1)
        if len(parts) != 2:
            continue

        base_context, suffix = parts
        if suffix not in ("required", "optional"):
            continue

        # This is a top-level test status
        # Determine overall status by checking sub-statuses
        overall_status = _compute_test_status(base_context, status_map)

        # Get target_url from the base context status (cms/<prid>[/<flavor>]/<arch>)
        # not from the /required or /optional status
        base_status = status_map.get(base_context)
        target_url = base_status.target_url if base_status else status.target_url

        result = CITestResult(
            status=overall_status,
            is_optional=(suffix == "optional"),
            context=ctx,
            description=status.description or "",
            target_url=target_url,
        )
        results[suffix].append(result)

    return results


def _compute_test_status(base_context: str, status_map: dict[str, Any]) -> str:
    """
    Compute the overall status for a test by checking its sub-statuses.

    Args:
        base_context: The base context, e.g.:
            - "cms/10246/el8_amd64_gcc13" (default flavor)
            - "cms/10246/ROOT638/el8_amd64_gcc13" (with flavor)
        status_map: Map of context -> status object

    Returns:
        "pending", "success", or "error"
    """
    # Find all sub-statuses for this base context
    sub_statuses = []
    prefix = f"{base_context}/"

    for ctx, status in status_map.items():
        if ctx.startswith(prefix) or ctx == base_context:
            sub_statuses.append((ctx, status))

    if not sub_statuses:
        # No sub-statuses, check the main status
        if base_context in status_map:
            main_status = status_map[base_context]
            return _github_state_to_status(main_status.state)
        return "pending"

    # Check all sub-statuses
    has_pending = False
    has_error = False

    for sub_ctx, status in sub_statuses:
        state = (
            status.state.lower() if hasattr(status.state, "lower") else str(status.state).lower()
        )
        if state == "pending":
            has_pending = True
        elif state in ("error", "failure"):
            # Errors of the optional ("/opt/") sub-tests don't fail the test (as in v1)
            if "/opt/" not in sub_ctx:
                has_error = True

    if has_pending:
        return "pending"
    if has_error:
        return "error"
    return "success"


def _github_state_to_status(state: str) -> str:
    """Convert GitHub status state to our status string."""
    state = state.lower() if hasattr(state, "lower") else str(state).lower()
    if state == "pending":
        return "pending"
    elif state in ("error", "failure"):
        return "error"
    elif state == "success":
        return "success"
    return "pending"


def check_ci_test_completion(context: PRContext) -> Optional[dict[str, str]]:
    """
    Check if CI tests have completed and return their results.

    Returns:
        Dict with keys "required" and/or "optional" mapping to "success" or "error",
        or None if tests are still pending or not found.
    """
    statuses = get_ci_test_statuses(context)

    required_results = statuses.get("required", [])
    optional_results = statuses.get("optional", [])

    if not required_results and not optional_results:
        return None

    lab_stats: dict[str, str] = {}

    # Check required tests
    if required_results:
        all_success = True
        any_error = False
        any_pending = False

        for result in required_results:
            if result.status == "pending":
                any_pending = True
            elif result.status == "error":
                any_error = True
                all_success = False
            elif result.status != "success":
                all_success = False

        if not any_pending:
            lab_stats["required"] = "success" if all_success and not any_error else "error"

    # Check optional tests
    if optional_results:
        all_success = True
        any_pending = False

        for result in optional_results:
            if result.status == "pending":
                any_pending = True
            elif result.status != "success":
                all_success = False

        if not any_pending:
            # Optional tests don't cause error state, just track success
            lab_stats["optional"] = "success" if all_success else "error"

    return lab_stats if lab_stats else None


def fetch_pr_result(url):  # pragma: no cover
    """
    Fetch PR test result from Jenkins artifacts URL.

    Args:
        url: URL to fetch results from

    Returns:
        Tuple of (error_code, output_string)
        error_code is 0 on success, non-zero on failure
    """
    e, o = getstatusoutput(f"curl -k -s -L --max-time 60 {url}")
    return e, o


def process_ci_test_results(context: PRContext) -> None:
    """
    Process CI test results and post completion comments.

    Checks if tests have completed, fetches results from Jenkins,
    and posts +1/-1 comments based on test outcomes.

    Only posts results if:
    1. The individual test status is NOT pending (that test has completed)
    2. Status description is NOT "Finished" (hasn't been processed yet)

    After posting, updates the status description to "Finished" to prevent
    duplicate posting on subsequent runs.
    """
    if not context.is_pr or not context.pr:
        return

    # Tests failed to start (unknown release etc.) - nothing to report.
    # NOTE: do not gate on the "tests" approval state here: it is PENDING for
    # optional-only runs with failures, but those results still must be reported.
    # Individual pending results are skipped in the loop below.
    if has_unknown_release_error(context):
        return

    statuses = get_ci_test_statuses(context)
    if not statuses:
        return

    # Get current commit SHA for unique message key
    head_sha = context.pr.head.sha[:8] if context.pr else "unknown"

    # Process both required and optional results
    for suffix in ["required", "optional"]:
        results = statuses.get(suffix, [])
        if not results:
            continue

        for result in results:
            if not result.target_url or result.status == "pending":
                continue

            # Check if already processed (description starts with "Finished")
            if result.description and result.description.startswith("Finished"):
                continue

            # Transform URL to get pr-result endpoint
            pr_result_url = (
                result.target_url.replace(
                    "/SDT/jenkins-artifacts/",
                    "/SDT/cgi-bin/get_pr_results/jenkins-artifacts/",
                )
                + "/pr-result"
            )

            error_code, output = fetch_pr_result(pr_result_url)

            if error_code != 0:
                logger.error(f"Failed to fetch PR results: code {error_code}")
                logger.error(output)
                raise RuntimeError("System-error: unable to get PR result")

            if output:
                # Post result as comment
                res = "+1" if result.status == "success" else "-1"
                comment_body = f"{res}\n\n{output}"

                # Use status context + hash of target URL as message key
                # The target URL is unique per test run (Jenkins build URL), so this allows
                # posting new results when tests are re-triggered.
                # The "Finished" description check above prevents duplicate posting within
                # the same test run.
                url_hash = deterministic_hash(result.target_url) if result.target_url else head_sha
                message_key = f"ci_result_{result.context}_{url_hash}"
                post_bot_comment(context, comment_body, message_key)

                # Update status description to "Finished" to prevent duplicate posting
                _mark_status_as_finished(context, result.context, result.status, result.target_url)
            else:
                logger.error("Server returned empty PR result")
                sys.exit(1)


def _mark_status_as_finished(
    context: PRContext, status_context: str, state: str, target_url: Optional[str]
) -> None:
    """
    Update a commit status description to "Finished" to mark it as processed.

    Args:
        context: PR context
        status_context: The status context (e.g., "cms/10246/el8_amd64_gcc12/required")
        state: The status state ("success", "error", etc.)
        target_url: The target URL for the status
    """
    try:
        head_sha = context.pr.head.sha

        # Map our state back to GitHub state
        github_state = state
        if state == "error":
            github_state = "failure"

        # Queue status update (will be set at end of processing)
        context.queue_status_update(
            state=github_state,
            description="Finished",
            context_name=status_context,
            target_url=target_url or "",
            sha=head_sha,
        )

        logger.info(f"Queued status {status_context} update to 'Finished'")
    except Exception as e:
        logger.warning(f"Failed to queue status {status_context} to 'Finished': {e}")


def generate_status_message(context: PRContext) -> str:
    """Generate a status message for the PR or Issue."""
    lines = []
    entity_type = "PR" if context.is_pr else "Issue"
    pr_state = None

    if context.is_pr:
        pr_state = determine_pr_state(context)
        lines.append(f"**{entity_type} Status: {pr_state.value}**\n")
    else:
        lines.append(f"**{entity_type} Status**\n")

    # Category status (for PRs)
    if context.is_pr:
        category_states = compute_category_approval_states(context)
        signing_checks = context.get_signing_checks_for_pr()
        pre_checks = signing_checks.pre_checks
        extra_checks = signing_checks.extra_checks

        if category_states:
            lines.append("**Categories:**")
            for cat_name, state in sorted(category_states.items()):
                # Determine category type
                if cat_name in pre_checks:
                    type_str = "🔧"  # Pre-check (required for tests)
                elif cat_name in extra_checks:
                    type_str = "🔒"  # Extra check (required for merge)
                else:
                    type_str = "📌"  # Regular category
                state_emoji = {
                    "approved": "✅",
                    "rejected": "❌",
                    "pending": "⏳",
                    "started": "🔄",
                }[state.value]
                lines.append(f"- {type_str} {cat_name}: {state_emoji} {state.value}")

        # Holds
        if context.holds:
            lines.append("\n**Active Holds:**")
            for hold in context.holds:
                lines.append(f"- {hold.category} by @{hold.user}")

        # Merge status
        lines.append("")
        if pr_state == PRState.MERGED:
            lines.append("✅ **PR has been merged**")
        elif can_merge(context):
            lines.append("✅ **Ready to merge**")
        else:
            reasons = []

            # Check draft status first
            if context.is_draft:
                reasons.append("PR is in draft state")

            if pr_state == PRState.SIGNATURES_PENDING:
                # Categories that don't block fully-signed
                skip_cats = {"code-checks", "tests", "orp"}
                pending_cats = [
                    cat
                    for cat, state in category_states.items()
                    if state != ApprovalState.APPROVED and cat.lower() not in skip_cats
                ]
                if pending_cats:
                    reasons.append(f"Pending signatures: {', '.join(pending_cats)}")
            if context.holds:
                reasons.append("Has active holds")

            # Check ORP
            if "orp" in [c.lower() for c in extra_checks]:
                orp_state = category_states.get("orp", ApprovalState.PENDING)
                if orp_state != ApprovalState.APPROVED:
                    reasons.append("ORP approval required")

            # Check tests
            if "tests" in [c.lower() for c in extra_checks]:
                tests_state = category_states.get("tests", ApprovalState.PENDING)
                if tests_state != ApprovalState.APPROVED:
                    reasons.append("Tests not passed")

            if reasons:
                lines.append("❌ **Not ready to merge:**")
                for reason in reasons:
                    lines.append(f"  - {reason}")
            else:
                # No specific reasons found but can_merge is False
                # This shouldn't happen, but handle gracefully
                lines.append("⏳ **Merge status pending**")

    # Labels section (for both PRs and Issues)
    all_labels = set(context.pending_labels)

    if all_labels:
        lines.append("\n**Labels:**")
        for label in sorted(all_labels):
            lines.append(f"- {label}")

    return "\n".join(lines)


def labels_enabled(context: PRContext) -> bool:
    """Whether label updates are enabled (repo_config.ADD_LABELS, default True; as in v1)."""
    return bool(getattr(context.repo_config, "ADD_LABELS", True))


def is_future_commit(context: PRContext) -> bool:
    """True if the head commit is dated in the future (v1: 'future-commit' label)."""
    if not context.last_commit:
        return False
    try:
        commit_date = context.last_commit.commit.committer.date
        return ensure_tz_aware(commit_date) > datetime.now(tz=timezone.utc)
    except (AttributeError, TypeError):
        # No committer date available (or not a datetime)
        return False


def has_compilation_warnings(context: PRContext) -> bool:
    """
    Whether the latest test result for the current commit reported compilation warnings.

    Same rule as v1: look at the bot's result comments (first line `+1`, `-1` or
    `I had the issue...`) posted after the last commit; results for another sha are
    ignored (`Tested at: <sha>` line, `UNKNOWN` accepted); the last result wins and
    sets the label only for `+1` with a `Compilation Warnings: Yes` line.
    """
    if not context.pr:
        return False
    head_sha = context.pr.head.sha
    commit_ts = get_latest_commit_timestamp(context)

    results = []
    for comment in context.comments.values():
        if not context.cmsbuild_user or comment.user.login != context.cmsbuild_user:
            continue
        ts = get_comment_timestamp(comment)
        if commit_ts and ts < commit_ts:
            continue
        results.append((ts, comment))

    warnings = False
    for _ts, comment in sorted(results, key=lambda r: r[0]):
        lines = [ln.strip() for ln in (comment.body or "").splitlines() if ln.strip()]
        if not lines or not re.fullmatch(r"[-+]1|I had the issue.*", lines[0]):
            continue
        tested_at = next(
            (ln.replace("Tested at:", "").strip() for ln in lines if ln.startswith("Tested at:")),
            "",
        )
        if (
            tested_at
            and tested_at != head_sha
            and tested_at != "UNKNOWN"
            and "I had the issue " not in lines[0]
        ):
            continue
        warnings = lines[0] == "+1" and any("Compilation Warnings: Yes" in ln for ln in lines)
    return warnings


def needs_external(context: PRContext) -> bool:
    """
    Whether the PR must be tested together with other PRs ("requires-external" label).

    Same rule as v1: true if extra PRs are requested - either by the last
    build/test command (`... with <prs>`) or by `test parameters: PULL_REQUESTS` -
    unless the last command was a `build` (a build never needs the other PRs).
    """
    if context.last_build_test_is_build:
        return False
    return bool(context.last_build_test_prs or context.test_params.get("PULL_REQUESTS"))


def update_pr_status(context: PRContext) -> tuple[set[str], set[str]]:
    """
    Update PR/Issue labels and status based on current state.

    Returns:
        Tuple of (old_labels, new_labels) for tracking state transitions
    """
    # Get current labels (old labels)
    old_labels = {label.name for label in context.issue.get_labels()}

    # Labels are recomputed from scratch on every run: new_labels is built only
    # from what the bot derives from the current state (files, signatures,
    # comments/commands). Any label the bot does not produce - including labels
    # added manually or by other tools - is removed.
    new_labels: set[str] = set()

    # Category state labels (<cat>-pending, <cat>-approved, <cat>-rejected, <cat>-started)
    # Both PRs and Issues (Issues: assigned categories only).
    state_suffixes = {
        ApprovalState.PENDING: "-pending",
        ApprovalState.APPROVED: "-approved",
        ApprovalState.REJECTED: "-rejected",
        ApprovalState.STARTED: "-started",
    }
    for cat, state in compute_category_approval_states(context).items():
        new_labels.add(f"{cat}{state_suffixes[state]}")

    if not context.is_pr and not context.signing_categories:
        # Issue with no category assigned yet (via `assign`): waiting for assignment,
        # and neither pending-signatures nor fully-signed (v1 behaviour)
        new_labels.add("pending-assignment")
    else:
        # Overall state labels
        # - "pending-signatures" = any category is pending or rejected (not fully signed)
        # - "fully-signed" / "fully-signed-draft" = all categories approved
        # Note: there is no "merged" label (v1 behaviour): a merged PR keeps its
        # signature-based label.
        # Note: "tests-pending" and "signatures-pending" are NOT used as overall labels
        # because they conflict with category labels. Use "pending-signatures" instead.
        if determine_signature_state(context) == PRState.FULLY_SIGNED:
            new_labels.add("fully-signed-draft" if context.is_draft else "fully-signed")
        else:
            new_labels.add("pending-signatures")

    if context.is_pr:
        # Auto-labels based on file patterns
        new_labels |= get_labels_for_pr(context)

        if needs_external(context):
            new_labels.add("requires-external")

        if has_compilation_warnings(context):
            new_labels.add("compilation-warnings")

    # Hold label is derived from active holds
    if context.holds:
        new_labels.add("hold")

    # Labels produced by commands (type, urgent, backport, allow-<user>, ...) and
    # file-based non-blocking labels. Comments are re-processed on every run, so
    # this set is complete.
    new_labels |= context.pending_labels

    # Labels explicitly removed via 'type -label'
    new_labels -= context.pending_labels_to_remove

    labels_to_add = new_labels - old_labels
    labels_to_remove = old_labels - new_labels

    if not labels_enabled(context):
        # repo_config.ADD_LABELS is false: compute labels (state transitions, messages)
        # but never write them (v1 behaviour)
        logger.info(
            f"Labels disabled by repo config, not updating: "
            f"add {sorted(labels_to_add)}, remove {sorted(labels_to_remove)}"
        )
        return old_labels, new_labels

    # Log label changes
    if labels_to_add:
        logger.info(f"Adding labels: {sorted(labels_to_add)}")
        if hasattr(context.issue, "_recorder"):
            # Mock class that supports batch addition of labels
            context.issue.add_to_labels(*sorted(labels_to_add))

    if labels_to_remove:
        logger.info(f"Removing labels: {sorted(labels_to_remove)}")
        if hasattr(context.issue, "_recorder"):
            # Mock class that supports batch removal of labels
            context.issue.remove_from_labels(*sorted(labels_to_remove))

    # Apply label changes (guarded by dry_run)
    # Batch removals into a single call
    if (
        (labels_to_remove or labels_to_add)
        and not context.dry_run
        and not hasattr(context.issue, "_recorder")
    ):
        context.issue.set_labels(*new_labels)

    return old_labels, new_labels


def get_fully_signed_message(context: PRContext) -> str:
    """
    Generate the fully signed message for a PR.

    Returns the message to post when a PR becomes fully signed.
    """
    pr = context.pr
    branch = pr.base.ref if pr else "unknown"

    # Determine test status message
    requires_test = ""
    lab_stats = check_ci_test_completion(context)

    if lab_stats:
        required_status = lab_stats.get("required")
        if required_status == "success":
            requires_test = " (tests are also fine)"
        elif required_status == "error":
            if context.ignore_tests_rejected:
                requires_test = " (test failures were overridden)"
            else:
                requires_test = " (but tests are reportedly failing)"
    else:
        # Tests not completed yet
        requires_test = " after it passes the integration tests"

    # Check if this is a production branch that requires devel release validation
    dev_release_relval = ""
    if branch in RELEASE_BRANCH_PRODUCTION:
        dev_release_relval = f" and once validation in the development release cycle {CMSSW_DEVEL_BRANCH} is complete"

    # Determine auto-merge message
    auto_merge_msg = "This pull request will be automatically merged."
    managers = get_release_managers(branch)
    managers_str = (
        ", ".join(format_mention(context, m) for m in managers)
        if managers
        else "@cms-sw/release-managers"
    )

    if context.holds:
        # PR is on hold
        blockers = ", ".join(format_mention(context, h.user) for h in context.holds)
        auto_merge_msg = (
            f"This PR is put on hold by {blockers}. They have to unhold to remove the hold state "
            f"or {managers_str} will have to merge it by hand."
        )
    elif has_new_package(context):
        # PR introduces new package
        auto_merge_msg = (
            f"This pull request requires a new package and will not be merged. {managers_str}"
        )
    elif needs_orp_review(context):
        # PR needs ORP review
        auto_merge_msg = (
            f"This pull request will now be reviewed by the release team before it's merged. "
            f"{managers_str} (and backports should be raised in the release meeting by the corresponding L2)"
        )

    # Build the message
    message = (
        f"This pull request is fully signed and it will be integrated in one of the next "
        f"{branch} IBs{requires_test}{dev_release_relval}. {auto_merge_msg}"
    )

    # Add notice about linked PRs if any
    linked_prs = get_linked_prs(context)
    if linked_prs:
        linked_prs_str = ", ".join(linked_prs)
        message += (
            f"\n\n**Notice** This PR was tested with additional Pull Request(s), "
            f"please also merge them if necessary: {linked_prs_str}"
        )

    return message


def has_new_package(context: PRContext) -> bool:
    """Check if PR introduces a new package."""
    # Check if any file is in a package that doesn't exist yet
    if not context.pr:
        return False

    for fv_key in context.cache.current_file_versions:
        if fv_key in context.cache.file_versions:
            fv = context.cache.file_versions[fv_key]
            # Check if this is a new file in a new package
            if fv.filename and "/" in fv.filename:
                pkg = file_to_package(context.repo_config, fv.filename)
                if pkg and pkg not in context.packages:
                    # This could indicate a new package
                    # More sophisticated check would look at actual package existence
                    pass

    # For now, check pending labels for new-package indication
    return "new-package" in context.pending_labels


def needs_orp_review(context: PRContext) -> bool:
    """Check if PR needs ORP (Operations Review Panel) review before merge."""
    # Check if ORP is in EXTRA_CHECKS
    signing_checks = context.get_signing_checks_for_pr()
    extra_checks = signing_checks.extra_checks

    if "orp" not in [c.lower() for c in extra_checks]:
        return False

    # Check if ORP has approved
    category_states = compute_category_approval_states(context)
    orp_state = category_states.get("orp", ApprovalState.PENDING)

    return orp_state != ApprovalState.APPROVED


def get_linked_prs(context: PRContext) -> list[str]:
    """Get list of linked PRs that were tested together with this PR."""
    linked = []

    # Check test parameters for 'with' PRs
    if context.test_params:
        with_prs = context.test_params.get("PULL_REQUESTS", "")
        if with_prs:
            for pr_ref in with_prs.split(","):
                pr_ref = pr_ref.strip()
                if pr_ref and pr_ref != str(context.issue.number):
                    linked.append(pr_ref)

    return linked


def post_fully_signed_messages(
    context: PRContext, old_labels: set[str], new_labels: set[str]
) -> None:
    """
    Post fully signed messages if PR/Issue transitions to fully signed state.

    Args:
        context: PR processing context
        old_labels: Labels before processing
        new_labels: Labels after processing
    """
    if context.is_pr:
        # Check for PR becoming fully signed
        if "fully-signed" in new_labels and "fully-signed" not in old_labels:
            message = get_fully_signed_message(context)
            post_bot_comment(context, message, "fully_signed")

        # Check for draft PR becoming fully signed
        if "fully-signed-draft" in new_labels and "fully-signed-draft" not in old_labels:
            user = context.pr.user.login if context.pr else "author"
            message = (
                f"{format_mention(context, user)} if this PR is ready to be reviewed by the "
                f'release team, please remove the "Draft" status.'
            )
            post_bot_comment(context, message, "fully_signed_draft")
    else:
        # Issue becoming fully signed
        if "fully-signed" in new_labels and "fully-signed" not in old_labels:
            post_bot_comment(
                context,
                "This issue is fully signed and ready to be closed.",
                "issue_fully_signed",
            )


# =============================================================================
# PROPERTIES FILE CREATION
# =============================================================================


def create_property_file(filename: str, parameters: dict[str, Any], dry_run: bool) -> None:
    """
    Create a properties file with the given parameters.

    Args:
        filename: Output filename
        parameters: Dict of key=value pairs to write
        dry_run: If True, don't actually create the file
    """
    if dry_run:
        logger.info(f"[DRY RUN] Would create properties file: {filename}")
        logger.debug(f"Properties: {parameters}")
        return

    logger.info(f"Creating properties file: {filename}")
    with open(filename, "w") as f:
        f.writelines(f"{key}={value}\n" for key, value in parameters.items())


def create_test_properties_file(
    context: PRContext,
    parameters: dict[str, str],
    abort: bool = False,
    req_type: str = "tests",
) -> None:
    """
    Create a properties file to trigger tests.

    Args:
        context: PR processing context
        parameters: Test parameters
        abort: If True, create abort trigger
        req_type: Request type (tests, code-checks, etc.)
    """
    if abort:
        req_type = "abort"

    repository = f"{context.repo_org}/{context.repo_name}"

    # Determine if this should be a user-tests type
    if req_type == "tests":
        if context.repo_org not in EXTERNAL_REPOS:
            req_type = "user-tests"
        else:
            try:
                if not getattr(context.repo_config, "CMS_STANDARD_TESTS", True):
                    req_type = "user-tests"
            except AttributeError:
                # repo_config may not have this attribute
                pass

    # Build filename
    repo_slug = repository.replace("/", "-")
    pr_number = context.issue.number
    filename = f"trigger-{req_type}-{repo_slug}-{pr_number}.properties"

    # Add Jenkins slave label if configured
    try:
        slave_label = getattr(context.repo_config, "JENKINS_SLAVE_LABEL", None)
        if slave_label:
            parameters["RUN_LABEL"] = slave_label
    except AttributeError:
        # repo_config may not have this attribute
        pass

    create_property_file(filename, parameters, context.dry_run)


def build_test_parameters(context: PRContext, test_request: "TestRequest") -> dict[str, str]:
    """
    Build parameters dict for a test request.

    Combines test_request values with context.test_params.

    Args:
        context: PR processing context
        test_request: The test request to build parameters for

    Returns:
        Dict of test parameters
    """
    params: dict[str, str] = {}

    # Start with test_params from 'test parameters:' command
    params.update(context.test_params)

    # Add PR reference
    pr_ref = f"{context.repo_org}/{context.repo_name}#{context.issue.number}"
    prs = [pr_ref]
    if test_request.prs:
        prs.extend(test_request.prs)
    params["PULL_REQUESTS"] = " ".join(prs)

    # Context prefix - includes PR ID for status context filtering
    pr_id = context.issue.number
    params["CONTEXT_PREFIX"] = f"cms/{pr_id}"

    # Workflows
    if test_request.workflows:
        params["MATRIX_EXTRAS"] = test_request.workflows

    # Release/architecture
    if test_request.queue:
        if "/" in test_request.queue:
            release, arch = test_request.queue.split("/", 1)
            params["RELEASE_FORMAT"] = release
            params["ARCHITECTURE_FILTER"] = arch
        elif re.fullmatch(ARCH_PATTERN, test_request.queue):
            params["ARCHITECTURE_FILTER"] = test_request.queue
        else:
            params["RELEASE_FORMAT"] = test_request.queue

    # Build options
    if test_request.build_full:
        params["BUILD_FULL_CMSSW"] = "true"

    if test_request.extra_packages:
        params["EXTRA_CMSSW_PACKAGES"] = test_request.extra_packages

    # Build-only flag (build command vs test command)
    if test_request.verb == "build":
        params["BUILD_ONLY"] = "true"
        params["CONTEXT_PREFIX"] = f"cms/{pr_id}/build"

    return params


def create_code_checks_properties(
    context: PRContext,
    tool_conf: Optional[str] = None,
    apply_patch: bool = False,
) -> None:
    """
    Create properties file for code-checks trigger.

    Args:
        context: PR processing context
        tool_conf: Optional tool configuration path
        apply_patch: Whether to apply the patch after checks
    """
    pr_id = context.issue.number
    params = {
        "PULL_REQUEST": str(pr_id),
        "CONTEXT_PREFIX": f"cms/{pr_id}",
    }

    if tool_conf:
        params["CMSSW_TOOL_CONF"] = tool_conf

    params["APPLY_PATCH"] = str(apply_patch).lower()

    create_test_properties_file(context, params, req_type="code-checks")


def trigger_pending_pre_checks(context: PRContext) -> None:
    """
    Automatically trigger pre-checks (like code-checks) if not yet triggered.

    Checks both the commit status AND pending_status_updates for each pre-check
    category. If no status exists and no status has been queued in this run
    (i.e., the check hasn't been triggered yet), creates the properties file
    and queues a pending status update.

    For code-checks, uses settings from the last code-checks command if available
    (tool_conf, apply_patch), otherwise uses defaults.

    Args:
        context: PR processing context
    """
    if not context.pr or not context.is_pr:
        return

    signing_checks = context.get_signing_checks_for_pr()
    if not signing_checks.pre_checks:
        return

    pr_id = context.issue.number
    head_sha = context.pr.head.sha
    cms_status_prefix = f"cms/{pr_id}"

    # Get current commit statuses (frozen from start of processing)
    # statuses = context.get_commit_statuses()

    for pre_check in signing_checks.pre_checks:
        status_context = f"{cms_status_prefix}/{pre_check}"

        # Skip if status already exists in frozen cache (check was triggered before this run)
        if context.get_commit_status(status_context):
            logger.debug(f"Pre-check {pre_check} already has status, skipping auto-trigger")
            continue

        # Skip if status was queued in this run (e.g., from +code-checks comment)
        if status_context in context.pending_status_updates:
            logger.debug(f"Pre-check {pre_check} status queued in this run, skipping auto-trigger")
            continue

        logger.info(f"Auto-triggering pre-check: {pre_check}")

        # Create properties file for the pre-check
        params = {
            "PULL_REQUEST": str(pr_id),
            "CONTEXT_PREFIX": cms_status_prefix,
        }

        if pre_check == "code-checks":
            # Use settings from last code-checks command if available
            if context.code_checks_tool_conf:
                params["CMSSW_TOOL_CONF"] = context.code_checks_tool_conf
            params["APPLY_PATCH"] = str(context.code_checks_apply_patch).lower()

        create_test_properties_file(context, params, req_type=pre_check)

        # Queue pending status (will be set at end of processing)
        context.queue_status_update(
            state="pending",
            description=f"{pre_check} requested",
            context_name=status_context,
            target_url="",
            sha=head_sha,
        )


def create_abort_properties(context: PRContext) -> None:
    """
    Create properties file to abort running tests.

    Args:
        context: PR processing context
    """
    params = {
        "PULL_REQUEST": str(context.issue.number),
    }
    create_test_properties_file(context, params, abort=True)


def create_cms_bot_test_properties(pr, dry_run: bool = False) -> None:
    """
    Create properties file for cms-bot self-test.

    Called when a PR is made to cms-sw/cms-bot by core/externals L2.

    Args:
        pr: The pull request object
        dry_run: If True, don't actually create the file
    """
    params = {
        "CMS_BOT_TEST_BRANCH": pr.head.ref,
        "FORCE_PULL_REQUEST": str(pr.number),
        "CMS_BOT_TEST_PRS": f"cms-sw/cms-bot#{pr.number}",
    }

    if dry_run:
        logger.info(f"[DRY RUN] Would create cms-bot.properties for PR #{pr.number}")
        logger.debug(f"Properties: {params}")
        return

    with open("cms-bot.properties", "w") as f:
        f.writelines(f"{key}={value}\n" for key, value in params.items())

    logger.info(f"Created cms-bot.properties for PR #{pr.number}")


def recreate_cms_bot_test_properties(bot_version: int = 1, dry_run: bool = False) -> None:
    """
    Create properties file to re-run cms-bot job with correct bot version

    Args:
        bot_version: Version number
        dry_run: If True, don't actually create the file
    """

    params = {"CMS_BOT_VERSION": bot_version}

    if dry_run:
        logger.info(
            f"[DRY RUN] Would create cms-bot.properties to switch to cms-bot v{bot_version}"
        )
        return

    with open("cms-bot.properties", "w") as f:
        f.writelines(f"{key}={value}\n" for key, value in params.items())

    logger.info(f"Created cms-bot.properties to switch to cms-bot v{params['CMS_BOT_VERSION']}")


def create_new_data_repo_properties(issue_number: int, dry_run: bool) -> None:
    """
    Create properties file for new data repo issue.

    Args:
        issue_number: The issue number
        dry_run: If True, don't actually create the file
    """
    filename = f"query-new-data-repo-issues-{issue_number}.properties"
    params = {"ISSUE_NUMBER": str(issue_number)}
    create_property_file(filename, params, dry_run)


def check_file_count(context: PRContext) -> Optional[dict[str, Any]]:
    """
    Check if PR has too many files.

    This function:
    1. Scans comments to detect if bot has already warned
    2. Checks if +file-count override was given
    3. Posts warnings if needed
    4. Returns early result dict if PR should be blocked

    Note: dry-run behavior is already enforced downstream via context.dry_run
    when comments/statuses are actually flushed, so it isn't needed here.

    Args:
        context: PR processing context

    Returns:
        Dict with block result if PR should be blocked, None otherwise
    """
    if not context.pr:
        return None

    file_count = context.pr.changed_files

    # Check if bot has already posted warnings (using markers)
    if has_bot_comment(context, "too_many_files_warn") or has_bot_comment(
        context, "too_many_files_fail"
    ):
        context.warned_too_many_files = True

    # Format trackers for mention
    trackers_mention = ", ".join(format_mention(context, t) for t in sorted(CMSSW_ISSUES_TRACKERS))

    # Check file count (CMSSW repo only)
    if context.cmssw_repo and file_count >= TOO_MANY_FILES_WARN_THRESHOLD:
        if file_count >= TOO_MANY_FILES_FAIL_THRESHOLD:
            # Hard block - no override possible
            if not context.warned_too_many_files:
                msg = (
                    f"This PR touches too many files ({file_count} >= "
                    f"{TOO_MANY_FILES_FAIL_THRESHOLD}) and will not be processed.\n"
                    "Please ensure you have selected the correct target branch and "
                    "consider splitting this PR into several.\n"
                    "The processing of this PR will resume once the number of "
                    "changed files drops below the limit."
                )
                post_bot_comment(context, msg, "too_many_files_fail")
                logger.warning(f"PR blocked: too many files ({file_count})")

            # Always block at FAIL threshold - cannot be overridden
            flush_pending_comments(context)  # Flush before early return
            flush_pending_statuses(context)
            return {
                "pr_number": context.issue.number,
                "is_pr": True,
                "blocked": True,
                "reason": f"Too many files ({file_count})",
                "pr_state": None,
                "categories": {},
                "holds": [],
                "labels": [],
                "messages": [],
                "tests_triggered": [],
            }
        else:
            # Warning level - can be overridden
            if not context.warned_too_many_files and not context.ignore_file_count:
                msg = (
                    f"This PR touches many files ({file_count} >= "
                    f"{TOO_MANY_FILES_WARN_THRESHOLD}) and will not be processed. "
                    "Please ensure you have selected the correct target branch and "
                    "consider splitting this PR into several.\n"
                    f"{trackers_mention}, to re-enable processing of this PR, "
                    "you can write `+file-count` in a comment. Thanks."
                )
                post_bot_comment(context, msg, "too_many_files_warn")
                logger.warning(f"PR warned: many files ({file_count})")

            # Block if not overridden
            if not context.ignore_file_count:
                flush_pending_comments(context)  # Flush before early return
                flush_pending_statuses(context)
                return {
                    "pr_number": context.issue.number,
                    "is_pr": True,
                    "blocked": True,
                    "reason": f"Too many files ({file_count})",
                    "pr_state": None,
                    "categories": {},
                    "holds": [],
                    "labels": [],
                    "messages": [],
                    "tests_triggered": [],
                }

    return None


def post_welcome_message(context: PRContext) -> None:
    """
    Post welcome message for new PRs/Issues.

    For draft PRs, the welcome message is delayed until the PR exits draft state.

    For CMSSW repo PRs, includes:
    - Package list with categories
    - New package warning if applicable
    - Patch branch warning if applicable
    - Release managers notification

    Args:
        context: PR processing context
    """
    # Skip welcome message for draft PRs - will post when it exits draft
    if context.is_draft:
        logger.debug("Skipping welcome message for draft PR")
        return

    # Check if welcome message was already posted (using marker)
    if has_bot_comment(context, "welcome"):
        context.welcome_message_posted = True
        return

    # Get message prefix based on entity type
    msg_prefix = NEW_PR_PREFIX if context.is_pr else NEW_ISSUE_PREFIX

    # Get author
    author = context.issue.user.login if context.issue else "unknown"
    timestamp = datetime.now(tz=timezone.utc)

    # Build L2 mention list
    # For PRs: mention L2s of affected categories
    # For Issues: mention CMSSW_ISSUES_TRACKERS
    gh_user_char = "@" if not context.notify_without_at else ""
    if context.is_pr:
        all_l2s = set()
        for cat in context.signing_categories:
            cat_l2s = get_category_l2s(cat, timestamp)
            all_l2s.update(cat_l2s)
        l2_mentions = ", ".join(format_mention(context, l2) for l2 in sorted(all_l2s))
    else:
        l2_mentions = ", ".join(gh_user_char + name for name in sorted(CMSSW_ISSUES_TRACKERS))

    # Build watchers message
    watchers_msg = ""
    if context.watchers:
        watcher_mentions = ", ".join(format_mention(context, w) for w in sorted(context.watchers))
        watchers_msg = f"{watcher_mentions} this is something you requested to watch as well.\n"

    # Build backport message (uses BACKPORT_STR from cms_static)
    backport_msg = ""
    if context.backport_of:
        backport_msg = f"{BACKPORT_STR}{context.backport_of}\n"

    # CMSSW repo has more detailed welcome message for PRs
    if context.cmssw_repo and context.is_pr and context.pr:
        msg = _build_cmssw_welcome_message(
            context, author, l2_mentions, watchers_msg, backport_msg
        )
    else:
        # Simple message for non-CMSSW repos or issues
        # PRs link to the PR commands page, issues to the issue commands page (as in v1)
        commands_url = (
            "https://cms-sw.github.io/cms-bot-cmssw-cmds.html"
            if context.is_pr
            else "https://cms-sw.github.io/cms-bot-cmssw-issues.html"
        )
        # Release managers are notified for PRs of any repository (v1 behaviour)
        release_managers_msg = (
            _build_release_managers_message(context) if context.is_pr and context.pr else ""
        )
        if context.is_pr:
            # v1: "... for branch <base>." / "review it and eventually sign?"
            branch = context.pr.base.ref
            intro = f"{msg_prefix} {format_mention(context, author)} for branch {branch}.\n\n"
            ask = "sign"
        else:
            intro = f"{msg_prefix} {format_mention(context, author)}.\n\n"
            ask = "sign/assign"
        msg = (
            f"{intro}"
            f"{l2_mentions} can you please review it and eventually {ask}? Thanks.\n"
            f"{watchers_msg}"
            f"{release_managers_msg}"
            f"{backport_msg}"
            f'cms-bot commands are listed <a href="{commands_url}">here</a>\n'
        )

    post_bot_comment(context, msg, "welcome")
    context.welcome_message_posted = True


def _build_release_managers_message(context: PRContext) -> str:
    """
    "<managers> you are the release manager for this." line of the new-PR message.

    Used for all repositories (as in v1), not only for CMSSW. For CMSDIST the managers of
    the base release queue are included as well. Empty if there are no managers.
    """
    branch = context.pr.base.ref
    extra_rm = get_release_managers(branch)

    # For CMSDIST, also get managers for the base branch
    if context.cmsdist_repo:
        parts = branch.split("/")
        if len(parts) >= 2:
            br = "_".join(parts[-1].split("_")[:3]) + "_X"
            if br:
                extra_rm = extra_rm + get_release_managers(br)

    release_managers = list(set(extra_rm + list(CMSSW_ORP)))
    if not release_managers:
        return ""
    rm_mentions = ", ".join(format_mention(context, rm) for rm in sorted(release_managers))
    return f"{rm_mentions} you are the release manager for this.\n"


def _build_cmssw_welcome_message(
    context: PRContext,
    author: str,
    l2_mentions: str,
    watchers_msg: str,
    backport_msg: str,
) -> str:
    """
    Build the detailed welcome message for CMSSW repo PRs.

    Includes package list, new package warnings, patch branch warnings,
    and release manager notifications.

    Note: detect_new_packages() should be called before this to populate
    context.signing_categories with 'new-package' if needed.
    """
    pr = context.pr
    branch = pr.base.ref

    # Build package list with categories
    pkg_lines = []
    for pkg in sorted(context.packages):
        pkg_cats = get_package_categories(pkg)
        if pkg_cats:
            pkg_lines.append(f"- {pkg} (**{', '.join(sorted(pkg_cats))}**)")
        else:
            pkg_lines.append(f"- {pkg} (**new**)")

    packages_str = "\n".join(pkg_lines) if pkg_lines else "- (none)"

    # Build new package message
    # Note: new-package signing category was already added by detect_new_packages()
    new_package_msg = ""
    if "new-package" in context.signing_categories:
        # Get the list of new packages for the message
        all_known_packages: set[str] = set()
        for category_packages in get_cmssw_categories().values():
            all_known_packages.update(category_packages)

        new_packages = [
            pkg
            for pkg in context.packages
            if not get_package_categories(pkg) and pkg not in all_known_packages
        ]

        if new_packages:
            new_package_msg = (
                "\nThe following packages do not have a category, yet:\n\n"
                + "\n".join(sorted(new_packages))
                + "\n"
                + "Please create a PR for https://github.com/cms-sw/cms-bot/blob/master/categories_map.py "
                "to assign category\n"
            )

    # Build patch branch warning
    patch_warning = ""
    if "patchX" in branch:
        base_release = branch.replace("_patchX", "")
        base_branch = re.sub(r"[0-9]+$", "X", base_release)
        patch_warning = (
            f"Note that this branch is designed for requested bug fixes "
            f"specific to the {base_release} release.\n"
            f"If you wish to make a pull request for the {base_branch} "
            f"release cycle, please use the {base_branch} branch instead\n"
        )

    release_managers_msg = _build_release_managers_message(context)

    # Build the full message
    commands_url = "https://cms-sw.github.io/cms-bot-cmssw-cmds.html"
    msg = (
        f"{NEW_PR_PREFIX} {format_mention(context, author)} for {branch}.\n\n"
        f"It involves the following packages:\n\n"
        f"{packages_str}\n\n"
        f"{new_package_msg}"
        f"{l2_mentions} can you please review it and eventually sign? Thanks.\n"
        f"{watchers_msg}"
        f"{release_managers_msg}"
        f"{patch_warning}"
        f"{backport_msg}"
        f'cms-bot commands are listed <a href="{commands_url}">here</a>\n'
    )

    return msg


def post_pr_updated_message(context: PRContext, new_commit_sha: str) -> None:
    """
    Post message when PR is updated with a new commit.

    Args:
        context: PR processing context
        new_commit_sha: SHA of the new commit
    """
    if not context.is_pr or not context.pr:
        return

    pr_number = context.issue.number

    # For draft PRs, just notify without resign request
    if context.is_draft:
        msg = f"Pull request #{pr_number} was updated."
        post_bot_comment(context, msg, "pr_updated", deterministic_hash(new_commit_sha))
        return

    # Get L2s for categories that need signatures (not yet approved)
    timestamp = datetime.now(tz=timezone.utc)
    category_states = compute_category_approval_states(context)

    pending_l2s = set()
    for cat, state in category_states.items():
        if state != ApprovalState.APPROVED:
            cat_l2s = get_category_l2s(cat, timestamp)
            pending_l2s.update(cat_l2s)

    # Build resign message
    resign_msg = ""
    if pending_l2s:
        signers = ", ".join(format_mention(context, l2) for l2 in sorted(pending_l2s))
        resign_msg = f" {signers} can you please check and sign again."

    # Build watchers message
    watchers_msg = ""
    if context.watchers:
        watcher_mentions = ", ".join(format_mention(context, w) for w in sorted(context.watchers))
        watchers_msg = f"\n\n{watcher_mentions} this is something you requested to watch as well."

    # Build new categories message (similar to welcome message format)
    new_categories_msg = ""
    new_categories = context.new_categories
    if new_categories:
        # Get packages for new categories
        new_pkg_lines = []
        for fv_key in context.cache.current_file_versions:
            if fv_key in context.cache.file_versions:
                fv = context.cache.file_versions[fv_key]
                pkg = file_to_package(context.repo_config, fv.filename)
                if pkg:
                    # Check if this package has any of the new categories
                    pkg_new_cats = [c for c in fv.categories if c in new_categories]
                    if pkg_new_cats:
                        new_pkg_lines.append(f"- {pkg} (**{', '.join(sorted(pkg_new_cats))}**)")

        if new_pkg_lines:
            # Remove duplicates and sort
            unique_pkg_lines = sorted(set(new_pkg_lines))
            new_categories_msg = "\n\nThe following packages are now also affected:\n" + "\n".join(
                unique_pkg_lines
            )

            # Add L2 mentions for new categories
            new_cat_l2s = set()
            for cat in new_categories:
                cat_l2s = get_category_l2s(cat, timestamp)
                new_cat_l2s.update(cat_l2s)

            if new_cat_l2s:
                new_l2_mentions = ", ".join(
                    format_mention(context, l2) for l2 in sorted(new_cat_l2s)
                )
                new_categories_msg += f"\n\n{new_l2_mentions} can you please review and sign?"

    # Build removed categories message
    removed_categories_msg = ""
    removed_categories = context.removed_categories
    if removed_categories:
        removed_cat_list = ", ".join(f"**{cat}**" for cat in sorted(removed_categories))
        removed_categories_msg = (
            f"\n\nThe following categories are no longer affected: {removed_cat_list}"
        )

    msg = f"Pull request #{pr_number} was updated.{resign_msg}{new_categories_msg}{removed_categories_msg}{watchers_msg}"
    post_bot_comment(context, msg, "pr_updated", deterministic_hash(new_commit_sha))


def check_for_new_commits(context: PRContext) -> None:
    """
    Check if there are new commits since the last bot message.

    Posts a "PR updated" message if new commits are detected.

    Note: this does NOT need to explicitly reset pre-check statuses (e.g.
    code-checks) to pending - that's an emergent property of GitHub commit
    statuses being scoped to a specific SHA: a new commit simply has no
    status yet, which already reads as PENDING elsewhere in the codebase.

    Args:
        context: PR processing context
    """
    if not context.is_pr or not context.last_commit:
        return

    # Get the SHA of the latest commit
    latest_commit = context.last_commit
    latest_sha = latest_commit.sha if hasattr(latest_commit, "sha") else str(latest_commit)

    # Check if we've already posted an update for this commit
    if has_bot_comment(context, "pr_updated", deterministic_hash(latest_sha)):
        logger.debug(f"Already posted update for commit {latest_sha[:8]}")
        return

    # Check if we've already posted the welcome message
    # If not, this is the first time seeing the PR - don't post update
    if not context.welcome_message_posted:
        # Check if welcome message exists (using marker)
        if has_bot_comment(context, "welcome"):
            context.welcome_message_posted = True
        else:
            # This is a new PR, don't post "updated" message
            logger.debug("New PR/Issue, skipping update message")
            return

    # Check if there are commits newer than the last bot comment
    last_bot_comment_time: Optional[datetime] = None
    for comment in context.comments.values():
        if context.cmsbuild_user and comment.user.login == context.cmsbuild_user:
            comment_time = get_comment_timestamp(comment)
            if last_bot_comment_time is None or comment_time > last_bot_comment_time:
                last_bot_comment_time = comment_time

    if last_bot_comment_time:
        # Check if the latest commit is after the last bot comment
        try:
            commit_time = ensure_tz_aware(latest_commit.commit.author.date)
            if commit_time > last_bot_comment_time:
                logger.info(f"New commit detected: {latest_sha[:8]}")

                post_pr_updated_message(context, latest_sha)
        except Exception as e:
            logger.warning(f"Could not compare commit times: {e}")


# =============================================================================
# MAIN PROCESSING FUNCTION
# =============================================================================


def process_pr(
    repo_config: types.ModuleType,
    gh,
    repo,
    issue,
    dryRun: bool,
    cmsbuild_user: str,
    force: bool = False,
    loglevel: Union[str, int] = "INFO",
) -> dict[str, Any]:
    """
    Main entry point for processing a PR or Issue.

    Args:
        repo_config: Repository configuration module
        gh: PyGithub GitHub instance
        repo: PyGithub Repository object
        issue: PyGithub Issue or PullRequest object
        dryRun: If True, don't make any changes
        cmsbuild_user: Bot's username (to detect own comments)
        force: If True, process PR/Issue even if marked with <cms-bot></cms-bot>
        loglevel: Logging level (string or int)

    Returns:
        Dict with processing results
    """

    if not cmsbuild_user:
        logger.error("cmsbuild_user not set, quitting")
        sys.exit(1)

    setup_logging(loglevel)

    # Initialize label patterns for auto-labeling
    initialize_labels(repo_config)

    # Determine if this is a PR or Issue
    is_pr = hasattr(issue, "pull_request") and issue.pull_request is not None
    # Alternative check for PyGithub PullRequest objects
    if not is_pr:
        is_pr = hasattr(issue, "merged")

    if is_pr:
        logger.info(f"Processing PR #{issue.number} in {repo.full_name}")
    else:
        logger.info(f"Processing Issue #{issue.number} in {repo.full_name}")

    # Get PR object if this is a PR
    pr = None
    if is_pr:
        try:
            pr = issue.as_pull_request()
        except AttributeError:
            # Already a PullRequest object
            pr = issue
        except Exception as e:
            logger.debug(f"as_pull_request() failed, fetching PR: {e}")
            pr = repo.get_pull(issue.number)

        # Check for PR with no files changed
        if pr.changed_files == 0 and not should_ignore_zero_changed_files(pr.body):
            logger.error("Ignoring: PR with no files changed")
            return {
                "pr_number": issue.number,
                "skipped": True,
                "reason": "No files changed",
                "is_pr": is_pr,
                "pr_state": None,
                "categories": {},
                "holds": [],
                "labels": [],
                "messages": [],
                "tests_triggered": [],
            }

    # Get body for ignore/notify checks
    body = (pr.body if pr else issue.body) or ""

    # Check if should be ignored (unless force flag is set)
    if not force and should_ignore_issue(repo_config, repo, issue):
        entity_type = "PR" if is_pr else "Issue"
        logger.info(f"{entity_type} #{issue.number} should be ignored, skipping processing")
        return {
            "pr_number": issue.number,
            "skipped": True,
            "reason": "ignored",
            "is_pr": is_pr,
            "pr_state": None,
            "categories": {},
            "holds": [],
            "labels": [],
            "messages": [],
            "tests_triggered": [],
        }

    # Check if notifications should omit @ symbol
    notify_without_at = should_notify_without_at(body)
    if notify_without_at:
        logger.debug("Has <notify></notify> tag, will omit @ in mentions")

    # Fetch all comments once and use throughout processing
    # Store as dict keyed by comment_id for O(1) lookups
    comments_list = list(issue.get_comments())
    api_rate_limits(gh)
    comments = {c.id: c for c in comments_list}
    logger.debug(f"Fetched {len(comments)} comments")

    # Fetch head commit for PRs - used for reset_on_push logic and status creation
    last_commit = None
    if is_pr and pr:
        try:
            head_sha = pr.head.sha
            last_commit = repo.get_commit(head_sha)
            logger.debug(f"Fetched head commit {head_sha[:8]}")
        except Exception as e:
            logger.warning(f"Failed to fetch head commit: {e}")

    # Load cache from comments
    cache = load_cache_from_comments(comments_list, dryRun)

    if cache is None:
        # Cache was created by a different bot version than the one currently
        # running (CMS_BOT_VERSION). load_cache_from_comments() has already
        # written cms-bot.properties to restart the Jenkins job with the
        # correct CMS_BOT_VERSION - this run must not process anything nor
        # touch the cache (no cache write happens below this point).
        logger.error(f"Aborting: bot version mismatch for #{issue.number}, job restart requested")
        return {
            "pr_number": issue.number,
            "skipped": True,
            "reason": "bot version mismatch, restarting job",
            "is_pr": is_pr,
            "pr_state": None,
            "categories": {},
            "holds": [],
            "labels": [],
            "messages": [],
            "tests_triggered": [],
        }

    # Use global command registry
    command_registry = get_global_registry()

    # Create context with comments and last commit
    context = PRContext(
        repo_config=repo_config,
        gh=gh,
        repo=repo,
        issue=issue,
        pr=pr,
        cache=cache,
        command_registry=command_registry,
        dry_run=dryRun,
        cmsbuild_user=cmsbuild_user,
        is_pr=is_pr,
        comments=comments,
    )
    context._last_commit = last_commit
    context.notify_without_at = notify_without_at

    # Categories that became legacy before this PR/issue was created are not required (v1)
    set_legacy_categories(repo_config, getattr(issue, "created_at", None))

    # A commit dated in the future cannot be ordered against comments: label and stop (v1)
    if is_pr and is_future_commit(context):
        logger.warning("==== Future commit found ====")
        if not dryRun and labels_enabled(context):
            if "future-commit" not in {label.name for label in issue.get_labels()}:
                issue.add_to_labels("future-commit")
        return {
            "pr_number": issue.number,
            "skipped": True,
            "reason": "future commit",
            "is_pr": is_pr,
            "pr_state": None,
            "categories": {},
            "holds": [],
            "labels": ["future-commit"],
            "messages": [],
            "tests_triggered": [],
        }

    init_l2_data(repo_config, context.cms_repo)

    # Set repository info (these are stored, computed properties derive from them)
    context.repo_name = repo.name
    context.repo_org = repo.owner.login if hasattr(repo.owner, "login") else repo.owner

    # Log draft state (property computes it automatically)
    if context.is_draft:
        logger.debug("PR is in draft state, disabling @-mentions")

    # Handle cms-bot self-test (PRs to cms-sw/cms-bot by core/externals L2s)
    if (
        is_pr
        and pr
        and repo.full_name == "cms-sw/cms-bot"
        and os_getenv("CMS_BOT_TEST_BRANCH", "master") == "master"
        and pr.state != "closed"
    ):
        author = issue.user.login
        author_categories = get_user_l2_categories(author, datetime.now(tz=timezone.utc))
        if {"externals", "core", "heterogeneous"}.intersection(author_categories):
            create_cms_bot_test_properties(pr, dryRun)
            return {
                "pr_number": issue.number,
                "is_pr": is_pr,
                "cms_bot_test": True,
                "reason": "cms-bot self-test triggered",
                "pr_state": None,
                "categories": {},
                "holds": [],
                "labels": [],
                "messages": [],
                "tests_triggered": [],
            }

    # PR-specific startup processing
    if is_pr and pr:
        # Check for PRs to development branch that should go to master
        if (
            context.cmssw_repo
            and context.cms_repo
            and pr.base.ref == CMSSW_DEVEL_BRANCH
            and pr.state != "closed"
        ):
            logger.error("This pull request must go in to master branch")
            if not dryRun:
                pr.edit(base="master")
                msg = (
                    f"{format_mention(context, pr.user.login)}, {CMSSW_DEVEL_BRANCH} branch is closed "
                    "for direct updates. cms-bot is going to move this PR to master branch.\n"
                    "In future, please use cmssw master branch to submit your changes.\n"
                )
                issue.create_comment(msg)
            return {
                "pr_number": issue.number,
                "is_pr": is_pr,
                "redirected": True,
                "reason": f"Redirected from {CMSSW_DEVEL_BRANCH} to master",
                "pr_state": None,
                "categories": {},
                "holds": [],
                "labels": [],
                "messages": [],
                "tests_triggered": [],
            }

        # Check if PR is to a closed branch
        if is_closed_branch(pr.base.ref):
            context.must_close = True

        # Process changes for the PR to determine required signatures
        chg_files: list[str] = []

        # Get signing checks based on repo and branch
        signing_checks = context.get_signing_checks_for_pr()

        # Add pre_checks categories (like code-checks) to signing_categories
        for cat in signing_checks.pre_checks:
            context.signing_categories.add(cat)

        if context.cmssw_repo or not context.external_repo:
            if context.cmssw_repo:
                update_milestone(repo, issue, pr, dryRun)

            # Fetch PR files once and cache both formats
            files_with_sha, chg_files = load_pr_files_info(context)
            api_rate_limits(gh)
            context._pr_files_with_sha = files_with_sha
            context.packages = {file_to_package(repo_config, f) for f in chg_files}
            add_nonblocking_labels(chg_files, context.pending_labels)
            context.create_test_property = True
        else:
            # External repo handling
            # Add 'externals' category if it's in extra_checks
            if "externals" in signing_checks.extra_checks:
                context.signing_categories.add("externals")
            context.packages = {f"externals/{repo.full_name}"}
            ex_pkg = external_to_package(repo.full_name)
            if ex_pkg:
                context.packages.add(ex_pkg)

            if (context.repo_org != GH_CMSSW_ORGANIZATION) or (
                context.repo_name in VALID_CMS_SW_REPOS_FOR_TESTS
            ):
                context.create_test_property = True

            # Skip invalid CMSDIST branches
            if context.cmsdist_repo and not re.match(VALID_CMSDIST_BRANCHES, pr.base.ref):
                logger.error("Skipping PR as it does not belong to valid CMSDIST branch")
                return {
                    "pr_number": issue.number,
                    "is_pr": is_pr,
                    "skipped": True,
                    "reason": "Invalid CMSDIST branch",
                    "pr_state": None,
                    "categories": {},
                    "holds": [],
                    "labels": [],
                    "messages": [],
                    "tests_triggered": [],
                }

            # Check for non-blocking labels in external repos
            try:
                if getattr(repo_config, "NONBLOCKING_LABELS", False):
                    files_with_sha, chg_files = load_pr_files_info(context)
                    api_rate_limits(gh)
                    context._pr_files_with_sha = files_with_sha
                    add_nonblocking_labels(chg_files, context.pending_labels)
            except (AttributeError, TypeError) as e:
                logger.debug(f"Could not add non-blocking labels: {e}")

        # Build package categories and update signing categories (common to all repos)
        if context.packages:
            logger.info(f"Following packages affected: {', '.join(sorted(context.packages))}")
            pkg_categories: set[str] = set()

            for package in context.packages:
                pkg_cats = get_package_categories(package)
                if pkg_cats:
                    pkg_categories.update(pkg_cats)

            context.signing_categories.update(pkg_categories)

            # Detect new packages (only for cmssw_repo)
            # This adds 'new-package' to signing_categories if there are packages without categories
            detect_new_packages(context)

        # Set create_test_property to False if PR is closed
        if pr.state == "closed":
            context.create_test_property = False

        # Load watchers based on changed files and categories
        if chg_files:
            context.watchers = get_watchers(context, chg_files)

        # Update file states (sets current_file_versions)
        changed_files, new_categories, removed_categories = update_file_states(context)
        if changed_files:
            logger.info(f"Changed files: {changed_files}")
        if new_categories:
            logger.info(f"New categories: {new_categories}")
        if removed_categories:
            logger.info(f"Removed categories: {removed_categories}")

        # Store new/removed categories for use in PR updated message
        context.new_categories = new_categories
        context.removed_categories = removed_categories

        # Check for new commits and post update message if needed
        check_for_new_commits(context)

        # Initialize jenkins status if not set (sets to "Waiting for authorized user...")
        initialize_jenkins_status(context)

    # Process all comments
    process_all_comments(context)

    # Process deferred build/test commands (after all comments seen)
    if is_pr:
        process_pending_build_test_commands(context)
        # Update test_parameters commit status
        update_test_parameters_status(context)

    # Check file count (for PRs only)
    if is_pr and pr:
        block_result = check_file_count(context)
        if block_result:
            # Save cache before returning
            save_cache_to_comments(issue, context.comments.values(), cache, dryRun)
            return block_result

    # Update status (labels, etc.) for both PRs and Issues
    old_labels, new_labels = update_pr_status(context)
    api_rate_limits(gh)

    # Post fully signed messages if state changed
    post_fully_signed_messages(context, old_labels, new_labels)

    # Post welcome message if this is the first time seeing this PR/Issue
    post_welcome_message(context)

    # Handle must_close (works for both PRs and Issues)
    if context.must_close:
        if dryRun:
            logger.info("[DRY RUN] Would close issue")
        else:
            try:
                issue.edit(state="closed")
                logger.info("Closed issue")
            except Exception as e:
                logger.error(f"Failed to close issue: {e}")
                context.messages.append(f"Failed to close issue: {e}")

    # Handle should_reopen (works for both PRs and Issues)
    if context.should_reopen:
        current_state = issue.state if hasattr(issue, "state") else "open"
        if current_state == "closed":
            if dryRun:
                logger.info("[DRY RUN] Would reopen issue")
            else:
                try:
                    issue.edit(state="open")
                    logger.info("Reopened issue")
                except Exception as e:
                    logger.error(f"Failed to reopen issue: {e}")
                    context.messages.append(f"Failed to reopen issue: {e}")

    # PR-specific state determination and actions
    pr_state = None
    if is_pr:
        # Determine PR state
        pr_state = determine_pr_state(context)
        logger.info(f"PR state: {pr_state.value}")

        # Handle automerge
        if automerge_enabled(repo_config) and can_merge(context):
            context.should_merge = True
            logger.info("PR eligible for automerge")

        # Perform merge if requested
        if context.should_merge and pr.state != "open":
            logger.info(f"Not merging: PR is {pr.state}")
        elif context.should_merge:
            if dryRun:
                logger.info("[DRY RUN] Would merge PR")
            else:
                try:
                    pr.merge()
                    context.merged = True
                    logger.info("PR merged successfully")
                except Exception as e:
                    if is_merge_conflict_error(e):
                        handle_merge_conflict(context)
                    else:
                        logger.error(f"Failed to merge PR: {e}")
                        context.messages.append(f"Merge failed: {e}")

        # Handle abort tests
        if context.abort_comment and context.create_test_property:
            logger.info("Creating abort test properties file")
            create_abort_properties(context)

        # Trigger tests if requested
        if context.create_test_property:
            for test_request in context.tests_to_run:
                params = build_test_parameters(context, test_request)
                logger.info(
                    f"Creating test properties: {test_request.verb} triggered by {test_request.triggered_by}"
                )
                create_test_properties_file(context, params)

        # Auto-trigger pending pre-checks (like code-checks) if not yet triggered
        if context.create_test_property:
            trigger_pending_pre_checks(context)

        # Handle manual code checks request (overrides auto-trigger settings)
        if context.code_checks_requested:
            logger.info("Creating code-checks properties file (manual request)")
            create_code_checks_properties(
                context,
                tool_conf=context.code_checks_tool_conf,
                apply_patch=context.code_checks_apply_patch,
            )

        # Check and process CI test results
        process_ci_test_results(context)
    else:
        # Issue-specific processing
        # Check for new data repo request issues
        if context.cmssw_repo and re.match(CREATE_REPO, issue.title or ""):
            logger.info(f"Creating new data repo properties for issue #{issue.number}")
            create_new_data_repo_properties(issue.number, dryRun)

    # Flush all pending bot comments
    flush_pending_comments(context)
    api_rate_limits(gh)

    # Flush all pending commit status updates
    flush_pending_statuses(context)
    api_rate_limits(gh)

    # Save cache
    save_cache_to_comments(issue, context.comments.values(), cache, dryRun)

    # Generate status message (for both PRs and Issues)
    status_message = generate_status_message(context)

    # Compute category states for return value (for PRs)
    category_states = compute_category_approval_states(context)

    # Get check types for result
    signing_checks = context.get_signing_checks_for_pr() if is_pr else SigningChecks()
    pre_checks = signing_checks.pre_checks
    extra_checks = signing_checks.extra_checks

    # Return results
    return {
        "pr_number": issue.number,
        "is_pr": is_pr,
        "pr_state": pr_state.value if pr_state else None,
        "can_merge": can_merge(context) if is_pr else False,
        "categories": {
            name: {
                "state": state.value,
                "check_type": (
                    "pre_check"
                    if name in pre_checks
                    else "extra_check" if name in extra_checks else "regular"
                ),
            }
            for name, state in category_states.items()
        },
        "holds": [{"category": h.category, "user": h.user} for h in context.holds],
        "labels": sorted(new_labels),
        "messages": context.messages,
        "status_message": status_message,
        "test_params": context.test_params,
        "tests_triggered": [
            {
                "verb": t.verb,
                "workflows": t.workflows,
                "prs": t.prs,
                "queue": t.queue,
                "build_full": t.build_full,
                "extra_packages": t.extra_packages,
                "triggered_by": t.triggered_by,
                "comment_id": t.comment_id,
            }
            for t in context.tests_to_run
        ],
        "merged": context.merged,
    }


# =============================================================================
# UTILITY FUNCTIONS FOR EXTERNAL USE
# =============================================================================


def add_custom_command(
    name: str,
    pattern: str,
    handler: Callable[..., bool],
    acl: Optional[Union[Iterable[str], Callable[..., bool]]] = None,
    description: str = "",
) -> None:
    """
    Add a custom command to the global registry.

    This allows external code to extend the bot with new commands.

    Args:
        name: Command identifier
        pattern: Regex pattern to match
        handler: Function(context, match, comment) -> bool
        acl: Access control (list of users/categories or callback)
        description: Human-readable description
    """
    _global_registry.register(name, pattern, handler, acl, description)


def set_category_status(
    context: PRContext,
    category: str,
    status: ApprovalState,
    dry_run: bool = False,
) -> None:
    """
    Set the status of a category (e.g., tests, code-checks).

    This is typically called by external processes (CI, linters) to report results.
    It creates a synthetic file version for the category if needed, which allows
    the normal approval flow to work.

    Args:
        context: PR processing context
        category: Category name (e.g., "tests", "code-checks")
        status: Approval state to set
        dry_run: If True, only log the action
    """
    if dry_run:
        logger.info(f"[DRY RUN] Would set {category} status to: {status.value}")
        return

    # Check if category already has a file version
    has_category = any(category in fv.categories for fv in context.cache.file_versions.values())

    if not has_category:
        # Add a synthetic file version for this category
        fv_key = f"::{category}::status"
        context.cache.file_versions[fv_key] = FileVersion(
            filename=f"::{category}",
            blob_sha="status",
            timestamp=datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            categories=[category],
        )

    logger.info(f"Set {category} status to: {status.value}")


if __name__ == "__main__":
    # This is just for testing/demonstration
    print("cms-bot module loaded successfully")
    print("Use process_pr() to process a PR")
    print("\nRegistered commands:")
    for cmd in _global_registry.commands:
        pr_flag = " (PR only)" if cmd.pr_only else ""
        print(f"  - {cmd.name}: {cmd.description}{pr_flag}")
