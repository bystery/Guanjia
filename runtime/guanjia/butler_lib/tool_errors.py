"""Errors exposed as structured tool responses."""


class ToolError(Exception):
    def __init__(self, code: str, detail: str, extra: dict | None = None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        # extra：随错误回执一起透出的附加证据（如 E_RUN_NOT_FOUND 的 recentRuns
        # 自纠清单）。经 mcp_server._tools_call 合并进 payload——只挂 detail 会
        # 让"请从下方 recentRuns 复制"的文案指向不存在的字段。
        self.extra = extra if isinstance(extra, dict) and extra else None
