"""Shared provider helpers: errors and model+effort ids.

Every provider names models the agy way: a model id with its effort
(thinking / reasoning level) as a suffix, e.g. ``gpt-6.1-sol-medium``.
A bare model id is never a valid model name.
"""


class ApiError(Exception):
    def __init__(self, code, detail):
        super().__init__(f"API error {code}: {detail}")
        self.code = code


def split_effort(model, efforts):
    """'base-effort' -> (base, effort); (None, None) if the suffix is
    not one of `efforts`."""
    base, _, effort = (model or "").rpartition("-")
    return (base, effort) if base and effort in efforts else (None, None)


def combined(models, efforts):
    """Every model+effort id of a catalog, model-major order."""
    return [f"{model}-{effort}" for model in models for effort in efforts]


def resolve(model, models, efforts):
    """(api model, effort) of a model+effort id in a static catalog."""
    base, effort = split_effort(model, efforts)
    if base not in models:
        raise ApiError(404, f"unknown model {model}; available: "
                            f"{', '.join(combined(models, efforts))}")
    return base, effort
