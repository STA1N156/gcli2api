"""Model matching and thinking-level compatibility."""


def xhigh_model_base(model: str) -> str | None:
    name = model.lower()
    return next((
        base for base in ("gemini-4-hydrogen", "gemini-4-neon")
        if name == base or name.startswith(base + "-")
    ), None)


def compatible_thinking_level(level: str, model: str) -> str:
    level = level.strip().lower()
    if level in ("none", "minimal"):
        return "LOW"
    if level in ("max", "xhigh"):
        return "XHIGH" if xhigh_model_base(model) else "HIGH"
    return level.upper()


def canonical_thinking_config(thinking: dict) -> dict:
    config = dict(thinking)
    for alias, name in (
        ("thinking_level", "thinkingLevel"),
        ("thinking_budget", "thinkingBudget"),
        ("include_thoughts", "includeThoughts"),
    ):
        value = config.pop(alias, None)
        if value is not None:
            config.setdefault(name, value)
    return config


def model_key(model):
    name = str(model or "").strip().lower().removeprefix("models/")
    if name in {"claude-sonnet-4-6-thinking", "claude-opus-4-6-thinking"}:
        return name.removesuffix("-thinking")
    return name


def supports_model(models, model):
    if not model:
        return True
    if not isinstance(models, list) or not models:
        return None
    return model_key(model) in {model_key(item) for item in models if isinstance(item, str)}
