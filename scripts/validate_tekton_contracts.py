#!/usr/bin/env python3
"""Resolve Konflux PR targets and validate repo-specific build contracts.

The shell entry point (scripts/validate-build.sh) owns the runtime checks. This
helper owns parsing so Tekton, Dockerfile and supported-version contracts are
asserted against the files Konflux actually reads instead of hardcoded guesses.
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEKTON_GLOB = ".tekton/*pull-request.yaml"
WORKFLOW_PATH = ".github/workflows/pr-build-validation.yml"
PIPELINE_PATHS = frozenset(
    {
        "pipeline/multi-arch-container-build.yaml",
        "pipelines/multi-arch-container-build.yaml",
    }
)
SOURCE_URL_PARAM = "{{source_url}}"
REVISION_PARAM = "{{revision}}"
SOURCE_SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
MLFLOW_IMAGE_VAR_PATTERN = re.compile(
    r"^\$\{\{\s*vars\.MLFLOW_IMAGE\s*\|\|\s*'"
    r"[^'\s@]+@sha256:[0-9a-f]{64}"
    r"'\s*\}\}$"
)
PIPELINE_DEFAULTS: dict[str, Any] = {
    "hermetic": "false",
    "build-platforms": ["linux/x86_64"],
}
ROLE_HINTS = {
    "operator": ("mlflow-operator",),
    "tests": ("mlflow-tests",),
}


def fail(message: str) -> None:
    print(f"❌ {message}", file=sys.stderr)
    raise SystemExit(1)


def ok(message: str) -> None:
    print(f"✅ {message}")


def info(message: str) -> None:
    print(f"   {message}")


def read_text(relative: str) -> str:
    path = (ROOT / relative).resolve()
    if not path.is_relative_to(ROOT):
        fail(f"required file escapes the repository: {relative}")
    if not path.is_file():
        fail(f"required file is missing: {relative}")
    return path.read_text(encoding="utf-8")


def load_yaml(relative: str) -> dict[str, Any]:
    try:
        document = yaml.safe_load(read_text(relative))
    except yaml.YAMLError as exc:
        fail(f"cannot parse {relative}: {exc}")
    if not isinstance(document, dict):
        fail(f"{relative} did not parse to a YAML mapping")
    return document


def params_map(spec: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for item in spec.get("params", []) or []:
        if not isinstance(item, dict) or "name" not in item:
            fail(f"invalid Tekton param entry: {item!r}")
        params[item["name"]] = item.get("value")
    return params


def workflow_pull_request_branches() -> list[str]:
    workflow = load_yaml(WORKFLOW_PATH)
    triggers = workflow.get("on") or workflow.get(True) or {}
    pull_request = triggers.get("pull_request") or {}
    branches = pull_request.get("branches")
    if isinstance(branches, str):
        branches = [branches]
    if branches is None:
        return []
    if not isinstance(branches, list) or not all(
        isinstance(branch, str) and branch for branch in branches
    ):
        fail(f"{WORKFLOW_PATH}: invalid pull_request branch filter {branches!r}")
    return branches


def canonical_github_repository_url(value: str) -> str:
    normalized = value.strip().rstrip("/")
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    if not re.fullmatch(
        r"https://github\.com/[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*",
        normalized,
    ):
        fail(f"expected a GitHub HTTPS repository URL, got {value!r}")
    return normalized


def configured_repository_url() -> str | None:
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repository:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        fail(f"invalid GITHUB_REPOSITORY value {repository!r}")
    return canonical_github_repository_url(f"https://github.com/{repository}")


def annotation_repository_url(relative: str, annotations: dict[str, Any]) -> str:
    value = annotations.get("build.appstudio.openshift.io/repo")
    suffix = f"?rev={REVISION_PARAM}"
    if not isinstance(value, str) or not value.endswith(suffix):
        fail(
            f"{relative}: build.appstudio.openshift.io/repo must end with {suffix!r}"
        )
    return canonical_github_repository_url(value[: -len(suffix)])


FIELD_COMPARISON = re.compile(
    r"""^(event|target_branch|target_url)\s*(==|!=)\s*(?:"([^"\\]*)"|'([^'\\]*)')$"""
)
MODELED_FIELDS = frozenset({"event", "target_branch", "target_url"})
CEL_TOKEN = re.compile(
    r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?P<identifier>[A-Za-z_][A-Za-z0-9_]*)''',
    re.DOTALL,
)


class FieldConstraint:
    """Values a CEL field may take for the trigger to fire."""

    def __init__(
        self,
        allowed: set[str] | None = None,
        forbidden: frozenset[str] = frozenset(),
    ) -> None:
        self.allowed = allowed
        self.forbidden = forbidden

    def intersect(self, other: "FieldConstraint") -> "FieldConstraint":
        if self.allowed is None:
            allowed = other.allowed
        elif other.allowed is None:
            allowed = self.allowed
        else:
            allowed = self.allowed & other.allowed
        return FieldConstraint(allowed, self.forbidden | other.forbidden)

    def union(self, other: "FieldConstraint") -> "FieldConstraint":
        if self.allowed is None or other.allowed is None:
            allowed = None
        else:
            allowed = self.allowed | other.allowed
        return FieldConstraint(allowed, self.forbidden & other.forbidden)

    def allows(self, value: str) -> bool:
        if value in self.forbidden:
            return False
        return self.allowed is None or value in self.allowed

    def describe(self) -> str:
        parts: list[str] = []
        if self.allowed is not None:
            parts.append("one of " + ", ".join(repr(item) for item in sorted(self.allowed)))
        if self.forbidden:
            parts.append("not " + ", ".join(repr(item) for item in sorted(self.forbidden)))
        return " and ".join(parts) if parts else "any value"


def split_cel(text: str, operator: str) -> list[str]:
    """Split on a top-level boolean operator, ignoring parens and strings."""

    parts: list[str] = []
    depth = 0
    quote = ""
    index = 0
    start = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in {'"', "'"}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and text.startswith(operator, index):
            parts.append(text[start:index])
            index += len(operator)
            start = index
            continue
        index += 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


def strip_cel_parens(text: str) -> str:
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        quote = ""
        escaped = False
        balanced = True
        for index, char in enumerate(text):
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = ""
                continue
            if char in {'"', "'"}:
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0 and index != len(text) - 1:
                    balanced = False
                    break
        if not balanced:
            break
        text = text[1:-1].strip()
    return text


def cel_conjuncts(text: str) -> Iterator[str]:
    text = strip_cel_parens(text)
    # CEL's || binds less tightly than &&. Keep a top-level disjunction
    # intact so the caller can reject alternatives that mix fields.
    if len(split_cel(text, "||")) > 1:
        yield text
        return
    parts = split_cel(text, "&&")
    if len(parts) > 1:
        for part in parts:
            yield from cel_conjuncts(part)
    elif parts:
        yield text


def parse_field_comparison(text: str) -> tuple[str, str, str] | None:
    match = FIELD_COMPARISON.fullmatch(text)
    if match is None:
        return None
    field, operator, double_quoted, single_quoted = match.groups()
    return field, operator, double_quoted if double_quoted is not None else single_quoted


def references_modeled_field(text: str) -> bool:
    return any(
        token.group("identifier") in MODELED_FIELDS for token in CEL_TOKEN.finditer(text)
    )


def pull_request_trigger(
    relative: str, document: dict[str, Any]
) -> dict[str, FieldConstraint]:
    """Return the field constraints the pull_request trigger requires.

    Konflux adds clauses such as ``konflux_cluster == "..."`` or GitHub file
    filters. Those can only narrow a conjunction, so a clause this helper does
    not model is tolerated only if it does not constrain a modeled field. A
    disjunction widens the trigger, so every disjunct must compare the same
    field and a mixed-field OR is rejected.
    """

    annotations = (document.get("metadata") or {}).get("annotations") or {}
    expression = annotations.get("pipelinesascode.tekton.dev/on-cel-expression")
    if not isinstance(expression, str):
        fail(f"{relative}: pull_request CEL trigger is missing")
    normalized = " ".join(expression.split())
    constraints: dict[str, FieldConstraint] = {}
    for conjunct in cel_conjuncts(normalized):
        disjuncts = split_cel(conjunct, "||")
        if len(disjuncts) > 1:
            parsed = [parse_field_comparison(strip_cel_parens(item)) for item in disjuncts]
            if any(match is None for match in parsed):
                fail(
                    f"{relative}: pull_request CEL disjunction must only compare one "
                    f"of event/target_branch/target_url, got {conjunct!r}"
                )
            comparisons = [comparison for comparison in parsed if comparison is not None]
            fields = {field for field, _, _ in comparisons}
            operators = {operator for _, operator, _ in comparisons}
            if len(fields) != 1 or operators != {"=="}:
                fail(
                    f"{relative}: pull_request CEL disjunction mixes "
                    f"{sorted(fields)} or uses !=; refusing to guess which builds "
                    "the trigger covers"
                )
            field = fields.pop()
            values = {value for _, _, value in comparisons}
            conjunction = FieldConstraint(allowed=values)
        else:
            comparison = parse_field_comparison(conjunct)
            if comparison is None:
                if references_modeled_field(conjunct):
                    fail(f"{relative}: unsupported pull_request CEL comparison {conjunct!r}")
                continue
            field, operator, value = comparison
            conjunction = FieldConstraint(
                allowed={value} if operator == "==" else None,
                forbidden=frozenset() if operator == "==" else frozenset({value}),
            )
        current = constraints.get(field)
        constraints[field] = (
            conjunction if current is None else current.intersect(conjunction)
        )
    return constraints


def trigger_covers(
    constraints: dict[str, FieldConstraint],
    *,
    event: str,
    branch: str,
    repository_url: str,
) -> tuple[bool, str]:
    checks = (
        ("event", event),
        ("target_branch", branch),
        ("target_url", repository_url),
    )
    for name, value in checks:
        constraint = constraints.get(name)
        if constraint is not None and not constraint.allows(value):
            return False, (
                f"CEL {name} allows {constraint.describe()}, not {value!r}"
            )
    return True, ""


def assert_pull_request_trigger(
    relative: str,
    document: dict[str, Any],
    branch_patterns: list[str],
    repository_url: str,
    *,
    base_ref: str | None = None,
) -> None:
    constraints = pull_request_trigger(relative, document)
    event = constraints.get("event")
    if event is None or not event.allows("pull_request"):
        detail = "any event" if event is None else event.describe()
        fail(
            f"{relative}: pull_request CEL trigger must allow event == "
            f"'pull_request', got {detail}"
        )
    expected_url = canonical_github_repository_url(repository_url)
    url = constraints.get("target_url")
    if url is not None and not url.allows(expected_url):
        fail(
            f"{relative}: pull_request CEL target_url allows {url.describe()}; "
            f"expected the PipelineRun repository {expected_url!r}"
        )
    branch = constraints.get("target_branch")
    if branch is not None and branch.allowed is not None and branch_patterns:
        if not any(
            fnmatch.fnmatchcase(value, pattern)
            for value in branch.allowed
            for pattern in branch_patterns
        ):
            fail(
                f"{relative}: target branch {branch.describe()} is not accepted by "
                f"{WORKFLOW_PATH} branch filters {branch_patterns!r}"
            )
    if base_ref is not None:
        covered, reason = trigger_covers(
            constraints, event="pull_request", branch=base_ref, repository_url=expected_url
        )
        if not covered:
            fail(f"{relative}: no Konflux PR build for base branch {base_ref!r}: {reason}")


def branch_coverage(base_ref: str, root: Path | None = None) -> tuple[bool, str]:
    root = ROOT if root is None else root.resolve()
    files = sorted(root.glob(TEKTON_GLOB))
    if not files:
        fail(f"no Konflux PR PipelineRuns matched {TEKTON_GLOB}")
    matches: list[str] = []
    not_covered: list[str] = []
    for path in files:
        relative = str(path.relative_to(root))
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                raise ValueError("PipelineRun path escapes the checkout")
            document = yaml.safe_load(resolved.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError(f"{relative} did not parse to a YAML mapping")
            if document.get("kind") != "PipelineRun":
                continue
            constraints = pull_request_trigger(relative, document)
            annotations = (document.get("metadata") or {}).get("annotations") or {}
            repository_url = annotation_repository_url(relative, annotations)
        except (OSError, yaml.YAMLError, ValueError) as exc:
            fail(f"cannot parse {relative}: {exc}")
        except SystemExit:
            not_covered.append(f"{relative} (unreadable pull_request CEL trigger)")
            continue
        covered, reason = trigger_covers(
            constraints,
            event="pull_request",
            branch=base_ref,
            repository_url=repository_url,
        )
        if covered:
            matches.append(relative)
        else:
            not_covered.append(f"{relative} ({reason})")
    if not matches:
        return False, (
            f"base branch {base_ref!r} is not built by any Konflux PR "
            f"PipelineRun: {', '.join(not_covered)}"
        )
    return True, (
        f"Konflux PR PipelineRuns build base branch {base_ref!r}: "
        f"{', '.join(matches)}"
    )


def assert_trusted_registry(relative: str, image_repository: str) -> None:
    """Keep the provenance lookup inside the registry the repository trusts.

    ``output-image`` is read from the PR branch, so without this guard a
    candidate could point the build and the attestation lookup at a registry it
    controls.
    """

    trusted = os.environ.get("TRUSTED_REGISTRY", "").strip().rstrip("/")
    if not trusted:
        return
    if not re.fullmatch(r"[^\s@]+", trusted):
        fail(f"invalid TRUSTED_REGISTRY value {trusted!r}")
    if image_repository == trusted or image_repository.startswith(trusted + "/"):
        return
    fail(
        f"{relative}: output-image repository {image_repository!r} is outside "
        f"TRUSTED_REGISTRY {trusted!r}; refusing to build or verify an image "
        "the pull request can redirect"
    )


def param_has_value(value: Any) -> bool:
    return value not in (None, "", [], {})


def normalize_platforms(value: Any) -> list[str]:
    if value is None:
        value = PIPELINE_DEFAULTS["build-platforms"]
    if isinstance(value, str):
        platforms = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, list):
        platforms = [str(part).strip() for part in value if str(part).strip()]
    else:
        fail(f"unsupported build-platforms value: {value!r}")
    if not platforms:
        fail("build-platforms resolved to an empty list")
    return platforms


def docker_platform(platforms: list[str]) -> str:
    # Konflux platform names can include a runner size; Docker needs only the
    # architecture. The CI smoke tests are amd64, regardless of list order.
    architectures = {platform.rsplit("/", 1)[-1] for platform in platforms}
    if architectures & {"x86_64", "amd64"}:
        return "linux/amd64"
    if architectures & {"aarch64", "arm64"}:
        return "linux/arm64"
    fail(f"unsupported Konflux build platforms: {platforms!r}")


def infer_role(
    relative: str, image: str, tags: list[str], *, combined_candidate: bool
) -> str | None:
    """Derive the build role from the pipeline name and image, not one path.

    ODH names the images after the role, while a combined RHDS PipelineRun can
    publish ``odh-mlflow-operator-rhel9`` or push both roles through
    ``pull-request-pipelines``. Image and tag hints win; the PipelineRun name
    is the fallback; a repository with one PipelineRun is the combined build.
    """
    image_haystacks = (image.lower(), *(tag.lower() for tag in tags))
    matches = {
        role
        for role, hints in ROLE_HINTS.items()
        if any(hint in haystack for hint in hints for haystack in image_haystacks)
    }
    if len(matches) == 1:
        return matches.pop()
    name = relative.rsplit("/", 1)[-1].lower()
    matches = {
        role
        for role, hints in ROLE_HINTS.items()
        if any(hint in name for hint in hints)
    }
    if len(matches) == 1:
        return matches.pop()
    if combined_candidate:
        return "operator"
    return None


def resolve_targets(*, base_ref: str | None = None) -> dict[str, dict[str, Any]]:
    files = sorted(ROOT.glob(TEKTON_GLOB))
    if not files:
        fail(f"no Konflux PR PipelineRuns matched {TEKTON_GLOB}")

    targets: dict[str, dict[str, Any]] = {}
    branch_patterns = workflow_pull_request_branches()
    configured_repository = configured_repository_url()
    for path in files:
        relative = str(path.relative_to(ROOT))
        document = load_yaml(relative)
        if document.get("kind") != "PipelineRun":
            continue

        annotations = (document.get("metadata") or {}).get("annotations") or {}
        repository_url = annotation_repository_url(relative, annotations)
        if configured_repository and repository_url != configured_repository:
            fail(
                f"{relative}: PipelineRun repository {repository_url!r} does not "
                f"match GITHUB_REPOSITORY {configured_repository!r}"
            )
        assert_pull_request_trigger(
            relative, document, branch_patterns, repository_url, base_ref=base_ref
        )

        spec = document.get("spec", {}) or {}
        params = params_map(spec)
        for required in ("output-image", "dockerfile", "path-context"):
            if not params.get(required):
                fail(f"{relative}: spec.params is missing non-empty {required}")
        for name, expected in (
            ("git-url", SOURCE_URL_PARAM),
            ("revision", REVISION_PARAM),
        ):
            if str(params.get(name)) != expected:
                fail(
                    f"{relative}: spec.params {name} must be {expected!r}, "
                    f"got {params.get(name)!r}"
                )
        expected_annotations = {
            "build.appstudio.openshift.io/repo": f"{repository_url}?rev={REVISION_PARAM}",
            "build.appstudio.redhat.com/commit_sha": REVISION_PARAM,
            "build.appstudio.redhat.com/target_branch": "{{target_branch}}",
        }
        for name, expected in expected_annotations.items():
            if annotations.get(name) != expected:
                fail(
                    f"{relative}: annotation {name} must be {expected!r}, "
                    f"got {annotations.get(name)!r}"
                )
        for unsupported in ("build-args", "build-args-file"):
            if param_has_value(params.get(unsupported)):
                fail(
                    f"{relative}: {unsupported} is not simulated; refusing to build "
                    "an image that differs from the Konflux target"
                )

        image = str(params["output-image"])
        declared_tags = params.get("additional-tags")
        raw_tags = declared_tags if isinstance(declared_tags, list) else []
        tag_values = [str(tag) for tag in raw_tags]
        role = infer_role(
            relative,
            image,
            tag_values,
            combined_candidate=len(files) == 1,
        )
        if role is None:
            fail(
                f"{relative}: cannot derive a build role from PR image {image!r}; "
                f"expected an image, tag or PipelineRun name containing one of "
                f"{sorted(ROLE_HINTS)}"
            )
        if role in targets:
            fail(f"duplicate Konflux PR target for role {role!r}: {relative}")

        pipeline_ref = spec.get("pipelineRef", {}) or {}
        ref_params: dict[str, str] = {}
        for item in pipeline_ref.get("params", []) or []:
            if isinstance(item, dict) and "name" in item:
                ref_params[str(item["name"])] = str(item.get("value", ""))
        if pipeline_ref.get("resolver") != "git":
            fail(f"{relative}: expected a git pipelineRef resolver")
        if ref_params.get("pathInRepo") not in PIPELINE_PATHS:
            fail(
                f"{relative}: unexpected pipelineRef pathInRepo "
                f"{ref_params.get('pathInRepo')!r}; expected one of "
                f"{sorted(PIPELINE_PATHS)}"
            )

        dockerfile = str(params["dockerfile"])
        context = str(params["path-context"])
        context_path = (ROOT / context).resolve()
        dockerfile_path = (context_path / dockerfile).resolve()
        if ROOT not in context_path.parents and context_path != ROOT:
            fail(f"{relative}: path-context escapes the repository: {context}")
        if not context_path.is_dir():
            fail(f"{relative}: path-context does not exist: {context}")
        if not dockerfile_path.is_file():
            fail(
                f"{relative}: dockerfile does not exist under path-context: "
                f"{context.rstrip('/')}/{dockerfile}"
            )
        if ROOT.resolve() not in dockerfile_path.parents and dockerfile_path != ROOT.resolve():
            fail(f"{relative}: dockerfile escapes the repository: {dockerfile_path}")

        hermetic = str(params.get("hermetic", PIPELINE_DEFAULTS["hermetic"])).lower()
        if hermetic not in ("true", "false"):
            fail(
                f"{relative}: hermetic must be 'true' or 'false', got {hermetic!r}"
            )
        platforms = normalize_platforms(params.get("build-platforms"))
        if declared_tags is None:
            tags: list[str] = []
        elif isinstance(declared_tags, list):
            tags = [str(tag) for tag in declared_tags]
        else:
            fail(
                f"{relative}: additional-tags must be a list, got {declared_tags!r}"
            )
        commit_tags = [tag for tag in tags if REVISION_PARAM in tag]
        if tags and not commit_tags:
            fail(
                f"{relative}: additional-tags must include a tag templated on "
                f"{REVISION_PARAM!r} when additional tags are declared"
            )

        image_without_digest = image.split("@", 1)[0]
        last_slash = image_without_digest.rfind("/")
        last_colon = image_without_digest.rfind(":")
        if last_colon > last_slash:
            image_repository = image_without_digest[:last_colon]
        else:
            image_repository = image_without_digest

        if (
            REVISION_PARAM in image_repository
            or REVISION_PARAM in image[len(image_without_digest):]
        ):
            fail(f"{relative}: {REVISION_PARAM} is only supported in the output-image tag")
        assert_trusted_registry(relative, image_repository)

        targets[role] = {
            "role": role,
            "pipelineRun": relative,
            "image": image,
            # Tekton interprets dockerfile relative to path-context. Store both
            # values repo-relative so every later check reads the same file the
            # pipeline builds without assuming the context is the repo root.
            "dockerfile": dockerfile_path.relative_to(ROOT).as_posix(),
            "context": context_path.relative_to(ROOT).as_posix(),
            "declaredDockerfile": dockerfile,
            "declaredContext": context,
            "hermetic": hermetic,
            "platforms": platforms,
            "additionalTags": tags,
            "imageRepository": image_repository,
            "commitTag": commit_tags[0] if commit_tags else None,
        }

    if "operator" not in targets:
        fail(
            "expected an operator PR build target, found "
            f"{sorted(targets) or 'none'}"
        )
    return {role: targets[role] for role in sorted(targets)}


def expand_output_image(image: str, source_sha: str) -> str:
    if REVISION_PARAM not in image:
        return image
    if not SOURCE_SHA_PATTERN.fullmatch(source_sha):
        fail("expanding an output-image tag requires a full 40-character source SHA")
    return image.replace(REVISION_PARAM, source_sha)


def emit_target_env(role: str) -> None:
    target = resolve_targets().get(role)
    if target is None:
        fail(f"unknown target role {role!r}")
    image = target["image"]
    if REVISION_PARAM in image:
        try:
            source_sha = subprocess.check_output(
                ["git", "rev-parse", "--verify", "HEAD"], cwd=ROOT, text=True
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            fail("cannot resolve the checked-out SHA for the output-image tag")
        image = expand_output_image(image, source_sha)
    values = {
        "IMAGE": image,
        "DOCKERFILE": target["dockerfile"],
        "CONTEXT": target["context"],
        "HERMETIC": target["hermetic"],
        "DOCKER_PLATFORM": docker_platform(target["platforms"]),
        "PIPELINE_RUN": target["pipelineRun"],
    }
    for key, value in values.items():
        text = str(value)
        if "\n" in text or "\r" in text:
            fail(f"target field {key} contains a newline")
        # The shell entry point parses these assignments with `read`, never
        # `eval`, so values are emitted unquoted and validated by the caller.
        print(f"SIM_TARGET_{key}={text}")


def dockerfile_instructions(relative: str) -> list[tuple[str, str]]:
    instructions: list[tuple[str, str]] = []
    buffer = ""
    for raw_line in read_text(relative).splitlines():
        if not buffer and (not raw_line.strip() or raw_line.lstrip().startswith("#")):
            continue
        line = raw_line.rstrip()
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        buffer += line
        parts = buffer.strip().split(None, 1)
        if parts:
            instructions.append((parts[0].upper(), parts[1] if len(parts) > 1 else ""))
        buffer = ""
    if buffer.strip():
        parts = buffer.strip().split(None, 1)
        instructions.append((parts[0].upper(), parts[1] if len(parts) > 1 else ""))
    return instructions


def builder_go_version(relative: str | None = None) -> str:
    if relative is None:
        relative = resolve_targets()["operator"]["dockerfile"]
    for command, arguments in dockerfile_instructions(relative):
        if command != "FROM":
            continue
        match = re.search(r"go-toolset:(\d+\.\d+)", arguments)
        if match:
            return match.group(1)
    fail(f"{relative}: could not find a go-toolset builder version")
    raise AssertionError("unreachable")


def parse_copy(arguments: str) -> tuple[list[str], list[str], str]:
    remainder = arguments.strip()
    flags: list[str] = []
    while True:
        match = re.match(r"--\S+", remainder)
        if match is None:
            break
        flags.append(match.group(0))
        remainder = remainder[match.end():].lstrip()
    if not remainder:
        fail(f"COPY requires at least one source and a destination: {arguments!r}")

    operands: list[str]
    if remainder.startswith("["):
        try:
            value = json.loads(remainder)
        except json.JSONDecodeError as exc:
            fail(f"cannot parse COPY JSON arguments {arguments!r}: {exc}")
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            fail(f"COPY JSON arguments must be a string array: {arguments!r}")
        operands = value
    else:
        try:
            operands = shlex.split(remainder)
        except ValueError as exc:
            fail(f"cannot parse COPY arguments {arguments!r}: {exc}")

    if len(operands) < 2:
        fail(f"COPY requires at least one source and a destination: {arguments!r}")
    return flags, operands[:-1], operands[-1]


def normalize_source(source: str) -> str:
    return posixpath.normpath(source)


def assert_copy_sources(relative: str, context: str) -> int:
    context_path = (ROOT / context).resolve()
    checked = 0
    for command, arguments in dockerfile_instructions(relative):
        if command not in ("COPY", "ADD"):
            continue
        flags, sources, _destination = parse_copy(arguments)
        if any(flag.startswith("--from") for flag in flags):
            continue
        for source in sources:
            if source in (".", "./"):
                checked += 1
                continue
            source_path = Path(source)
            if source_path.is_absolute():
                fail(f"{relative}: COPY source must be relative to path-context: {source}")
            if ".." in source_path.parts:
                fail(f"{relative}: COPY source escapes path-context: {source}")
            pattern = str(context_path / source)
            if any(character in source for character in "*?["):
                matches = [
                    Path(match).resolve()
                    for match in glob.glob(pattern, recursive=True)
                ]
                if not matches:
                    fail(f"{relative}: COPY source glob matched nothing: {source}")
                for match in matches:
                    if context_path not in match.parents and match != context_path:
                        fail(
                            f"{relative}: COPY glob match escapes path-context: "
                            f"{source} -> {match}"
                        )
            else:
                resolved = Path(pattern).resolve()
                if not resolved.exists():
                    fail(f"{relative}: COPY source does not exist: {source}")
                if context_path not in resolved.parents and resolved != context_path:
                    fail(f"{relative}: COPY source escapes path-context: {source}")
            checked += 1
    ok(f"{relative}: {checked} local COPY/ADD sources exist under path-context")
    return checked


def instruction_values(
    instructions: list[tuple[str, str]], command: str
) -> list[str]:
    return [arguments for name, arguments in instructions if name == command]


def json_instruction(arguments: str, label: str) -> list[Any]:
    try:
        value = json.loads(arguments)
    except json.JSONDecodeError as exc:
        fail(f"{label} is not valid JSON: {arguments!r}: {exc}")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        fail(f"{label} must be a JSON string array: {arguments!r}")
    return value


def final_stage(instructions: list[tuple[str, str]]) -> list[tuple[str, str]]:
    indexes = [index for index, (command, _) in enumerate(instructions) if command == "FROM"]
    if not indexes:
        fail("Dockerfile has no FROM instruction")
    return instructions[indexes[-1]:]


def stage_value(
    instructions: list[tuple[str, str]], variable: str
) -> str | None:
    value: str | None = None
    for command, arguments in instructions:
        if command == "ARG":
            try:
                tokens = shlex.split(arguments)
            except ValueError:
                continue
            for token in tokens:
                name, separator, default = token.partition("=")
                if name == variable:
                    value = default if separator else None
        elif command == "ENV":
            try:
                tokens = shlex.split(arguments)
            except ValueError:
                continue
            if tokens and "=" not in tokens[0]:
                if tokens[0] == variable and len(tokens) > 1:
                    value = " ".join(tokens[1:])
                continue
            for token in tokens:
                name, separator, default = token.partition("=")
                if name == variable:
                    value = default if separator else None
    return value


def assert_fips_manager_build(
    relative: str, instructions: list[tuple[str, str]]
) -> None:
    build_index = -1
    build_arguments = ""
    for index, (command, arguments) in enumerate(instructions):
        if command != "RUN" or "go build" not in arguments:
            continue
        if "cmd/main.go" in arguments and re.search(r"-o\s+\S*manager\b", arguments):
            build_index = index
            build_arguments = arguments
            break
    if build_index < 0:
        fail(f"{relative}: no RUN step builds the packaged manager with -o manager")

    stage_start = max(
        index
        for index, (command, _arguments) in enumerate(instructions)
        if command == "FROM" and index < build_index
    )
    cgo_default = stage_value(instructions[stage_start:build_index], "CGO_ENABLED")
    if cgo_default != "1":
        fail(
            f"{relative}: effective CGO_ENABLED for the packaged /manager is "
            f"{cgo_default!r}; the FIPS branch requires an ARG/ENV default of 1"
        )

    branch = re.search(
        r"if\s+\[\s*\"?\$\{?CGO_ENABLED\}?\"?\s*=\s*\"?1\"?\s*\]\s*;\s*then"
        r"(?P<fips>.*?)\belse\b(?P<nonfips>.*?)\bfi\b",
        build_arguments,
        re.DOTALL,
    )
    if not branch:
        fail(
            f"{relative}: manager build does not select the FIPS branch with "
            "'if [ \"$CGO_ENABLED\" = \"1\" ]'"
        )
    fips = branch.group("fips")
    nonfips = branch.group("nonfips")
    if not re.search(r"\bCGO_ENABLED=1\b", fips):
        fail(f"{relative}: FIPS manager branch must build with CGO_ENABLED=1")
    if "GOEXPERIMENT=strictfipsruntime" not in fips:
        fail(f"{relative}: FIPS manager branch must set GOEXPERIMENT=strictfipsruntime")
    if "-tags strictfipsruntime" not in fips:
        fail(f"{relative}: FIPS manager branch must pass -tags strictfipsruntime")
    if "CGO_ENABLED=0" not in nonfips:
        fail(f"{relative}: the non-FIPS branch must set CGO_ENABLED=0 for local builds")
    if "GOEXPERIMENT=strictfipsruntime" in nonfips or "-tags strictfipsruntime" in nonfips:
        fail(f"{relative}: the non-FIPS branch must not inherit the FIPS build flags")
    if not re.search(r"-o\s+(?:/workspace/)?manager\b", fips):
        fail(
            f"{relative}: FIPS manager branch must write the binary later copied "
            "to /manager"
        )
    if "cmd/main.go" not in fips:
        fail(f"{relative}: FIPS manager branch must build cmd/main.go")

    workdir = "/"
    for command, arguments in instructions[stage_start:build_index]:
        if command == "WORKDIR":
            workdir = arguments.strip()
    if workdir.rstrip("/") != "/workspace":
        fail(
            f"{relative}: builder WORKDIR is {workdir!r}, so '-o manager' is not "
            "the /workspace/manager the final image copies"
        )
    ok(
        f"{relative}: effective manager build selects CGO_ENABLED=1 with "
        "GOEXPERIMENT and -tags strictfipsruntime"
    )


def assert_operator_dockerfile(relative: str) -> None:
    instructions = dockerfile_instructions(relative)
    text = read_text(relative)
    stage = final_stage(instructions)

    copies = [parse_copy(arguments) for command, arguments in stage if command == "COPY"]
    manager_copy = any(
        "--from=builder" in flags
        and sources == ["/workspace/manager"]
        and destination in (".", "/manager")
        for flags, sources, destination in copies
    )
    chart_copy = any(
        "--from=builder" in flags
        and sources == ["/workspace/charts/mlflow"]
        and destination == "charts/mlflow"
        for flags, sources, destination in copies
    )
    if not manager_copy:
        fail(f"{relative}: final image must COPY --from=builder /workspace/manager to /manager")
    if not chart_copy:
        fail(f"{relative}: final image must COPY --from=builder /workspace/charts/mlflow to charts/mlflow")

    entrypoints = instruction_values(stage, "ENTRYPOINT")
    if not entrypoints or json_instruction(entrypoints[-1], f"{relative} ENTRYPOINT") != ["/manager"]:
        fail(f'{relative}: ENTRYPOINT must be ["/manager"] in the final image')
    users = instruction_values(stage, "USER")
    if not users or users[-1].strip() != "1001":
        fail(f"{relative}: final image must run as USER 1001")
    if "registry.access.redhat.com/ubi9/ubi-minimal" not in text:
        fail(f"{relative}: runtime base image must be the UBI 9 minimal image")
    assert_fips_manager_build(relative, instructions)

    builder_copies = [
        parse_copy(arguments)
        for command, arguments in instructions
        if command == "COPY"
    ]
    copied_sources = {
        normalize_source(source)
        for flags, sources, _destination in builder_copies
        if not any(flag.startswith("--from") for flag in flags)
        for source in sources
    }
    download_indexes = [
        index
        for index, (command, arguments) in enumerate(instructions)
        if command == "RUN" and "go mod download" in arguments
    ]
    if not download_indexes:
        fail(f"{relative}: expected a 'go mod download' layer")
    download_index = download_indexes[0]
    before_download = {
        normalize_source(source)
        for command, arguments in instructions[:download_index]
        if command == "COPY"
        for flags, sources, _destination in [parse_copy(arguments)]
        if not any(flag.startswith("--from") for flag in flags)
        for source in sources
    }
    required = {"go.mod", "go.sum", "api/go.mod", "api/go.sum"}
    missing = sorted(required - before_download)
    if missing:
        fail(
            f"{relative}: module manifests must be COPYed before 'go mod download': "
            + ", ".join(missing)
        )
    if not required.issubset(copied_sources):
        fail(f"{relative}: missing module manifest COPY in builder stage")
    ok(f"{relative}: operator image contents, entrypoint, user and FIPS flags match the contract")


def assert_tests_dockerfile(relative: str) -> None:
    instructions = dockerfile_instructions(relative)
    stage = final_stage(instructions)
    text = read_text(relative)

    froms = instruction_values(stage, "FROM")
    if not froms or not re.search(r"ubi-minimal:\d+\.\d+", froms[-1]):
        fail(f"{relative}: expected a pinned UBI minimal runtime base image")
    entrypoints = instruction_values(stage, "ENTRYPOINT")
    expected_entrypoint = ["bash", "mlflow-tests/images/test-run.sh"]
    if not entrypoints or json_instruction(entrypoints[-1], f"{relative} ENTRYPOINT") != expected_entrypoint:
        fail(f"{relative}: ENTRYPOINT must be {expected_entrypoint!r}")
    users = instruction_values(stage, "USER")
    if not users or users[-1].strip() != "1001":
        fail(f"{relative}: final image must run as USER 1001")
    if "ENV BASH_ENV=/mlflow/mlflow-tests/.bash_env" not in text:
        fail(f"{relative}: BASH_ENV must point at the baked MLFLOW_TEST_SUPPORTED_VERSION file")
    if "uv sync --locked" not in text:
        fail(f"{relative}: dependency install must use 'uv sync --locked'")
    if "print_supported_mlflow_version.py" not in text or "--normalized" not in text:
        fail(f"{relative}: supported version must be derived with --normalized")
    if "MLFLOW_TEST_SUPPORTED_VERSION" not in text:
        fail(f"{relative}: test image must expose MLFLOW_TEST_SUPPORTED_VERSION")

    copies = [parse_copy(arguments) for command, arguments in stage if command == "COPY"]
    copied_sources = {
        normalize_source(source)
        for _flags, sources, _destination in copies
        for source in sources
    }
    required = {
        "mlflow-tests/uv.lock",
        "mlflow-tests/pyproject.toml",
        "mlflow-tests/src",
        ".github/actions/deploy/deploy.py",
        ".github/test-infra",
        ".github/workflows/trace-analytics-prepopulation.yml",
        "config",
        "scripts",
        "mlflow-tests",
    }
    missing = sorted(required - copied_sources)
    if missing:
        fail(f"{relative}: missing required COPY sources: {', '.join(missing)}")
    ok(f"{relative}: tests image entrypoint, assets and version contract match")


def dockerignore_expression(pattern: str) -> re.Pattern[str]:
    pattern = posixpath.normpath(pattern.lstrip("/"))
    pieces = ["^"]
    index = 0
    while index < len(pattern):
        character = pattern[index]
        if character == "*":
            if pattern[index:index + 2] == "**":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    pieces.append("(?:.*/)?")
                    index += 1
                else:
                    pieces.append(".*")
                continue
            pieces.append("[^/]*")
        elif character == "?":
            pieces.append("[^/]")
        elif character == "[":
            end = index + 1
            if end < len(pattern) and pattern[end] in "!^":
                end += 1
            if end < len(pattern) and pattern[end] == "]":
                end += 1
            while end < len(pattern) and pattern[end] != "]":
                end += 1
            if end >= len(pattern):
                pieces.append(r"\[")
            else:
                content = pattern[index + 1:end]
                if content.startswith("!"):
                    content = "^" + content[1:]
                elif content.startswith("^"):
                    content = "\\" + content
                pieces.append(f"[{content}]")
                index = end
        else:
            pieces.append(re.escape(character))
        index += 1
    pieces.append("$")
    return re.compile("".join(pieces))


def dockerignore_included(lines: list[str], path: str) -> tuple[bool, str]:
    candidates = [path]
    parent = path
    while "/" in parent:
        parent = parent.rsplit("/", 1)[0]
        candidates.append(parent)
    included = True
    deciding_rule = "<default>"
    for line in lines:
        negated = line.startswith("!")
        pattern = line[1:] if negated else line
        pattern = posixpath.normpath(pattern.lstrip("/"))
        if pattern in ("", "."):
            continue
        expression = dockerignore_expression(pattern)
        if any(expression.match(candidate) for candidate in candidates):
            included = negated
            deciding_rule = line
    return included, deciding_rule


def effective_dockerignore(target: dict[str, Any]) -> tuple[str | None, list[str]]:
    dockerfile = (ROOT / target["dockerfile"]).resolve()
    specific = dockerfile.with_name(dockerfile.name + ".dockerignore")
    context_path = (ROOT / target["context"]).resolve()
    ignore_path = specific if specific.is_file() else context_path / ".dockerignore"
    if not ignore_path.is_file():
        return None, []
    try:
        relative = ignore_path.resolve().relative_to(ROOT)
    except ValueError:
        fail(f"{target['pipelineRun']}: effective ignore file escapes the repository")
    lines = [
        line.strip()
        for line in read_text(relative.as_posix()).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    return relative.as_posix(), lines


def local_copy_inputs(relative: str, context: str) -> set[str]:
    context_path = (ROOT / context).resolve()
    inputs: set[str] = set()
    for command, arguments in dockerfile_instructions(relative):
        if command not in ("COPY", "ADD"):
            continue
        flags, sources, _destination = parse_copy(arguments)
        if any(flag.startswith("--from") for flag in flags):
            continue
        for source in sources:
            normalized = normalize_source(source)
            if normalized in ("", "."):
                continue
            pattern = str(context_path / normalized)
            matches = (
                glob.glob(pattern, recursive=True)
                if any(character in normalized for character in "*?[")
                else [pattern]
            )
            for match in matches:
                resolved = Path(match).resolve()
                try:
                    path = resolved.relative_to(context_path)
                except ValueError:
                    fail(f"{relative}: COPY input escapes path-context: {source}")
                if path.as_posix() not in ("", "."):
                    inputs.add(path.as_posix())
    return inputs


REQUIRED_DOCKERIGNORE_INPUTS = {
    "operator": {
        "go.mod",
        "go.sum",
        "api/go.mod",
        "api/go.sum",
        "cmd/main.go",
        "internal",
        "charts/mlflow/Chart.yaml",
        "Makefile",
        "config/component_metadata.yaml",
        "scripts/print_supported_mlflow_version.py",
    },
    "tests": {
        "mlflow-tests",
        "mlflow-tests/pyproject.toml",
        "mlflow-tests/uv.lock",
        "mlflow-tests/src",
        "mlflow-tests/images/test-run.sh",
        ".github/actions/deploy/deploy.py",
        ".github/test-infra",
        ".github/workflows/trace-analytics-prepopulation.yml",
        "config/component_metadata.yaml",
        "scripts/print_supported_mlflow_version.py",
    },
}


def assert_dockerignore_contract(targets: dict[str, dict[str, Any]]) -> None:
    for role in sorted(targets):
        target = targets[role]
        ignore_relative, lines = effective_dockerignore(target)
        checked = local_copy_inputs(target["dockerfile"], target["context"])
        checked.update(REQUIRED_DOCKERIGNORE_INPUTS[role])

        missing: list[str] = []
        for path in sorted(checked):
            included, rule = dockerignore_included(lines, path)
            if not included:
                missing.append(f"{path} (excluded by {rule!r})")
        if missing:
            source = ignore_relative or "<no ignore file>"
            fail(
                f"{source} excludes required inputs for {target['pipelineRun']}: "
                + ", ".join(missing)
            )
        label = ignore_relative or "no ignore file"
        ok(f"{target['pipelineRun']}: {label} includes all resolved local COPY inputs")


def go_directive(relative: str) -> tuple[str, str]:
    text = read_text(relative)
    module = re.search(r"(?m)^module\s+(\S+)", text)
    go = re.search(r"(?m)^go\s+(\d+\.\d+(?:\.\d+)?)\s*$", text)
    if not module:
        fail(f"{relative}: missing module directive")
    if not go:
        fail(f"{relative}: missing go directive")
    return module.group(1), go.group(1)


def version_tuple(value: str) -> tuple[int, int, int]:
    parts = [int(part) for part in value.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def go_require_versions(text: str) -> dict[str, str]:
    versions: dict[str, str] = {}
    for block in re.finditer(r"(?ms)^require\s*\((.*?)^\)", text):
        for line in block.group(1).splitlines():
            match = re.match(r"\s*(\S+)\s+(v\S+)", line)
            if match:
                versions[match.group(1)] = match.group(2)
    for match in re.finditer(r"(?m)^require\s+(\S+)\s+(v\S+)", text):
        versions[match.group(1)] = match.group(2)
    return versions


def go_replace_targets(text: str) -> dict[str, str]:
    targets: dict[str, str] = {}
    for block in re.finditer(r"(?ms)^replace\s*\((.*?)^\)", text):
        for line in block.group(1).splitlines():
            match = re.match(r"\s*(\S+)(?:\s+v\S+)?\s+=>\s+(\S+)", line)
            if match:
                targets[match.group(1)] = match.group(2)
    for match in re.finditer(
        r"(?m)^replace\s+(\S+)(?:\s+v\S+)?\s+=>\s+(\S+)\s*$", text
    ):
        targets[match.group(1)] = match.group(2)
    return targets


def assert_modules(operator_dockerfile: str) -> None:
    root_module, root_go = go_directive("go.mod")
    api_module, api_go = go_directive("api/go.mod")
    expected_api_module = f"{root_module}/api"
    if api_module != expected_api_module:
        fail(
            f"api/go.mod: module {api_module!r} must be the root module's API "
            f"submodule {expected_api_module!r}"
        )
    root_go_mod = read_text("go.mod")
    requirements = go_require_versions(root_go_mod)
    if api_module not in requirements:
        fail(f"go.mod: expected a require directive for {api_module!r}")
    replace_targets = go_replace_targets(root_go_mod)
    if replace_targets.get(api_module) != "./api":
        fail(f"go.mod: expected a local replace of {api_module!r} with ./api")
    for relative in ("go.sum", "api/go.sum"):
        if not (ROOT / relative).is_file() or (ROOT / relative).stat().st_size == 0:
            fail(f"{relative}: go.sum must exist and be non-empty")

    builder = builder_go_version(operator_dockerfile)
    builder_tuple = version_tuple(builder)
    for relative, directive in (("go.mod", root_go), ("api/go.mod", api_go)):
        required = version_tuple(directive)
        if builder_tuple[:2] < required[:2]:
            fail(
                f"{operator_dockerfile} builder Go {builder} is older than {relative} go {directive}; "
                "GOTOOLCHAIN=local would fail"
            )
    ok(
        f"Go modules align with builder {builder}: go.mod={root_go}, api/go.mod={api_go}"
    )


def supported_versions() -> tuple[str, str]:
    raw = subprocess.check_output(
        [
            sys.executable,
            "scripts/print_supported_mlflow_version.py",
            "--component-metadata",
            "config/component_metadata.yaml",
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    normalized = subprocess.check_output(
        [
            sys.executable,
            "scripts/print_supported_mlflow_version.py",
            "--component-metadata",
            "config/component_metadata.yaml",
            "--normalized",
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    if not raw or not normalized:
        fail("supported MLflow version resolved to an empty value")
    return raw, normalized


def normalize_version(value: str) -> str:
    match = re.match(r"^[vV]?(\d+)\.(\d+)", value)
    if not match:
        fail(f"cannot normalize version {value!r}")
    return f"{int(match.group(1))}.{int(match.group(2))}"


def assert_supported_versions(
    operator_dockerfile: str, tests_dockerfile: str | None
) -> None:
    raw, normalized = supported_versions()
    raw_normalized = normalize_version(raw)
    if raw_normalized != normalized:
        fail(
            f"supported version helpers disagree: raw={raw!r} normalized={normalized!r}"
        )

    makefile = read_text("Makefile")
    if "print_supported_mlflow_version.py --component-metadata config/component_metadata.yaml" not in makefile:
        fail("Makefile: supported version is not sourced from config/component_metadata.yaml")
    if "SupportedMLflowVersion=" not in makefile:
        fail("Makefile: SupportedMLflowVersion ldflag is missing")

    operator_text = read_text(operator_dockerfile)
    if "make -s print-supported-mlflow-version" not in operator_text:
        fail(f"{operator_dockerfile}: supported version is not injected through make print-supported-mlflow-version")
    if "SupportedMLflowVersion=" not in operator_text:
        fail(f"{operator_dockerfile}: SupportedMLflowVersion ldflag is missing")

    if tests_dockerfile is not None:
        tests_text = read_text(tests_dockerfile)
        if (
            "print_supported_mlflow_version.py" not in tests_text
            or "--normalized" not in tests_text
        ):
            fail("mlflow-tests image: supported version is not derived from component metadata")
        if "MLFLOW_TEST_SUPPORTED_VERSION" not in tests_text:
            fail("mlflow-tests image: MLFLOW_TEST_SUPPORTED_VERSION is not baked into BASH_ENV")

    lock = tomllib.loads(read_text("mlflow-tests/uv.lock"))
    packages = lock.get("package", [])
    mlflow_package = next(
        (package for package in packages if package.get("name") == "mlflow"),
        None,
    )
    if mlflow_package is None:
        fail("mlflow-tests/uv.lock: no mlflow package entry")
    locked_version = str(mlflow_package.get("version", ""))
    if not locked_version:
        fail("mlflow-tests/uv.lock: mlflow package has no version")
    if normalize_version(locked_version) != normalized:
        fail(
            "supported MLflow version drift: component metadata normalizes to "
            f"{normalized}, mlflow-tests/uv.lock pins {locked_version}"
        )

    minor_file = f"test_{normalized.replace('.', '_')}.py"
    for phase in ("pre_upgrade", "post_upgrade"):
        path = ROOT / "mlflow-tests" / "tests" / "upgrade" / phase / minor_file
        if not path.is_file():
            fail(
                f"supported MLflow version drift: missing {phase}/{minor_file} "
                f"for component metadata {raw}"
            )

    ok(
        f"supported MLflow version aligns across metadata ({raw}), Makefile, "
        f"Dockerfiles, uv.lock ({locked_version}) and upgrade tests"
    )


def assert_servicemonitor_contract() -> None:
    controller = read_text("internal/controller/mlflowoperator_controller.go")
    match = re.search(
        r"func\s+schemeHTTPS\(\)\s+\*monitoringv1\.Scheme\s*\{(?P<body>.*?)\n\}",
        controller,
        re.DOTALL,
    )
    if not match:
        fail("internal/controller/mlflowoperator_controller.go: schemeHTTPS() was not found")
    body = match.group("body")
    if 'monitoringv1.Scheme("https")' not in body:
        fail('operator self-metrics ServiceMonitor must use monitoringv1.Scheme("https")')
    if "SchemeHTTPS" in body:
        fail("operator self-metrics ServiceMonitor regressed to uppercase monitoringv1.SchemeHTTPS")

    for constant in (
        "mlflow-operator-controller-manager-metrics-monitor",
        "mlflow-operator-controller-manager-metrics-service",
    ):
        if constant not in controller:
            fail(f"operator metrics contract changed: missing {constant}")

    chart_monitors = []
    for path in sorted((ROOT / "charts").rglob("*.yaml")):
        resolved = path.resolve()
        if not resolved.is_relative_to(ROOT):
            fail(f"chart file escapes the repository: {path}")
        text = resolved.read_text(encoding="utf-8")
        if "kind: ServiceMonitor" not in text:
            continue
        chart_monitors.append(path)
        if not re.search(r"(?m)^\s*scheme:\s*https\s*$", text):
            fail(f"{path.relative_to(ROOT)}: ServiceMonitor scheme must be lowercase https")
        if re.search(r"(?m)^\s*scheme:\s*HTTPS\s*$", text):
            fail(f"{path.relative_to(ROOT)}: ServiceMonitor scheme must not be uppercase HTTPS")
        if not re.search(r"(?m)^\s*(?:-\s*)?path:\s*/metrics\s*$", text):
            fail(f"{path.relative_to(ROOT)}: ServiceMonitor path must be /metrics")
    if not chart_monitors:
        fail("charts/: no ServiceMonitor template found")

    crd_relative = "test/crd/monitoring.coreos.com_servicemonitors.yaml"
    crd = load_yaml(crd_relative)
    try:
        versions = crd["spec"]["versions"]
        schema = next(
            version["schema"]["openAPIV3Schema"]
            for version in versions
            if version.get("name") == "v1"
        )
        endpoint_items = schema["properties"]["spec"]["properties"]["endpoints"]["items"]
        scheme_enum = endpoint_items["properties"]["scheme"]["enum"]
    except (KeyError, StopIteration, TypeError) as exc:
        fail(f"{crd_relative}: cannot locate the ServiceMonitor endpoint scheme schema: {exc}")
    if scheme_enum != ["http", "https"]:
        fail(
            f"{crd_relative}: scheme enum must be exactly ['http', 'https'] so the "
            f"fixture reproduces the Prometheus rejection of uppercase values; got {scheme_enum!r}"
        )

    prometheus_version = re.search(
        r"^\s*github\.com/prometheus-operator/prometheus-operator/pkg/apis/monitoring\s+v([0-9.]+)$",
        read_text("go.mod"),
        re.MULTILINE,
    )
    fixture_version = str(crd.get("metadata", {}).get("annotations", {}).get("operator.prometheus.io/version", ""))
    if not prometheus_version or not fixture_version:
        fail("cannot compare the ServiceMonitor CRD fixture version with go.mod")
    if prometheus_version.group(1) != fixture_version:
        fail(
            "ServiceMonitor CRD fixture drift: go.mod uses prometheus-operator "
            f"v{prometheus_version.group(1)}, fixture declares {fixture_version}"
        )

    ok(
        "ServiceMonitor contract is lowercase https with /metrics in Go and chart; "
        "the fixture rejects uppercase"
    )


def workflow_triggers(relative: str) -> dict[str, Any]:
    document = load_yaml(relative)
    triggers = document.get("on") or document.get(True) or {}
    if not isinstance(triggers, dict):
        fail(f"{relative}: unsupported workflow trigger definition")
    return triggers


def assert_generator_delegation() -> None:
    codegen_relative = ".github/workflows/verify-codegen.yml"
    codegen = read_text(codegen_relative)
    if "pull_request" not in workflow_triggers(codegen_relative):
        fail(f"{codegen_relative}: generated-code drift handling no longer runs on pull_request")
    for command in ("make manifests", "make generate"):
        if not re.search(rf"(?m)^\s*run:\s*{re.escape(command)}\s*$", codegen):
            fail(
                "generated-code drift handling is no longer delegated to "
                f"{codegen_relative}: missing a run step for {command!r}"
            )
    if not re.search(r"(?m)^\s*git diff --exit-code\b", codegen):
        fail(f"{codegen_relative}: generated-code drift no longer fails on a diff")
    kustomize_relative = ".github/workflows/verify-kustomize.yml"
    kustomize = read_text(kustomize_relative)
    kustomize_triggers = workflow_triggers(kustomize_relative)
    if "pull_request" not in kustomize_triggers:
        fail(f"{kustomize_relative}: manifest drift handling no longer runs on pull_request")
    pull_request = kustomize_triggers.get("pull_request") or {}
    expected_paths = {".github/**", "config/**", "charts/**", "Makefile"}
    actual_paths = pull_request.get("paths") if isinstance(pull_request, dict) else None
    if not isinstance(actual_paths, list) or set(actual_paths) != expected_paths:
        fail(
            f"{kustomize_relative}: pull_request paths must remain "
            f"{sorted(expected_paths)}; got {actual_paths!r}"
        )
    if not re.search(r"(?m)^\s*run:\s*make verify-manifests\s*$", kustomize):
        fail(
            "manifest build drift handling is no longer delegated to "
            f"{kustomize_relative}: missing a run step for 'make verify-manifests'"
        )
    makefile = read_text("Makefile")
    for target in ("manifests:", "generate:", "verify-manifests:"):
        if target not in makefile:
            fail(f"Makefile: generator target {target} is missing")
    ok(
        "generated-code/manifest drift remains owned by verify-codegen.yml and "
        "verify-kustomize.yml; the simulator asserts that delegation instead of re-running them"
    )


def valid_mlflow_image_var(value: Any) -> bool:
    return isinstance(value, str) and MLFLOW_IMAGE_VAR_PATTERN.fullmatch(value) is not None


def assert_runtime_contract() -> None:
    deploy = read_text(".github/actions/deploy/deploy.py")
    for flag in ("--skip-mlflow-cr", "--mlflow-operator-image", "--namespace"):
        if flag not in deploy:
            fail(f".github/actions/deploy/deploy.py: missing {flag}")
    workflow = load_yaml(WORKFLOW_PATH)
    workflow_environment = workflow.get("env") or {}
    mlflow_image = workflow_environment.get("MLFLOW_IMAGE")
    if not valid_mlflow_image_var(mlflow_image):
        fail(
            f"{WORKFLOW_PATH}: MLFLOW_IMAGE must be the repository variable "
            "expression `${{ vars.MLFLOW_IMAGE || '<image>@sha256:<digest>' }}` "
            f"with a digest-pinned fallback, got {mlflow_image!r}"
        )
    for job_name, job in (workflow.get("jobs") or {}).items():
        if isinstance(job, dict) and "MLFLOW_IMAGE" in (job.get("env") or {}):
            fail(
                f"{WORKFLOW_PATH}: job {job_name!r} must not override the shared "
                "MLFLOW_IMAGE repository variable"
            )
    manager = read_text("config/manager/manager.yaml")
    if "ENABLE_MLFLOW_OPERATOR_MODULE_CONTROLLER" not in manager:
        fail("config/manager/manager.yaml: module controller toggle is missing")
    if not re.search(
        r"name:\s*ENABLE_MLFLOW_OPERATOR_MODULE_CONTROLLER\s*\n\s*value:\s*\"false\"",
        manager,
    ):
        fail("config/manager/manager.yaml: module controller must stay disabled by default")
    for relative in (
        "config/samples/mlflow_v1_mlflow_minimal.yaml",
        "test/crd/monitoring.coreos.com_servicemonitors.yaml",
        "test/crd/httproutes.gateway.networking.k8s.io.yaml",
        "mlflow-tests/images/test-run.sh",
    ):
        if not (ROOT / relative).is_file():
            fail(f"runtime contract input is missing: {relative}")
    ok("Kind integration inputs exist and the module controller default stays off")


def assert_tekton_contracts() -> None:
    targets = resolve_targets()
    print("Resolved Konflux PR targets:")
    for role in sorted(targets):
        target = targets[role]
        info(
            f"{role}: image={target['image']} dockerfile={target['dockerfile']} "
            f"context={target['context']} hermetic={target['hermetic']} "
            f"platforms={','.join(target['platforms'])}"
        )
        if docker_platform(target["platforms"]) != "linux/amd64":
            fail(
                f"{role}: build-platforms={target['platforms']!r}; the simulator "
                "requires an amd64 platform to build the candidate locally"
            )
    ok(
        f"Tekton resolves {len(targets)} target(s) with an amd64 platform, "
        "existing Dockerfiles and build contexts; the offline preflight covers "
        "both hermetic and non-hermetic modes"
    )


def run_static() -> None:
    print("=== Konflux static build contracts ===")
    targets = resolve_targets()
    assert_tekton_contracts()
    for role in sorted(targets):
        assert_copy_sources(targets[role]["dockerfile"], targets[role]["context"])
    assert_dockerignore_contract(targets)
    assert_operator_dockerfile(targets["operator"]["dockerfile"])
    tests_dockerfile = targets.get("tests", {}).get("dockerfile")
    if tests_dockerfile is not None:
        assert_tests_dockerfile(tests_dockerfile)
    assert_modules(targets["operator"]["dockerfile"])
    assert_supported_versions(targets["operator"]["dockerfile"], tests_dockerfile)
    assert_servicemonitor_contract()
    assert_generator_delegation()
    assert_runtime_contract()
    print("✅ All static build contracts passed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("targets", "target-env", "go-version", "branch-coverage", "static"),
    )
    parser.add_argument("role", nargs="?")
    parser.add_argument("--base-ref")
    parser.add_argument("--source-sha", help="expand output-image tags in targets JSON")
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()

    if args.command == "targets":
        targets = resolve_targets(base_ref=args.base_ref)
        if args.source_sha is not None:
            if not SOURCE_SHA_PATTERN.fullmatch(args.source_sha):
                parser.error("--source-sha must be a full 40-character source SHA")
            for target in targets.values():
                target["image"] = expand_output_image(target["image"], args.source_sha)
        print(json.dumps(targets, indent=2, sort_keys=True))
    elif args.command == "target-env":
        if not args.role:
            fail("target-env requires a role (operator or tests)")
        emit_target_env(args.role)
    elif args.command == "go-version":
        print(builder_go_version())
    elif args.command == "branch-coverage":
        if not args.base_ref:
            fail("branch-coverage requires --base-ref")
        covered, reason = branch_coverage(args.base_ref, args.root)
        print(f"skip={'false' if covered else 'true'}")
        print(f"reason={reason}")
    elif args.command == "static":
        run_static()


if __name__ == "__main__":
    main()
