"""PAI Worker 公共异常。

单独成模块是为了让存储层（`pai_storage.py`）与引擎（`pai_worker.py`）都能
引用同一组异常类型，而不会形成循环导入。`pai_worker` 仍然原样导出这三个名字，
因此既有 `except pw.ContractViolation` 等写法不变。
"""


class ContractViolation(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class TransitionError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class ExecError(Exception):
    def __init__(self, code, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail