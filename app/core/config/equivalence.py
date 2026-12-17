import math

from pydantic import BaseModel


def same_value(before: object, after: object, *, stringify: bool = False) -> bool:
    if type(before) is not type(after):
        return False
    if isinstance(before, BaseModel) and isinstance(after, BaseModel):
        return same_value(
            before.model_dump(),
            after.model_dump(),
            stringify=stringify,
        ) and same_value(
            before.__pydantic_private__,
            after.__pydantic_private__,
            stringify=stringify,
        )
    if isinstance(before, dict) and isinstance(after, dict):
        return before.keys() == after.keys() and all(
            same_value(value, after[key], stringify=stringify)
            for key, value in before.items()
        )
    if isinstance(before, (list, tuple)) and isinstance(after, (list, tuple)):
        return len(before) == len(after) and all(
            same_value(left, right, stringify=stringify)
            for left, right in zip(before, after, strict=True)
        )
    if before is None or isinstance(before, (str, int, float, bool)):
        if stringify:
            return str(before) == str(after)
        if isinstance(before, float) and isinstance(after, float):
            if math.isnan(before) and math.isnan(after):
                return True
            return before == after and math.copysign(1.0, before) == math.copysign(
                1.0,
                after,
            )
        return bool(before == after)
    return bool(before == after)
