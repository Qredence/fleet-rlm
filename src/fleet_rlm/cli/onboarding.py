"""`fleet-rlm init`: a branded, step-by-step setup that saves ./.env and checks each service.

Each step asks for its fields, saves them, then checks its service with an animated progress
line. A failed check offers to retry, edit the step, or continue. Rerunning init on an existing
./.env opens a summary from which any step can be edited.
"""

import asyncio
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, get_args

from dotenv import dotenv_values, set_key, unset_key
from pydantic import AfterValidator, SecretStr, TypeAdapter
from rich_toolkit import RichToolkit, RichToolkitTheme
from rich_toolkit.menu import Option
from rich_toolkit.styles import TaggedStyle

from fleet_rlm.config import Settings, normalize_neon_ai_gateway_base_url
from fleet_rlm.llm import catalog

ENV_FILE = Path(".env")
ACCENT = "#3B82F6"
THEME = {
    "tag.title": f"bold #ffffff on {ACCENT}",
    "tag": f"bold {ACCENT}",
    "placeholder": "grey58",
    "text": "default",
    "selected": f"bold {ACCENT}",
    "result": "grey66",
    "progress": f"on {ACCENT}",
    "error": "red",
    "cancelled": "grey50 italic",
}
# Settings fields typed SecretStr, so drafts match what Settings() would build.
SECRET_FIELDS = {
    name
    for name, field in Settings.model_fields.items()
    if field.annotation is SecretStr or SecretStr in get_args(field.annotation)
}
POSTGRES_URL = TypeAdapter(Annotated[str, AfterValidator(Settings.use_psycopg)])
NEON_GATEWAY_URL = TypeAdapter(Annotated[str, AfterValidator(normalize_neon_ai_gateway_base_url)])

type Values = dict[str, str]
type EnvUpdate = Mapping[str, str | None]
type Check = tuple[str, Callable[[], object]]


def choices(*pairs: tuple[str, str]) -> list[Option[str]]:
    """Menu options from (label, value) pairs."""
    return [Option(name=name, value=value) for name, value in pairs]


def toolkit() -> RichToolkit:
    return RichToolkit(theme=RichToolkitTheme(style=TaggedStyle(tag_width=14), theme=THEME))


def read_env() -> Values:
    return {k: v for k, v in dotenv_values(ENV_FILE).items() if v} if ENV_FILE.exists() else {}


def write_env(values: EnvUpdate) -> None:
    """Set values in ./.env, removing keys mapped to None, with owner-only permissions."""
    ENV_FILE.touch(mode=0o600)
    ENV_FILE.chmod(0o600)
    for key, value in values.items():
        if value is None:
            unset_key(ENV_FILE, key)
        else:
            set_key(ENV_FILE, key, value, quote_mode="always")


_EXACT_ENV_FIELDS = {
    "NEON_AI_GATEWAY_BASE_URL": "neon_ai_gateway_base_url",
    "NEON_AI_GATEWAY_TOKEN": "neon_ai_gateway_token",
    "TAVILY_API_KEY": "tavily_api_key",
}
_GATEWAY_SUFFIXES = ("BASE_URL", "TOKEN")


def _gateway_value(values: Mapping[str, str], suffix: str) -> str:
    return values.get(f"FLEET_NEON_AI_GATEWAY_{suffix}") or values.get(
        f"NEON_AI_GATEWAY_{suffix}", ""
    )


def _default_gateway_model(raw: str, *, saved: str | None, direct_prefixes: Collection[str]) -> str:
    if not raw or saved == "neon_ai_gateway":
        return raw
    prefix, sep, rest = raw.partition("/")
    if sep and rest and prefix in direct_prefixes:
        return rest
    return raw


def _direct_decision_model_reset(values: Mapping[str, str]) -> dict[str, str]:
    from fleet_rlm.llm.resolution import is_valid_decision_model_name

    saved_decision = values.get("FLEET_DECISION_MODEL", "").strip()
    if saved_decision and not (
        saved_decision.startswith("typesafe:") and is_valid_decision_model_name(saved_decision)
    ):
        return {"FLEET_DECISION_MODEL": "typesafe:jev-latest"}
    return {}


def draft(values: Values) -> Settings:
    """Settings from the answers so far, without requiring the steps not yet completed."""
    fields: dict[str, Any] = {}
    for key, value in values.items():
        if key in {f"NEON_AI_GATEWAY_{s}" for s in _GATEWAY_SUFFIXES} and values.get(
            f"FLEET_{key}"
        ):
            continue
        name = _EXACT_ENV_FIELDS.get(key) or key.removeprefix("FLEET_").lower()
        if name in Settings.model_fields:
            fields[name] = SecretStr(value) if name in SECRET_FIELDS else value
    return Settings.model_construct(**fields)


def _field(
    tk: RichToolkit,
    label: str,
    current: str = "",
    *,
    secret: bool = False,
    required: bool = True,
    default: str = "",
    placeholder: str = "",
    validator: TypeAdapter | None = None,
) -> str:
    if secret and current:
        placeholder = "saved · press Enter to keep"
    elif not required and not current:
        placeholder = placeholder or "optional · press Enter to skip"
    answer = tk.input(
        label,
        default=current or default,
        placeholder=placeholder,
        password=secret,
        required=required,
        validator=validator,
    )
    return answer.strip()


# Service checks. Each raises on failure; the message is shown next to the step.


def _check_postgres(settings: Settings) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    engine = create_engine(Settings.use_psycopg(settings.database_direct_url), poolclass=NullPool)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    finally:
        engine.dispose()


def _check_storage(settings: Settings) -> None:
    from fleet_rlm.storage import ObjectStorage

    storage = ObjectStorage(settings)
    try:
        storage.check_bucket()
    finally:
        storage.close()


async def _check_daytona(settings: Settings) -> None:
    from fleet_rlm.sandbox.daytona import make_daytona_client

    async with make_daytona_client(settings) as daytona:
        info = await daytona.v2.current_api_key()
        if info.project_permissions and "write:sandboxes" not in info.project_permissions:
            raise PermissionError("Daytona API key is missing required write:sandboxes permission")


def _check_typesafe(api_key: str) -> None:

    asyncio.run(catalog.list_models("typesafe", None, api_key))


def _check_llm(settings: Settings) -> None:
    from fleet_rlm.llm.resolution import settings_lm

    settings_lm(settings, settings.llm_model)("Reply with OK.")


# Steps.


def _ask_data(tk: RichToolkit, values: Values) -> Values:
    def ask(key: str, label: str, **options: Any) -> tuple[str, str]:
        return key, _field(tk, label, values.get(key, ""), **options)

    return dict(
        (
            ask("FLEET_DATABASE_URL", "Postgres pooled URL", secret=True, validator=POSTGRES_URL),
            ask(
                "FLEET_DATABASE_DIRECT_URL",
                "Postgres direct URL (used for migrations)",
                secret=True,
                validator=POSTGRES_URL,
            ),
            ask(
                "FLEET_S3_ENDPOINT_URL",
                "Object storage endpoint",
                placeholder="https://<branch>.storage.<region>.neon.tech",
            ),
            ask("FLEET_S3_BUCKET", "Bucket", default="fleet-workspaces"),
            ask("FLEET_S3_REGION", "Region", default="eu-central-1"),
            ask("FLEET_S3_ACCESS_KEY_ID", "Access key ID", secret=True),
            ask("FLEET_S3_SECRET_ACCESS_KEY", "Secret access key", secret=True),
        )
    )


def _data_checks(tk: RichToolkit, values: Values) -> list[Check]:
    settings = draft(values)
    return [
        ("Postgres", lambda: _check_postgres(settings)),
        ("Object storage", lambda: _check_storage(settings)),
    ]


def _ask_sandbox(tk: RichToolkit, values: Values) -> Values:
    key = _field(tk, "Daytona API key", values.get("FLEET_DAYTONA_API_KEY", ""), secret=True)
    return {"FLEET_DAYTONA_API_KEY": key}


def _sandbox_checks(tk: RichToolkit, values: Values) -> list[Check]:
    settings = draft(values)
    return [("Daytona", lambda: asyncio.run(_check_daytona(settings)))]


def _check_neon_gateway(base_url: str, token: str) -> None:

    asyncio.run(catalog.list_models("neon_ai_gateway", base_url, token))


def _ask_neon_gateway_model(
    tk: RichToolkit,
    values: Values,
    *,
    saved: str | None = None,
    direct_prefixes: Collection[str] = (),
) -> dict[str, str | None]:
    base_url = normalize_neon_ai_gateway_base_url(
        _field(
            tk,
            "Neon AI Gateway base URL",
            _gateway_value(values, "BASE_URL"),
            placeholder="https://<branch-id>-api.ai.<region>.aws.neon.tech",
            validator=NEON_GATEWAY_URL,
        )
    )
    token = _field(
        tk,
        "Neon AI Gateway token",
        _gateway_value(values, "TOKEN"),
        secret=True,
    )
    model = _field(
        tk,
        "Model",
        _default_gateway_model(
            values.get("FLEET_LLM_MODEL", ""), saved=saved, direct_prefixes=direct_prefixes
        ),
        placeholder="e.g. claude-sonnet-4-6 or gpt-5-mini",
    )
    sub_model = _field(
        tk,
        "Sub-model for delegated work",
        _default_gateway_model(
            values.get("FLEET_SUB_LLM_MODEL", ""), saved=saved, direct_prefixes=direct_prefixes
        ),
        default=model,
    )
    decision_model = _field(
        tk,
        "Decision model (optional TypeSafe Jev on gateway)",
        values.get("FLEET_DECISION_MODEL", ""),
        default="typesafe:jev-latest",
        required=False,
    )
    return {
        "NEON_AI_GATEWAY_BASE_URL": base_url,
        "NEON_AI_GATEWAY_TOKEN": token,
        "FLEET_NEON_AI_GATEWAY_BASE_URL": None,
        "FLEET_NEON_AI_GATEWAY_TOKEN": None,
        "FLEET_LLM_MODEL": model,
        "FLEET_SUB_LLM_MODEL": sub_model,
        "FLEET_DECISION_MODEL": decision_model or "typesafe:jev-latest",
        "FLEET_LLM_API_KEY": "",
        "FLEET_LLM_BASE_URL": "",
        "TYPESAFE_API_KEY": "",
    }


def _detect_saved_dialect(values: Mapping[str, str], specs: Mapping[str, Any]) -> str | None:
    if (
        _gateway_value(values, "BASE_URL")
        and not values.get("FLEET_LLM_API_KEY")
        and not values.get("FLEET_LLM_BASE_URL")
    ):
        return "neon_ai_gateway"
    prefix = values.get("FLEET_LLM_MODEL", "").partition("/")[0]
    saved = next((d for d, spec in specs.items() if spec.dspy_prefix == prefix), None)
    if saved == "openai" and values.get("FLEET_LLM_BASE_URL"):
        return "openai_compatible"
    return saved


def _ask_model(tk: RichToolkit, values: Values) -> dict[str, str | None]:
    from fleet_rlm.llm.factory import PROVIDER_DIALECTS

    specs = {str(d): spec for d, spec in PROVIDER_DIALECTS.items() if d != "typesafe"}
    saved = _detect_saved_dialect(values, specs)
    direct_prefixes = {spec.dspy_prefix for spec in specs.values() if spec.dspy_prefix}
    saved_model = values.get("FLEET_LLM_MODEL", "").partition("/")[2]
    dialect = tk.ask(
        "Which provider serves your models?",
        options=choices(*((spec.label, d) for d, spec in specs.items())),
        allow_filtering=True,
        default=saved,
    )
    if dialect == "neon_ai_gateway":
        return _ask_neon_gateway_model(tk, values, saved=saved, direct_prefixes=direct_prefixes)
    spec = specs[dialect]
    # Saved answers belong to the saved provider; a new provider starts empty.
    kept = values if dialect == saved else {}
    model = _field(tk, "Model", saved_model if kept else "")
    sub_model = _field(
        tk,
        "Sub-model for delegated work",
        kept.get("FLEET_SUB_LLM_MODEL", "").partition("/")[2],
        default=model,
    )
    # Gateways and local servers may not need a key, so it is optional there.
    api_key = _field(
        tk,
        f"{spec.label} API key",
        kept.get("FLEET_LLM_API_KEY", ""),
        secret=True,
        required=spec.requires_api_key,
    )
    base_url = ""
    if spec.requires_base_url or not spec.requires_api_key:
        base_url = _field(
            tk, "Base URL", kept.get("FLEET_LLM_BASE_URL", ""), default=spec.default_base_url or ""
        )
    typesafe = _field(
        tk,
        "TypeSafe API key (skill routing and memory decisions, typesafe.ai)",
        values.get("TYPESAFE_API_KEY", ""),
        secret=True,
        required=False,
    )
    return {
        "FLEET_LLM_MODEL": f"{spec.dspy_prefix}/{model}",
        "FLEET_SUB_LLM_MODEL": f"{spec.dspy_prefix}/{sub_model}",
        "FLEET_LLM_API_KEY": api_key,
        "FLEET_LLM_BASE_URL": base_url,
        "TYPESAFE_API_KEY": typesafe,
        "NEON_AI_GATEWAY_BASE_URL": "",
        "NEON_AI_GATEWAY_TOKEN": "",
        "FLEET_NEON_AI_GATEWAY_BASE_URL": None,
        "FLEET_NEON_AI_GATEWAY_TOKEN": None,
        **_direct_decision_model_reset(values),
    }


def _model_checks(tk: RichToolkit, values: Values) -> list[Check]:
    settings = draft(values)
    checks: list[Check] = []
    if (gateway_url := _gateway_value(values, "BASE_URL")) and (
        gateway_token := _gateway_value(values, "TOKEN")
    ):
        checks.append(("Neon AI Gateway", lambda: _check_neon_gateway(gateway_url, gateway_token)))
    if key := values.get("TYPESAFE_API_KEY"):
        checks.append(("TypeSafe", lambda: _check_typesafe(key)))
    if tk.confirm(
        f"Send a short test request to {settings.llm_model}? (uses a few tokens)", default=False
    ):
        checks.append((settings.llm_model, lambda: _check_llm(settings)))
    return checks


def _ask_extras(tk: RichToolkit, values: Values) -> Values:
    enabled = tk.confirm(
        "Enable web research with Tavily?", default=bool(values.get("TAVILY_API_KEY"))
    )
    key = (
        _field(tk, "Tavily API key", values.get("TAVILY_API_KEY", ""), secret=True)
        if enabled
        else ""
    )
    return {"TAVILY_API_KEY": key}


@dataclass(frozen=True)
class Step:
    tag: str
    title: str
    intro: str
    required: tuple[str, ...]
    ask: Callable[[RichToolkit, Values], EnvUpdate]
    checks: Callable[[RichToolkit, Values], list[Check]]


STEPS = (
    Step(
        "data",
        "Database and storage",
        "Postgres keeps sessions and memories; S3-compatible storage keeps uploads and "
        "artifacts. A Neon branch provides both.",
        ("FLEET_DATABASE_URL", "FLEET_DATABASE_DIRECT_URL", "FLEET_S3_ENDPOINT_URL"),
        _ask_data,
        _data_checks,
    ),
    Step(
        "sandbox",
        "Sandboxes",
        "Fleet runs Python in isolated Daytona sandboxes. Create a key at app.daytona.com.",
        ("FLEET_DAYTONA_API_KEY",),
        _ask_sandbox,
        _sandbox_checks,
    ),
    Step(
        "model",
        "Models",
        "Pick the provider and models the agent uses for its turns and delegated work.",
        ("FLEET_LLM_MODEL", "FLEET_SUB_LLM_MODEL"),
        _ask_model,
        _model_checks,
    ),
    Step(
        "extras",
        "Extras",
        "Optional services. You can enable them later by running `fleet-rlm init` again.",
        (),
        _ask_extras,
        lambda tk, values: [],
    ),
)


def _tag(index: int) -> str:
    return f"{index + 1}/{len(STEPS)} {STEPS[index].tag}"


def reason(error: BaseException) -> str:
    from fleet_rlm.llm.gateway import GatewayBillingError

    message = str(error).strip().splitlines()[0] if str(error).strip() else ""
    if isinstance(error, GatewayBillingError):
        return f"{type(error).__name__}: {message}"
    return f"{type(error).__name__}: {message[:160]}" if message else type(error).__name__


def run_checks(tk: RichToolkit, checks: list[Check], tag: str) -> bool:
    ok = True
    for name, check in checks:
        with tk.progress(f"Checking {name}…", tag=tag) as progress:
            try:
                check()
            except Exception as error:  # Each failure is reported next to its step.
                progress.set_error(f"{name} failed · {reason(error)}")
                ok = False
            else:
                progress.log(f"{name} ready")
    return ok


CONTINUE_OPTIONS = choices(
    ("Edit this step", "edit"),
    ("Retry the check", "retry"),
    ("Continue anyway", "continue"),
)


def run_step(tk: RichToolkit, index: int, values: Values) -> None:
    step = STEPS[index]
    tk.print_line()
    tk.print(f"[bold]{step.title}[/]", tag=_tag(index))
    tk.print(f"[dim]{step.intro}[/]")
    tk.print_line()
    while True:
        answers = step.ask(tk, values)
        write_env(answers)
        for key, value in answers.items():
            if value is None:
                values.pop(key, None)
            else:
                values[key] = value
        while not run_checks(tk, step.checks(tk, values), _tag(index)):
            choice = tk.ask("How do you want to continue?", options=CONTINUE_OPTIONS)
            if choice == "continue":
                return
            if choice == "edit":
                break
        else:
            return


def _summary(tk: RichToolkit, values: Values) -> None:
    tk.print_line()
    for index, step in enumerate(STEPS):
        missing = [key for key in step.required if not values.get(key)]
        status = "[red]✗ incomplete[/]" if missing else f"[{ACCENT}]✓ saved[/]"
        tk.print(f"{step.title:<24}{status}", tag=_tag(index))


def finish(tk: RichToolkit, actions: Mapping[str, Callable[[], None]]) -> None:
    tk.print_line()
    tk.print("[dim]Space selects, Enter confirms.[/]")
    chosen = tk.ask(
        "Your configuration is saved. What should happen next?",
        options=choices(
            ("Build the Daytona sandbox image (several minutes, billed)", "sandbox"),
            ("Apply database migrations", "migrate"),
            ("Start Fleet", "serve"),
            ("Nothing for now", "none"),
        ),
        multiple=True,
    )
    for name in ("sandbox", "migrate", "serve"):
        if name in chosen:
            actions[name]()
    if later := [
        f"fleet-rlm {name}" for name in ("sandbox", "migrate", "serve") if name not in chosen
    ]:
        tk.print_line()
        tk.print("Run these when you are ready: " + ", ".join(f"[bold]{c}[/]" for c in later))


def run(tk: RichToolkit, version: str, actions: Mapping[str, Callable[[], None]]) -> None:
    values = read_env()
    tk.print_title(f"Fleet RLM · v{version}", tag="fleet-rlm")
    if not values:
        tk.print_line()
        tk.print(
            f"Let's connect your workspace in {len(STEPS)} steps. "
            f"Answers are saved to [bold]{ENV_FILE}[/] in this folder as you go."
        )
        for index in range(len(STEPS)):
            run_step(tk, index, values)
        finish(tk, actions)
        return
    while True:
        _summary(tk, values)
        tk.print_line()
        choice = tk.ask(
            "What would you like to do?",
            options=choices(
                *((f"Edit {step.title.lower()}", str(i)) for i, step in enumerate(STEPS)),
                ("Check all services", "check"),
                ("Finish setup", "finish"),
                ("Exit", "exit"),
            ),
        )
        if choice == "exit":
            return
        if choice == "finish":
            finish(tk, actions)
            return
        if choice == "check":
            for index, step in enumerate(STEPS):
                run_checks(tk, step.checks(tk, values), _tag(index))
            continue
        run_step(tk, int(choice), values)
