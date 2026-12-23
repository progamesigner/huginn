import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

import yaml
from pydantic import ValidationError

from app.core.settings import HuginnSettings
from lib.command import Argument, Exit, Option, Typer, echo, resolve

from .compression import compress_defaults
from .exceptions import ConfigError, InvalidConfigError
from .loader import _safe_load_yaml, load_config
from .registry import SectionRegistry
from .upgrade import (
    leaf_count,
    migration_notes,
    upgrade_config,
    verify_equivalence,
)
from .upgrade_oracle import compress_runtime_defaults

cli = Typer(no_args_is_help=True, help='Inspect and validate huginn.yaml.')


@cli.command('validate')
def validate(
    path: Annotated[Path | None, Argument(help='Path to huginn.yaml.')] = None,
) -> None:
    registry = resolve(SectionRegistry)
    target = path or resolve(HuginnSettings).config_file
    try:
        config = load_config(target, registry)
    except (ConfigError, ValidationError) as error:
        echo(str(error), err=True)
        raise Exit(1) from error

    for spec in registry:
        if spec.describe is not None:
            for line in spec.describe(config):
                echo(line)


@cli.command('schema')
def schema() -> None:
    registry = resolve(SectionRegistry)
    echo(json.dumps(registry.schema(), indent=2))


@cli.command('upgrade')
def upgrade(
    src: Annotated[
        Path,
        Argument(
            help='Single self-contained YAML; includes are refused and environment variables stay unexpanded.',
        ),
    ],
    output: Annotated[
        Path | None,
        Option(
            '--output',
            '-o',
            help='Write a file instead of stdout. Comments are lost (PyYAML).',
        ),
    ] = None,
    rename_executors: Annotated[
        bool,
        Option(
            '--rename-executors',
            help='Rename legacy executors to runner/old-name/default. Update runner machines to the same names.',
        ),
    ] = False,
    no_profiles: Annotated[
        bool,
        Option('--no-profiles', help='Keep repeated chains inline.'),
    ] = False,
    check: Annotated[
        bool,
        Option(
            '--check',
            help='Validate with the process environment; print describe lines to stderr.',
        ),
    ] = False,
) -> None:
    try:
        raw = _safe_load_yaml(src.read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            raise InvalidConfigError('config root must be a mapping')
        if 'includes' in raw:
            raise InvalidConfigError('includes: upgrade a single self-contained file')
        registry = resolve(SectionRegistry)
        upgraded = upgrade_config(
            raw,
            rename_executors=rename_executors,
            profiles=not no_profiles,
        )
        upgraded = compress_runtime_defaults(
            compress_defaults(upgraded, registry),
            registry,
        )
        verify_equivalence(
            raw,
            upgraded,
            rename_executors=rename_executors,
            registry=registry,
        )
        lines = []
        dumper = getattr(yaml, 'CSafeDumper', yaml.SafeDumper)
        if check:
            with TemporaryDirectory(prefix='huginn-upgrade-') as folder:
                target = Path(folder) / 'config.yaml'
                target.write_text(
                    yaml.dump(upgraded, Dumper=dumper),
                    encoding='utf-8',
                )
                config = load_config(target, registry)
            for spec in registry:
                if spec.describe is not None:
                    lines.extend(spec.describe(config))
        text = yaml.dump(
            upgraded,
            Dumper=dumper,
            sort_keys=False,
            allow_unicode=True,
        )
        if output is None:
            echo(text, nl=False)
        else:
            output.write_text(text, encoding='utf-8')
        before = leaf_count(raw)
        after = leaf_count(upgraded)
        echo(f'setting values: {before} -> {after}', err=True)
        for note in migration_notes(raw):
            echo(note, err=True)
        for line in lines:
            echo(line, err=True)
    except (ConfigError, ValidationError, yaml.YAMLError, OSError) as error:
        echo(str(error), err=True)
        raise Exit(1) from error
