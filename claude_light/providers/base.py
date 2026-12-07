"""Shared provider errors."""
class ApiError(Exception):
    def __init__(self, code, detail):
        super().__init__(f"API error {code}: {detail}")
        self.code = code


