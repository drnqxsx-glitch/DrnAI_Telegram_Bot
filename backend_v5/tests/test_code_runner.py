import pytest
from code_runner import run_python, validate_python, CodeRejected

def test_basic_python_execution():
    result=run_python("print(1 + 2)\nresult = sum([1, 2, 3])")
    assert result["ok"] is True
    assert "3" in result["output"]
    assert "6" in result["output"]

def test_import_is_rejected():
    with pytest.raises(CodeRejected):
        validate_python("import os")

def test_attribute_access_is_rejected():
    with pytest.raises(CodeRejected):
        validate_python("x = (1).__class__")

def test_unknown_builtin_is_rejected():
    with pytest.raises(CodeRejected):
        validate_python("open('/tmp/a', 'w')")

def test_infinite_loop_is_stopped():
    result=run_python("while True:\n    pass",timeout_seconds=1)
    assert result["ok"] is False
    assert "زمان اجرای کد" in result["error"]
