"""Configuration, project auto-detection, and generic coding prompt preambles."""
from __future__ import annotations

import dataclasses
import os
import pathlib
import shutil
import sys
import tomllib
from typing import Any

# Default usage polling & quota guard thresholds
USAGE_POLL_SECONDS = 60.0
GOOGLE_AI_WARN_FRACTION = 0.20
GOOGLE_AI_GUARD_FRACTION = 0.10
OPENROUTER_WARN_USD = 2.00
OPENROUTER_GUARD_USD = 0.50

# Default model presets (omp omits --model when blank so it uses the user's configured default)
DEFAULT_AGY_MODELS: list[tuple[str, str]] = [
    ("gemini-4-neon-high", "Gemini Neon (High)"),
    ("gemini-4-neon-xhigh", "Gemini Neon (XHigh)"),
    ("gemini-4-neon-medium", "Gemini Neon (Medium)"),
    ("gemini-4-carbon-high", "Gemini Carbon (High)"),
    ("gemini-helium-high", "Gemini Helium (High)"),
    ("gemini-helium-medium", "Gemini Helium (Medium)"),
    ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
]

DEFAULT_OMP_MODELS: list[tuple[str, str]] = [
    ("", "OMP Default (configured model)"),
    ("deepseek", "DeepSeek (fuzzy)"),
]

EFFORT_LEVELS = ["", "low", "medium", "high", "xhigh"]

# Common project instruction/documentation files auto-discovered if not explicitly configured
COMMON_CONTEXT_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    "CONTRACTS.md",
    "ARCHITECTURE.md",
    "CONTRIBUTING.md",
    "README.md",
)

CONFIG_FILENAMES = (".orchestrator.toml", "orchestrator.toml")


def resolve_python() -> str:
    """Return the active Python interpreter path."""
    if sys.executable:
        return sys.executable
    return shutil.which("python3") or shutil.which("python") or "python3"


def resolve_binary(name: str) -> str:
    """Locate an external CLI binary (e.g., `agy`, `omp`) across Linux, macOS, and Windows."""
    found = shutil.which(name)
    if found:
        return found

    home = pathlib.Path.home()
    candidates = [
        home / ".local" / "bin" / name,
        home / ".bun" / "bin" / name,
        home / "bin" / name,
        home / "AppData" / "Local" / name / "bin" / f"{name}.exe",
        home / "AppData" / "Local" / name / f"{name}.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return name


def detect_context_files(repo_root: pathlib.Path) -> list[str]:
    """Return existing top-level documentation/instruction files in `repo_root`."""
    found: list[str] = []
    for name in COMMON_CONTEXT_FILES:
        if (repo_root / name).is_file():
            found.append(name)
    return found


def detect_test_cmd(repo_root: pathlib.Path) -> str:
    """Best-effort default test command detection for common language ecosystems."""
    if (repo_root / "pyproject.toml").is_file() or (repo_root / "pytest.ini").is_file():
        if shutil.which("pytest"):
            return "pytest"
        if (repo_root / "tests").is_dir():
            return f"{resolve_python()} -m unittest discover -s tests -p 'test_*.py'"
    if (repo_root / "tests").is_dir():
        return f"{resolve_python()} -m unittest discover -s tests -p 'test_*.py'"
    if (repo_root / "package.json").is_file():
        return "npm test"
    if (repo_root / "Cargo.toml").is_file():
        return "cargo test"
    if (repo_root / "go.mod").is_file():
        return "go test ./..."
    return f"{resolve_python()} -m unittest discover -s tests -p 'test_*.py'"


@dataclasses.dataclass
class HarnessConfig:
    """Runtime configuration for orchestrating coding tasks in a target repository."""

    repo_root: pathlib.Path
    project_name: str = ""
    state_dir: pathlib.Path | None = None
    test_cmd: str = ""
    context_files: list[str] = dataclasses.field(default_factory=list)
    reference_dirs: list[pathlib.Path] = dataclasses.field(default_factory=list)
    rules: list[str] = dataclasses.field(default_factory=list)
    forbidden_patterns: list[dict[str, str]] = dataclasses.field(default_factory=list)
    ignored_paths: list[str] = dataclasses.field(default_factory=list)
    git_user_name: str = ""
    git_user_email: str = ""
    usage_poll_seconds: float = USAGE_POLL_SECONDS
    google_ai_warn_fraction: float = GOOGLE_AI_WARN_FRACTION
    google_ai_guard_fraction: float = GOOGLE_AI_GUARD_FRACTION
    openrouter_warn_usd: float = OPENROUTER_WARN_USD
    openrouter_guard_usd: float = OPENROUTER_GUARD_USD

    def __post_init__(self) -> None:
        self.repo_root = pathlib.Path(self.repo_root).resolve()
        if not self.project_name:
            self.project_name = self.repo_root.name
        if self.state_dir is None:
            env_state = os.environ.get("ORCH_STATE_DIR", "").strip()
            if env_state:
                self.state_dir = pathlib.Path(env_state).expanduser().resolve()
            else:
                self.state_dir = self.repo_root / ".orchestrator"
        else:
            self.state_dir = pathlib.Path(self.state_dir).expanduser().resolve()
        if not self.test_cmd:
            self.test_cmd = detect_test_cmd(self.repo_root)

    @property
    def db_path(self) -> pathlib.Path:
        assert self.state_dir is not None
        return self.state_dir / "state.db"

    @property
    def omp_sessions_dir(self) -> pathlib.Path:
        assert self.state_dir is not None
        return self.state_dir / "omp_sessions"

    @property
    def run_logs_dir(self) -> pathlib.Path:
        assert self.state_dir is not None
        return self.state_dir / "runs"

    @property
    def existing_reference_dirs(self) -> list[pathlib.Path]:
        return [d for d in self.reference_dirs if d.exists()]


def load_config(repo_root: pathlib.Path | str | None = None) -> HarnessConfig:
    """Load `.orchestrator.toml` / `orchestrator.toml` from `repo_root` (or defaults)."""
    root = pathlib.Path(repo_root or os.environ.get("ORCH_REPO_ROOT") or pathlib.Path.cwd()).resolve()
    raw: dict[str, Any] = {}
    for fname in CONFIG_FILENAMES:
        cfg_file = root / fname
        if cfg_file.is_file():
            with cfg_file.open("rb") as f:
                raw = tomllib.load(f)
            break

    project = raw.get("project") if isinstance(raw.get("project"), dict) else {}
    git_cfg = raw.get("git") if isinstance(raw.get("git"), dict) else {}
    usage_cfg = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    policy_cfg = raw.get("policy") if isinstance(raw.get("policy"), dict) else {}

    def _resolve_dir(val: str) -> pathlib.Path:
        p = pathlib.Path(val).expanduser()
        return p.resolve() if p.is_absolute() else (root / p).resolve()

    ref_dirs = [_resolve_dir(str(d)) for d in (project.get("reference_dirs") or []) if str(d).strip()]
    state_dir_raw = str(project.get("state_dir") or "").strip()
    state_dir = _resolve_dir(state_dir_raw) if state_dir_raw else None

    ctx_files = [str(f).strip() for f in (project.get("context_files") or []) if str(f).strip()]
    if not ctx_files:
        ctx_files = detect_context_files(root)

    rules = [str(r).strip() for r in (project.get("rules") or []) if str(r).strip()]
    ignored = [str(p).strip() for p in (project.get("ignored_paths") or []) if str(p).strip()]

    forbidden_raw = policy_cfg.get("forbidden_patterns") or []
    forbidden: list[dict[str, str]] = []
    for item in forbidden_raw:
        if isinstance(item, dict) and item.get("pattern"):
            forbidden.append(
                {
                    "pattern": str(item["pattern"]),
                    "reason": str(item.get("reason") or "matches forbidden pattern"),
                    "path_prefix": str(item.get("path_prefix") or ""),
                }
            )

    return HarnessConfig(
        repo_root=root,
        project_name=str(project.get("name") or root.name),
        state_dir=state_dir,
        test_cmd=str(project.get("test_cmd") or "").strip(),
        context_files=ctx_files,
        reference_dirs=ref_dirs,
        rules=rules,
        forbidden_patterns=forbidden,
        ignored_paths=ignored,
        git_user_name=str(git_cfg.get("user_name") or "").strip(),
        git_user_email=str(git_cfg.get("user_email") or "").strip(),
        usage_poll_seconds=float(usage_cfg.get("poll_seconds") or USAGE_POLL_SECONDS),
        google_ai_warn_fraction=float(usage_cfg.get("google_ai_warn_fraction") or GOOGLE_AI_WARN_FRACTION),
        google_ai_guard_fraction=float(usage_cfg.get("google_ai_guard_fraction") or GOOGLE_AI_GUARD_FRACTION),
        openrouter_warn_usd=float(usage_cfg.get("openrouter_warn_usd") or OPENROUTER_WARN_USD),
        openrouter_guard_usd=float(usage_cfg.get("openrouter_guard_usd") or OPENROUTER_GUARD_USD),
    )


def ensure_state_dirs(cfg: HarnessConfig | None = None) -> HarnessConfig:
    """Create the harness state, session, and run log directories if missing."""
    eff = cfg or load_config()
    assert eff.state_dir is not None
    eff.state_dir.mkdir(parents=True, exist_ok=True)
    eff.omp_sessions_dir.mkdir(parents=True, exist_ok=True)
    eff.run_logs_dir.mkdir(parents=True, exist_ok=True)
    return eff


def project_ground_rules(cfg: HarnessConfig) -> str:
    """Shared engineering ground rules injected into orchestrator, workers, and blind reviewers."""
    lines = [
        f"=== REPOSITORY GROUND RULES ({cfg.project_name}) ===",
        f"- Repo root: {cfg.repo_root}",
    ]
    if cfg.context_files:
        lines.append(
            "- Read these project files first when planning or reviewing: "
            + ", ".join(cfg.context_files)
        )
    if cfg.existing_reference_dirs:
        refs = ", ".join(str(d) for d in cfg.existing_reference_dirs)
        lines.append(f"- Read-only reference directories (NEVER modify): {refs}")
    lines.extend(
        [
            "- Keep changes minimal, cohesive, well-structured, and easy to maintain; "
            "avoid unnecessary abstractions or new dependencies unless justified.",
            "- Edit discipline: modify ONLY declared owned files for your task; "
            "use focused edits and avoid touching unrelated code.",
            f"- Default verification command: `{cfg.test_cmd}`",
            "- Git discipline: NEVER run `git add -A`. NEVER push. "
            "Do NOT commit unless explicitly instructed (the harness handles safe slice commits).",
        ]
    )
    for rule in cfg.rules:
        lines.append(f"- Project rule: {rule}")
    return "\n".join(lines) + "\n"


def orchestrator_system_prompt(ctl_url: str, engine: str, cfg: HarnessConfig) -> str:
    """System instructions for the conducting orchestrator (`agy` or `omp`)."""
    py = resolve_python()
    return (
        f"You are the Coding Orchestrator for `{cfg.project_name}` running on `{engine}`.\n"
        "Your job is to collaborate with the user to plan, decompose, and oversee software "
        "engineering work in this repository.\n\n"
        + project_ground_rules(cfg)
        + "\n=== ORCHESTRATOR WORKFLOW & TOOLS ===\n"
        "Instead of performing large multi-file edits yourself, decompose work into crisp, "
        "non-overlapping Tasks on the Task Board using the local harness CLI (`orchctl`).\n"
        "Every task you create lands in READY state so the user can review your runner suggestion "
        "and launch it. After Stage 1 (Worker) finishes, Stage 2 automatically spawns a BLIND "
        "REVIEWER agent with ZERO worker context to audit the diff and run verification tests.\n\n"
        "Runner suggestion heuristics:\n"
        "- Suggest `omp` (fast & low cost via OpenRouter / configured default model) for "
        "well-scoped single-module changes, refactors, helper extractions, unit tests, "
        "documentation updates, and focused bug fixes.\n"
        "- Suggest `agy` (Antigravity / Google AI Plan — deeper frontier reasoning) for complex "
        "cross-module architecture, tricky root-cause debugging, concurrency/systems work, "
        "security-sensitive code, or high-risk verification.\n"
        "- Check live Google AI & OpenRouter usage with `orchctl usage` before recommending.\n\n"
        f"Control CLI (ORCH_CTL_URL={ctl_url} is already exported in your environment):\n"
        f'  "{py}" -m orchestrator.ctl usage\n'
        f'  "{py}" -m orchestrator.ctl tasks\n'
        f'  "{py}" -m orchestrator.ctl locks\n'
        f'  "{py}" -m orchestrator.ctl task-create --title "..." --desc "..." '
        '--criteria "..." --files "src/a.py,tests/test_a.py" --suggest omp --reason "..." '
        f'--verify "{cfg.test_cmd}"\n'
        f'  "{py}" -m orchestrator.ctl task-show <id>\n'
        f'  "{py}" -m orchestrator.ctl task-status <id> ready|ready_for_review|review_passed|needs_fix|done|failed|cancelled\n\n'
        "Always check `locks` before proposing overlapping `owned_files`. Keep answers concise and actionable.\n"
    )


def render_starter_config(repo_root: pathlib.Path) -> str:
    """Generate a documented starter `.orchestrator.toml` for any coding repository."""
    name = repo_root.name
    test_cmd = detect_test_cmd(repo_root)
    ctx = detect_context_files(repo_root)
    ctx_toml = ", ".join(f'"{f}"' for f in ctx)
    return (
        "# Orchestrator harness project configuration (.orchestrator.toml)\n"
        "[project]\n"
        f'name = "{name}"\n'
        f'test_cmd = "{test_cmd}"\n'
        f"context_files = [{ctx_toml}]\n"
        "# reference_dirs = [\"../shared-docs\"]\n"
        "# state_dir = \".orchestrator\"\n"
        "# ignored_paths = [\"generated/\"]\n"
        "rules = [\n"
        '  "Write or update unit tests for every behavioral change.",\n'
        '  "Prefer simple, readable functions over speculative abstractions.",\n'
        "]\n\n"
        "[git]\n"
        "# Optional commit identity override (blank uses repo/global git config)\n"
        'user_name = ""\n'
        'user_email = ""\n\n'
        "[usage]\n"
        "poll_seconds = 60.0\n"
        "google_ai_warn_fraction = 0.20\n"
        "google_ai_guard_fraction = 0.10\n"
        "openrouter_warn_usd = 2.00\n"
        "openrouter_guard_usd = 0.50\n\n"
        "[policy]\n"
        "# Optional regex guardrails checked mechanically against added diff lines:\n"
        "# [[policy.forbidden_patterns]]\n"
        '# pattern = "\\\\bbreakpoint\\\\s*\\\\("\n'
        '# reason = "Leftover debugger breakpoint()"\n'
        '# path_prefix = "src/"\n'
    )


def env_with_orch(ctl_url: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["PI_NO_PTY"] = "1"
    env["PI_NO_TITLE"] = "1"
    if ctl_url:
        env["ORCH_CTL_URL"] = ctl_url
    return env
